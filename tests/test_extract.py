from pathlib import Path

import pymupdf
import pytest
from conftest import make_pdf

from notion_pdf_mcp.extract import extract_pages


def test_pdf_with_bytes_before_header():
    data = b"\xef\xbb\xbfjunk\r\n" + make_pdf(["머리말 앞에 다른 바이트가 있는 PDF"])
    assert "머리말" in extract_pages(data)[0]


_FONTS = ["/System/Library/Fonts/Supplemental/Times New Roman.ttf", "C:/Windows/Fonts/times.ttf"]


def test_ligatures_expanded():
    font = next((f for f in _FONTS if Path(f).exists()), None)
    if font is None:
        pytest.skip("합자 글리프가 있는 글꼴이 없습니다")
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((50, 72), "The pro\ufb01le", fontfile=font, fontname="tnr", fontsize=11)
    assert "profile" in extract_pages(doc.tobytes())[0]
