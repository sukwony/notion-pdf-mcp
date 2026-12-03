"""Office 파일(docx·pptx·xlsx) 텍스트 추출.

OOXML 은 ZIP 안의 XML 파일 묶음이다. 텍스트는 작은 XML 파트에만 있으므로 필요한 파트만 읽는다
(원격 파일은 `remote.RangeFile` 로 해당 바이트만 내려받는다. docs/adr/0001 참고).

결과는 구간 목록이다. pptx 는 슬라이드, xlsx 는 시트(긴 시트는 행 범위), docx 는 문단 경계 기준 약 2,000자 단위.
"""

from __future__ import annotations

import posixpath
import re
import zipfile
import zlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import BinaryIO

from .extract import InvalidFile, TooLarge

OFFICE_KINDS = ("docx", "pptx", "xlsx")
MAX_TEXT_XML_BYTES = 50 * 1024 * 1024  # 압축을 푼 텍스트 XML 합계 상한(zip bomb 방지)
SECTION_CHARS = 2000
MIN_CHARS = 15  # 이보다 적으면 텍스트가 없는 파일(no_text)로 본다

# 텍스트로 읽지 않는 요소: 호환용 중복 사본(mc:Fallback), 서식 정의(탭 위치 등), 일본어 발음 표기,
# 필드 코드·삭제된 변경 내용, 쪽 번호·날짜 필드.
_SKIP = {"Fallback", "pPr", "rPr", "rPh", "instrText", "delText", "fld"}
_SPACES = re.compile(r"[  　]+")


def _rid(el: ET.Element) -> str:
    """r:id 속성. Transitional·Strict OOXML 의 관계 네임스페이스가 달라 이름 끝으로 찾는다."""
    return next((v for k, v in el.attrib.items() if k.endswith("relationships}id")), "")


@dataclass
class Section:
    label: str
    text: str
    body_chars: int  # 시트 이름 등 머리 줄을 뺀 본문 글자 수(no_text 판정용)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(el: ET.Element) -> str:
    """요소 아래 텍스트를 문단마다 한 줄로 이어 붙인다."""
    out: list[str] = []

    def walk(e: ET.Element) -> None:
        name = _local(e.tag)
        if name in _SKIP:
            return
        if name == "t":
            out.append(e.text or "")
        elif name == "tab":
            out.append("\t")
        elif name in ("br", "cr"):
            out.append("\n")
        for c in e:
            walk(c)
        if name == "p":
            out.append("\n")

    walk(el)
    return "".join(out)


def _clean_lines(text: str) -> list[str]:
    lines = []
    for line in text.split("\n"):
        line = "\t".join(_SPACES.sub(" ", cell).strip() for cell in line.split("\t")).strip("\t ")
        if line:
            lines.append(line)
    return lines


def _chars(lines: list[str]) -> int:
    return sum(len("".join(x.split())) for x in lines)


def _chunk(lines: list[str], limit: int = SECTION_CHARS) -> list[list[str]]:
    """줄 경계에서 limit 글자 안팎으로 나눈다. 한 줄이 limit 보다 길면 그 줄만으로 한 묶음이 된다."""
    out: list[list[str]] = []
    cur: list[str] = []
    size = 0
    for line in lines:
        if cur and size + len(line) > limit:
            out.append(cur)
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    if cur:
        out.append(cur)
    return out


class _Package:
    def __init__(self, fp: BinaryIO):
        self.fp = fp
        try:
            self.z = zipfile.ZipFile(fp)
        except zipfile.BadZipFile as e:
            raise InvalidFile("Office 파일(ZIP) 형식이 아닙니다(DRM·암호가 걸린 파일일 수 있음).") from e
        self.names = set(self.z.namelist())

    def prefetch(self, parts: list[str]) -> None:
        """원격 파일이면 읽을 파트들의 바이트 구간을 미리 한꺼번에 받게 한다(흩어진 파트마다 요청하지 않도록)."""
        fn = getattr(self.fp, "prefetch", None)
        if fn is None:
            return
        ranges = []
        for p in parts:
            if p in self.names:
                i = self.z.getinfo(p)
                # 로컬 헤더(30바이트 + 이름 + extra) 뒤에 압축 데이터가 온다. extra 길이는 중앙 목차와 다를 수 있어 여유를 둔다.
                ranges.append((i.header_offset, i.header_offset + 30 + len(i.orig_filename.encode()) + len(i.extra)
                               + i.compress_size + 1024))
        fn(ranges)

    def rels_part(self, part: str) -> str:
        d, base = posixpath.split(part)
        return posixpath.join(d, "_rels", base + ".rels")

    def check_size(self, parts: list[str]) -> None:
        total = sum(self.z.getinfo(p).file_size for p in parts if p in self.names)
        if total > MAX_TEXT_XML_BYTES:
            raise TooLarge(f"텍스트 XML {total // (1024 * 1024)}MB 가 상한 {MAX_TEXT_XML_BYTES // (1024 * 1024)}MB 를 넘습니다.")

    def _info(self, part: str) -> zipfile.ZipInfo:
        """파트 정보. 압축을 풀기 전에 크기를 확인한다(텍스트 파트 합계는 check_size 가 따로 확인)."""
        try:
            info = self.z.getinfo(part)
        except KeyError as e:
            raise InvalidFile(f"필수 파트 {part} 가 없습니다.") from e
        if info.file_size > MAX_TEXT_XML_BYTES:
            raise TooLarge(f"파트 {part} 가 {info.file_size // (1024 * 1024)}MB 로 상한을 넘습니다.")
        return info

    def xml(self, part: str) -> ET.Element:
        return ET.fromstring(self.z.read(self._info(part)))

    def iter_blocks(self, part: str, tag: str):
        """part 에서 가장 바깥의 tag 요소마다 텍스트를 하나씩 돌려준다. 트리 전체를 메모리에 올리지 않는다."""
        depth = skip = 0
        with self.z.open(self._info(part)) as f:
            for ev, el in ET.iterparse(f, events=("start", "end")):
                name = _local(el.tag)
                if name in _SKIP:
                    skip += 1 if ev == "start" else -1
                elif name == tag and not skip:
                    depth += 1 if ev == "start" else -1
                    if ev == "end" and depth == 0:
                        yield _text(el)
                        el.clear()

    def rels(self, part: str) -> dict[str, tuple[str, str]]:
        """파트의 관계 파일을 읽어 {rId: (Type, 절대 경로)} 를 돌려준다."""
        d = posixpath.dirname(part)
        rel_path = self.rels_part(part)
        if rel_path not in self.names:
            return {}
        out = {}
        for r in self.xml(rel_path):
            target = r.get("Target", "")
            if r.get("TargetMode") == "External":
                continue
            path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(d, target))
            out[r.get("Id", "")] = (r.get("Type", ""), path)
        return out


def _numbered(names: set[str], pattern: str) -> list[str]:
    rx = re.compile(pattern)
    found = [(int(m.group(1)), n) for n in names if (m := rx.fullmatch(n))]
    return [n for _, n in sorted(found)]


# ---- docx ----
def _docx(pkg: _Package) -> list[Section]:
    main = next((p for t, p in pkg.rels("").values() if t.endswith("/officeDocument")), "word/document.xml")
    extra = (_numbered(pkg.names, r"word/header(\d+)\.xml") + _numbered(pkg.names, r"word/footer(\d+)\.xml")
             + [p for p in ("word/footnotes.xml", "word/endnotes.xml") if p in pkg.names])
    pkg.check_size([main, *extra])
    pkg.prefetch([main, *extra])
    lines = []
    for part in (main, *extra):
        for para in pkg.iter_blocks(part, "p"):
            lines += _clean_lines(para)
    return [Section(f"구간 {i}", "\n".join(c), _chars(c)) for i, c in enumerate(_chunk(lines), start=1)]


# ---- pptx ----
def _slide_parts(pkg: _Package) -> list[str]:
    pres = "ppt/presentation.xml"
    if pres in pkg.names:
        pkg.prefetch([pres, pkg.rels_part(pres)])
        rels = pkg.rels(pres)
        ordered = []
        for el in pkg.xml(pres).iter():
            if _local(el.tag) == "sldId":
                rel = rels.get(_rid(el))
                if rel and rel[1] in pkg.names:
                    ordered.append(rel[1])
        if ordered:
            return ordered
    return _numbered(pkg.names, r"ppt/slides/slide(\d+)\.xml")


def _pptx(pkg: _Package) -> list[Section]:
    slides = _slide_parts(pkg)
    pkg.prefetch([p for s in slides for p in (s, pkg.rels_part(s))])
    notes = {}
    for s in slides:
        for typ, path in pkg.rels(s).values():
            if typ.endswith("/notesSlide") and path in pkg.names:
                notes[s] = path
    pkg.check_size(slides + list(notes.values()))
    pkg.prefetch(list(notes.values()))
    out = []
    for i, s in enumerate(slides, start=1):
        lines = _clean_lines(_text(pkg.xml(s)))
        if s in notes:
            note_lines = _clean_lines(_text(pkg.xml(notes[s])))
            if note_lines:
                lines += ["[노트]", *note_lines]
        out.append(Section(f"슬라이드 {i}", "\n".join(lines), _chars(lines)))
    return out


# ---- xlsx ----
def _shared_strings(pkg: _Package, part: str) -> list[str]:
    if part not in pkg.names:
        return []
    return [t.replace("\n", " ") for t in pkg.iter_blocks(part, "si")]


def _sheet_rows(pkg: _Package, part: str, shared: list[str]) -> list[tuple[int, str]]:
    """문자열 셀만 탭으로 이어 (행 번호, 줄) 목록을 만든다. 숫자·날짜·불리언 셀은 넣지 않는다."""
    rows = []
    n = 0
    with pkg.z.open(pkg._info(part)) as f:
        for _, el in ET.iterparse(f):
            if _local(el.tag) != "row":
                continue
            n = int(el.get("r") or n + 1)
            cells = []
            for c in el:
                if _local(c.tag) != "c":
                    continue
                t = c.get("t")
                val = None
                if t == "s":
                    v = next((x for x in c if _local(x.tag) == "v"), None)
                    if v is not None and (v.text or "").strip().isdigit():
                        idx = int(v.text)
                        val = shared[idx] if idx < len(shared) else None
                elif t == "inlineStr":
                    val = _text(c)
                elif t == "str":
                    v = next((x for x in c if _local(x.tag) == "v"), None)
                    val = v.text if v is not None else None
                if val:
                    val = _SPACES.sub(" ", val.replace("\n", " ").replace("\t", " ")).strip()
                    if val:
                        cells.append(val)
            if cells:
                rows.append((n, "\t".join(cells)))
            el.clear()
    return rows


def _xlsx(pkg: _Package) -> list[Section]:
    wb = "xl/workbook.xml"
    pkg.prefetch([wb, pkg.rels_part(wb)])
    rels = pkg.rels(wb)
    sheets = []
    for el in pkg.xml(wb).iter():
        if _local(el.tag) == "sheet":
            rel = rels.get(_rid(el))
            if rel and rel[1] in pkg.names:
                sheets.append((el.get("name", ""), rel[1]))
    shared_part = next((p for t, p in rels.values() if t.endswith("/sharedStrings")), "xl/sharedStrings.xml")
    pkg.check_size([p for _, p in sheets] + [shared_part])
    pkg.prefetch([p for _, p in sheets] + [shared_part])
    shared = _shared_strings(pkg, shared_part)
    out = []
    for name, part in sheets:
        rows = _sheet_rows(pkg, part, shared)
        head = f"[{name}]"
        chunks = _chunk([r[1] for r in rows]) or [[]]
        pos = 0
        for c in chunks:
            first, last = (rows[pos][0], rows[pos + len(c) - 1][0]) if c else (0, 0)
            pos += len(c)
            label = f"시트 {name}" if len(chunks) == 1 else f"시트 {name} {first}–{last}행"
            out.append(Section(label, "\n".join([head, *c]), _chars(c)))
    return out


def extract_office(fp: BinaryIO, kind: str) -> list[Section]:
    """seek 가능한 바이너리 파일에서 구간 목록을 추출한다."""
    pkg = _Package(fp)
    try:
        if kind == "docx":
            return _docx(pkg)
        if kind == "pptx":
            return _pptx(pkg)
        if kind == "xlsx":
            return _xlsx(pkg)
    except ET.ParseError as e:
        raise InvalidFile(f"XML 을 읽지 못했습니다: {e}") from e
    except (zipfile.BadZipFile, zlib.error, NotImplementedError) as e:
        # 손상된 파트(CRC 불일치·깨진 압축 데이터)나 지원하지 않는 압축 방식. 다시 받아도 같으므로 영구 실패로 둔다.
        raise InvalidFile(f"ZIP 파트를 읽지 못했습니다: {e}") from e
    raise ValueError(f"지원하지 않는 형식: {kind}")


def has_text(sections: list[Section]) -> bool:
    return sum(s.body_chars for s in sections) >= MIN_CHARS
