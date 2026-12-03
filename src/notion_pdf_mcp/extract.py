"""색인 대상 파일 추출: 첨부 파일 URL 과 형식을 받아 구간 목록과 처리 상태를 돌려준다.

- PDF 는 전체를 임시 파일로 내려받아 PyMuPDF 로 쪽마다 추출하고(pdf.py), 처리 후 임시 파일을 지운다.
- Office 파일은 Range 요청으로 텍스트 XML 만 받아 추출한다(office.py, remote.py, docs/adr/0001).
- 서명 URL 이 만료되면 호출자가 준 refresh() 로 새 URL 을 받아 한 번 다시 요청한다.
- 다시 시도해도 같은 결과(ok·no_text·too_large·invalid)는 처리 상태로 돌려주고,
  일시적 오류(네트워크·HTTP 오류 등)는 예외로 낸다.
- 구간 텍스트는 저장할 형태로 정규화해서 돌려준다.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from .errors import InvalidFile, TooLarge
from .office import extract_office
from .office import has_text as office_has_text
from .pdf import extract_pages, has_text_layer
from .remote import RangeFile, get_signed
from .store import INVALID, NO_TEXT, OK, TOO_LARGE

log = logging.getLogger(__name__)

KINDS = {".pdf": "pdf", ".docx": "docx", ".pptx": "pptx", ".xlsx": "xlsx"}
MB = 1024 * 1024
# Range 를 지원하지 않는 서버에서 Office 파일 전체를 메모리로 받을 때의 상한(docs/adr/0001).
# PDF 는 임시 파일로 받으므로 max_bytes 를 그대로 쓰지만, 이 경우는 메모리에 올리므로 따로 제한한다.
MAX_OFFICE_FULL_BYTES = 100 * MB

_WS = re.compile(r"\s+")
_LINE_WS = re.compile(r"[^\S\t\n]+")  # 탭·줄바꿈을 뺀 공백
# 제어 문자(NUL 등)와 소프트 하이픈. NUL 이 있으면 LIKE 비교가 그 뒤를 보지 못하고 FTS 구문 오류가 난다.
# store.py 의 _CTRL(검색용 compact)과 같은 문자 집합이다. 바꾸면 함께 바꾼다.
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\xad]")


def kind_of(*names: str) -> str | None:
    """파일 이름(앞의 것 우선)의 확장자로 색인 대상 형식을 정한다. 대상이 아니면 None."""
    for name in names:
        n = (name or "").strip().lower()
        for ext, kind in KINDS.items():
            if n.endswith(ext):
                return kind
    return None


@dataclass
class Extraction:
    status: str  # 처리 상태: ok | no_text | too_large | invalid
    sections: list[tuple[str | None, str]]  # (구간 표시 이름, 텍스트). PDF 는 표시 이름이 None
    size: int | None = None
    error: str | None = None  # 처리 상태의 설명(ok 이면 None)


def extract_file(http: httpx.Client, url: str, kind: str, refresh: Callable[[], str | None],
                 max_bytes: int, tmp_dir: Path | None = None) -> Extraction:
    """색인 대상 파일 하나를 추출한다.

    max_bytes 는 PDF 의 크기 상한이다(Range 미지원 서버의 Office 파일은 MAX_OFFICE_FULL_BYTES 와 둘 중 작은 값).
    tmp_dir 은 PDF 를 받을 임시 파일 폴더다(없으면 만든다). 색인은 데이터 폴더의 tmp/ 를 넘긴다.
    None 이면 OS 임시 폴더를 쓴다(테스트와 일회성 호출용).
    """
    try:
        if kind == "pdf":
            return _pdf(http, url, refresh, max_bytes, tmp_dir)
        return _office(http, url, kind, refresh, min(max_bytes, MAX_OFFICE_FULL_BYTES))
    except TooLarge as e:
        return Extraction(TOO_LARGE, [], error=str(e))
    except InvalidFile as e:
        return Extraction(INVALID, [], error=str(e))


def _pdf(http: httpx.Client, url: str, refresh: Callable[[], str | None], max_bytes: int,
         tmp_dir: Path | None) -> Extraction:
    # 큰 PDF 도 메모리에 전체를 올리지 않도록 임시 파일로 받아 연다. 예외가 발생해도 임시 파일을 지운다.
    if tmp_dir is not None:
        tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(suffix=".pdf", dir=tmp_dir)
    path = Path(name)
    try:
        # 쓰기 핸들을 닫은 뒤에 연다(Windows 는 열려 있는 파일을 다른 핸들로 열거나 지우지 못한다).
        with os.fdopen(fd, "wb") as out, get_signed(http, url, refresh) as (r, _):
            r.raise_for_status()
            size = int(r.headers.get("content-length") or 0) or None
            if size and size > max_bytes:
                return _too_large(size, max_bytes)
            size = 0
            for chunk in r.iter_bytes():
                out.write(chunk)
                size += len(chunk)
                if size > max_bytes:
                    return _too_large(size, max_bytes)
        pages = extract_pages(path)
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError as e:  # Windows 에서 다른 프로그램(백신 등)이 잠시 연 파일. 추출 결과는 그대로 돌려주고 다음 실행에서 지운다
            log.warning("임시 파일을 지우지 못함 %s: %s", path, e)
    sections = [(None, _normalize_text(p)) for p in pages]
    if has_text_layer(pages):
        return Extraction(OK, sections, size)
    return Extraction(NO_TEXT, sections, size, "텍스트 레이어 없음(스캔본 추정)")


def _too_large(size: int, max_bytes: int) -> Extraction:
    return Extraction(TOO_LARGE, [], size, f"{max_bytes // MB}MB 초과")


def _office(http: httpx.Client, url: str, kind: str, refresh: Callable[[], str | None], max_bytes: int) -> Extraction:
    f = RangeFile(http, url, refresh, max_bytes)
    try:
        found = extract_office(f, kind)
    finally:
        f.close()
    sections = [(s.label, _normalize_lines(s.text)) for s in found]
    if office_has_text(found):
        return Extraction(OK, sections, f.size)
    return Extraction(NO_TEXT, sections, f.size, "추출한 텍스트가 거의 없음")


def _normalize_text(s: str) -> str:
    """PDF 텍스트용: 줄바꿈을 포함한 연속 공백을 한 칸으로 줄인다."""
    return _WS.sub(" ", _CTRL.sub("", s)).strip()


def _normalize_lines(s: str) -> str:
    """Office 텍스트용: 줄(문단·행)과 탭(셀 구분)은 유지하고 나머지 공백만 줄인다."""
    s = _CTRL.sub("", s)
    return "\n".join(x for x in (_LINE_WS.sub(" ", line).strip() for line in s.split("\n")) if x)
