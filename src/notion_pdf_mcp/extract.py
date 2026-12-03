"""색인 대상 파일 형식 판별과 PDF 텍스트 추출 (PyMuPDF). Office 형식은 office.py."""

from __future__ import annotations

import pymupdf

pymupdf.TOOLS.mupdf_display_errors(False)

MIN_CHARS_PER_PAGE = 15  # 이보다 적으면 스캔본(텍스트 레이어 없음)으로 본다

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
    if not data.lstrip()[:5].startswith(b"%PDF"):
        raise InvalidFile("PDF 파일이 아닙니다.")
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        if doc.needs_pass:
            raise ValueError("암호가 걸린 PDF 입니다.")
        return [p.get_text("text") for p in doc]


def has_text_layer(pages: list[str]) -> bool:
    if not pages:
        return False
    chars = sum(len("".join(p.split())) for p in pages)
    return chars >= MIN_CHARS_PER_PAGE * max(1, len(pages)) * 0.3
