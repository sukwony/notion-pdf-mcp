"""색인 대상 파일 추출: 첨부 파일 URL 과 형식을 받아 구간 목록과 처리 상태를 돌려준다.

- PDF 는 전체를 내려받아 PyMuPDF 로 쪽마다 추출한다(pdf.py).
- Office 파일은 Range 요청으로 텍스트 XML 만 받아 추출한다(office.py, remote.py, docs/adr/0001).
- 서명 URL 이 만료되면 호출자가 준 refresh() 로 새 URL 을 받아 한 번 다시 요청한다.
- 다시 시도해도 같은 결과(ok·no_text·too_large·invalid)는 처리 상태로 돌려주고,
  일시적 오류(네트워크·HTTP 오류 등)는 예외로 낸다.
- 구간 텍스트는 저장할 형태로 정규화해서 돌려준다.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from .errors import InvalidFile, TooLarge
from .office import extract_office
from .office import has_text as office_has_text
from .pdf import extract_pages, has_text_layer
from .remote import RangeFile, get_signed
from .store import INVALID, NO_TEXT, OK, TOO_LARGE

KINDS = {".pdf": "pdf", ".docx": "docx", ".pptx": "pptx", ".xlsx": "xlsx"}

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
                 max_bytes: int) -> Extraction:
    """색인 대상 파일 하나를 추출한다. max_bytes 는 PDF(와 Range 미지원 서버의 Office 파일)의 크기 상한."""
    try:
        if kind == "pdf":
            return _pdf(http, url, refresh, max_bytes)
        return _office(http, url, kind, refresh, max_bytes)
    except TooLarge as e:
        return Extraction(TOO_LARGE, [], error=str(e))
    except InvalidFile as e:
        return Extraction(INVALID, [], error=str(e))


def _pdf(http: httpx.Client, url: str, refresh: Callable[[], str | None], max_bytes: int) -> Extraction:
    with get_signed(http, url, refresh) as (r, _):
        r.raise_for_status()
        size = int(r.headers.get("content-length") or 0) or None
        if size and size > max_bytes:
            return _too_large(size, max_bytes)
        buf = bytearray()
        for chunk in r.iter_bytes():
            buf += chunk
            if len(buf) > max_bytes:
                return _too_large(len(buf), max_bytes)
    pages = extract_pages(bytes(buf))
    sections = [(None, _normalize_text(p)) for p in pages]
    if has_text_layer(pages):
        return Extraction(OK, sections, len(buf))
    return Extraction(NO_TEXT, sections, len(buf), "텍스트 레이어 없음(스캔본 추정)")


def _too_large(size: int, max_bytes: int) -> Extraction:
    return Extraction(TOO_LARGE, [], size, f"{max_bytes // (1024 * 1024)}MB 초과")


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
