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
