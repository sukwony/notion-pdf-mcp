"""색인 대상 파일 형식 판별과 PDF 텍스트 추출 (PyMuPDF). Office 형식은 office.py."""

from __future__ import annotations

import pymupdf

pymupdf.TOOLS.mupdf_display_errors(False)

# 합자(ﬁ 등)를 보통 글자로 풀어 "profile" 같은 영어 단어도 검색되게 한다.
_TEXT_FLAGS = pymupdf.TEXTFLAGS_TEXT & ~pymupdf.TEXT_PRESERVE_LIGATURES

MIN_CHARS_PER_PAGE = 15  # 이보다 적으면 스캔본(텍스트 레이어 없음)으로 본다

# 형식을 추가하면 crawler.SCAN_VERSION 도 올린다. 그래야 바뀌지 않은 페이지의 unsupported 파일도 다시 처리한다.
KINDS = {".pdf": "pdf", ".docx": "docx", ".pptx": "pptx", ".xlsx": "xlsx"}


class InvalidFile(ValueError):
    """확장자와 실제 내용이 다른 파일(DRM·암호가 걸린 Office 파일 포함)."""


class TooLarge(ValueError):
    pass


def kind_of(*names: str) -> str | None:
    """파일 이름(앞의 것 우선)의 확장자로 색인 대상 형식을 정한다. 대상이 아니면 None."""
    for name in names:
        n = (name or "").strip().lower()
        for ext, kind in KINDS.items():
            if n.endswith(ext):
                return kind
    return None


def extract_pages(data: bytes) -> list[str]:
    # PDF 리더는 첫 1024바이트 안의 머리말(%PDF) 앞에 다른 바이트(BOM 등)가 있어도 연다.
    if b"%PDF" not in data[:1024]:
        raise InvalidFile("PDF 파일이 아닙니다.")
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except pymupdf.FileDataError as e:
        raise InvalidFile(f"PDF 를 열지 못했습니다(손상된 파일): {e}") from e
    with doc:
        if doc.needs_pass:
            # 다시 받아도 같으므로 영구 실패(invalid)로 기록한다. 일시적 오류(error)만 다음 실행에 다시 시도한다.
            raise InvalidFile("암호가 걸린 PDF 입니다.")
        return [p.get_text("text", flags=_TEXT_FLAGS) for p in doc]


def has_text_layer(pages: list[str]) -> bool:
    if not pages:
        return False
    chars = sum(len("".join(p.split())) for p in pages)
    return chars >= MIN_CHARS_PER_PAGE * max(1, len(pages)) * 0.3
