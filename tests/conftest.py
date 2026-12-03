import os

import pymupdf
import pytest


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTION_PDF_MCP_HOME", str(tmp_path))


def make_pdf(pages: list[str]) -> bytes:
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((50, 72), text, fontname="korea", fontsize=11)
    return doc.tobytes()


def big_pdf(mb: int, text: str = "Large report body text for search") -> bytes:
    """본문 한 쪽과 압축되지 않는 첨부(mb MB)가 든 PDF."""
    doc = pymupdf.open()
    doc.new_page().insert_text((50, 72), text, fontname="korea", fontsize=11)
    doc.embfile_add("blob.bin", os.urandom(mb * 1024 * 1024))
    return doc.tobytes()


# ---- 합성 OOXML ----
import io
import zipfile

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
P = 'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
R = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
MC = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
REL = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
RT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def make_zip(parts: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return buf.getvalue()


def rels(items: list[tuple[str, str, str]]) -> str:
    body = "".join(f'<Relationship Id="{i}" Type="{RT}/{t}" Target="{tg}"/>' for i, t, tg in items)
    return f"<Relationships {REL}>{body}</Relationships>"


def w_p(*runs: str) -> str:
    return "<w:p><w:pPr><w:tabs><w:tab w:val=\"left\" w:pos=\"720\"/></w:tabs></w:pPr>" + "".join(
        f"<w:r><w:t xml:space=\"preserve\">{r}</w:t></w:r>" for r in runs) + "</w:p>"


def make_docx(paragraphs: list[str], header: str = "", footnote: str = "", extra_body: str = "") -> bytes:
    body = "".join(w_p(p) for p in paragraphs) + extra_body
    parts = {"word/document.xml": f"<w:document {W} {MC}><w:body>{body}</w:body></w:document>"}
    if header:
        parts["word/header1.xml"] = f"<w:hdr {W}>{w_p(header)}</w:hdr>"
    if footnote:
        parts["word/footnotes.xml"] = f"<w:footnotes {W}><w:footnote>{w_p(footnote)}</w:footnote></w:footnotes>"
    return make_zip(parts)


def _a_sp(text: str) -> str:
    return f"<p:sp><p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>"


def make_pptx(slides: list[str], order: list[int] | None = None, notes: dict[int, str] | None = None,
              media: bytes = b"") -> bytes:
    """slides[i] 는 ppt/slides/slide{i+1}.xml. order 는 발표 순서(파일 번호, 1부터)."""
    order = order or list(range(1, len(slides) + 1))
    notes = notes or {}
    parts: dict[str, str | bytes] = {}
    ids = "".join(f'<p:sldId id="{255 + k}" r:id="rId{n}"/>' for k, n in enumerate(order, start=1))
    parts["ppt/presentation.xml"] = f"<p:presentation {P} {R}><p:sldIdLst>{ids}</p:sldIdLst></p:presentation>"
    parts["ppt/_rels/presentation.xml.rels"] = rels([(f"rId{n}", "slide", f"slides/slide{n}.xml")
                                                     for n in range(1, len(slides) + 1)])
    for n, text in enumerate(slides, start=1):
        fld = '<a:p><a:fld type="slidenum"><a:t>99</a:t></a:fld></a:p>'
        parts[f"ppt/slides/slide{n}.xml"] = (f"<p:sld {P} {A}><p:cSld><p:spTree>{_a_sp(text)}"
                                             f"<p:sp><p:txBody>{fld}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>")
        if n in notes:
            parts[f"ppt/notesSlides/notesSlide{n}.xml"] = (
                f"<p:notes {P} {A}><p:cSld><p:spTree>{_a_sp(notes[n])}</p:spTree></p:cSld></p:notes>")
            parts[f"ppt/slides/_rels/slide{n}.xml.rels"] = rels([("rId1", "notesSlide",
                                                                  f"../notesSlides/notesSlide{n}.xml")])
    if media:
        parts["ppt/media/image1.png"] = media
    return make_zip(parts)


def make_xlsx(sheets: list[tuple[str, list[list[object]]]]) -> bytes:
    """셀 값: str 은 공유 문자열, ('inline', s) 는 인라인 문자열, ('str', s) 는 수식 문자열 결과, 숫자는 숫자 셀."""
    shared: list[str] = []
    parts: dict[str, str | bytes] = {}
    sheet_xml = []
    for k, (name, rows) in enumerate(sheets, start=1):
        rx = []
        for r, row in enumerate(rows, start=1):
            cells = []
            for c, v in enumerate(row):
                ref = f"{chr(65 + c)}{r}"
                if isinstance(v, str):
                    shared.append(v)
                    cells.append(f'<c r="{ref}" t="s"><v>{len(shared) - 1}</v></c>')
                elif isinstance(v, tuple) and v[0] == "inline":
                    cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{v[1]}</t></is></c>')
                elif isinstance(v, tuple) and v[0] == "str":
                    cells.append(f'<c r="{ref}" t="str"><f>A1</f><v>{v[1]}</v></c>')
                else:
                    cells.append(f'<c r="{ref}"><v>{v}</v></c>')
            rx.append(f'<row r="{r}">{"".join(cells)}</row>')
        parts[f"xl/worksheets/sheet{k}.xml"] = f"<worksheet {S}><sheetData>{''.join(rx)}</sheetData></worksheet>"
        sheet_xml.append(f'<sheet name="{name}" sheetId="{k}" r:id="rId{k}"/>')
    parts["xl/workbook.xml"] = f"<workbook {S} {R}><sheets>{''.join(sheet_xml)}</sheets></workbook>"
    items = [(f"rId{k}", "worksheet", f"worksheets/sheet{k}.xml") for k in range(1, len(sheets) + 1)]
    items.append(("rIdS", "sharedStrings", "sharedStrings.xml"))
    parts["xl/_rels/workbook.xml.rels"] = rels(items)
    si = "".join(f"<si><t>{s}</t></si>" for s in shared)
    parts["xl/sharedStrings.xml"] = f"<sst {S}>{si}</sst>"
    return make_zip(parts)
