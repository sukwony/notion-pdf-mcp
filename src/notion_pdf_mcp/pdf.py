"""PDF 텍스트 추출 (PyMuPDF). extract.py 만 사용한다."""

from __future__ import annotations

from pathlib import Path

import pymupdf

from .errors import InvalidFile

pymupdf.TOOLS.mupdf_display_errors(False)

# 합자(ﬁ 등)를 보통 글자로 풀어 "profile" 같은 영어 단어도 검색되게 한다.
_TEXT_FLAGS = pymupdf.TEXTFLAGS_TEXT & ~pymupdf.TEXT_PRESERVE_LIGATURES

MIN_CHARS_PER_PAGE = 15  # 이보다 적으면 스캔본(텍스트 레이어 없음)으로 본다


def extract_pages(path: Path) -> list[str]:
    """PDF 파일의 쪽별 텍스트. 파일 전체를 메모리에 올리지 않도록 경로로 연다."""
    # PDF 리더는 첫 1024바이트 안의 머리말(%PDF) 앞에 다른 바이트(BOM 등)가 있어도 연다.
    with open(path, "rb") as f:
        head = f.read(1024)
    if b"%PDF" not in head:
        raise InvalidFile("PDF 파일이 아닙니다.")
    try:
        doc = pymupdf.open(path, filetype="pdf")
    except pymupdf.FileDataError:
        doc = None
    if doc is None:
        # except 블록 밖에서 예외를 발생시킨다. 블록 안에서 발생시키면 PyMuPDF 예외가 연결되고(__context__),
        # 그 traceback 이 열다 만 문서(파일 핸들)를 참조하므로 호출자가 임시 파일을 지울 때까지 핸들이 닫히지 않는다
        # (Windows 에서 삭제 실패). 원래 메시지에는 임시 파일 경로가 들어 있으므로 기록하지 않는다(실행마다 달라지고 로컬 경로가 노출된다).
        raise InvalidFile("PDF 를 열지 못했습니다(손상된 파일).")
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
