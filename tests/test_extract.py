from itertools import pairwise
from pathlib import Path

import httpx
import pymupdf
import pytest
from conftest import make_docx, make_pdf, make_xlsx

from notion_pdf_mcp.crawler import SCAN_VERSION
from notion_pdf_mcp.extract import KINDS, extract_file
from notion_pdf_mcp.pdf import extract_pages
from notion_pdf_mcp.store import INVALID, NO_TEXT, OK, TOO_LARGE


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


# ---- 색인 대상 파일 추출 interface(extract_file) ----
MB = 1024 * 1024


def server(data: bytes, expire_first=False, status=200, log=None, expired_status=403, honor_range=True,
           stream=False):
    """data 를 주는 서버. expire_first 면 'fresh' 가 없는 URL 에 expired_status(만료된 서명 URL)로 응답한다.
    Range 도 처리한다. stream 이면 Content-Length 없이 나눠 보낸다."""
    def handler(req):
        if log is not None:
            log.append(str(req.url))
        if expire_first and "fresh" not in str(req.url):
            return httpx.Response(expired_status)
        if status != 200:
            return httpx.Response(status)
        h = req.headers.get("range")
        if stream:
            return httpx.Response(200, content=iter([data[i:i + 65536] for i in range(0, len(data), 65536)]))
        if not h or not honor_range:
            return httpx.Response(200, content=data)
        a, b = h.split("=", 1)[1].split("-")
        start, end = (max(0, len(data) - int(b)), len(data) - 1) if a == "" else (int(a), min(int(b), len(data) - 1))
        return httpx.Response(206, content=data[start:end + 1],
                              headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"})
    return httpx.Client(transport=httpx.MockTransport(handler))


def no_refresh():
    return None


def test_pdf_ok_with_normalized_sections():
    x = extract_file(server(make_pdf(["첫 쪽   본문\n둘째 줄"])), "https://s3/a.pdf", "pdf", no_refresh, MB)
    assert (x.status, x.error) == (OK, None)
    assert x.sections == [(None, "첫 쪽 본문 둘째 줄")]  # 줄바꿈·연속 공백을 한 칸으로
    assert x.size and x.size > 0


def test_pdf_without_text_layer_is_no_text():
    doc = pymupdf.open()
    doc.new_page()
    x = extract_file(server(doc.tobytes()), "https://s3/a.pdf", "pdf", no_refresh, MB)
    assert x.status == NO_TEXT and "스캔본" in x.error


def test_pdf_over_limit_is_too_large_with_size():
    data = make_pdf(["큰 파일"]) + b"\0" * (2 * MB)
    x = extract_file(server(data), "https://s3/a.pdf", "pdf", no_refresh, MB)
    assert (x.status, x.size, x.error, x.sections) == (TOO_LARGE, len(data), "1MB 초과", [])
    # Content-Length 가 없으면 받는 도중에 상한을 확인한다.
    x = extract_file(server(data, stream=True), "https://s3/a.pdf", "pdf", no_refresh, MB)
    assert x.status == TOO_LARGE and MB < x.size <= MB + 65536


def test_pdf_exactly_at_limit_is_extracted():
    data = make_pdf(["상한과 같은 크기의 계약서 본문입니다"])
    for stream in (False, True):
        x = extract_file(server(data, stream=stream), "https://s3/a.pdf", "pdf", no_refresh, len(data))
        assert (x.status, x.size) == (OK, len(data))


def test_sections_drop_control_chars(monkeypatch):
    from notion_pdf_mcp import extract
    monkeypatch.setattr(extract, "extract_pages", lambda data: ["소프트\xad하이픈과 NUL\x00 문자가 있는 쪽\n본문"])
    x = extract_file(server(make_pdf(["x"])), "https://s3/a.pdf", "pdf", no_refresh, MB)
    assert x.sections == [(None, "소프트하이픈과 NUL 문자가 있는 쪽 본문")]


def test_not_a_pdf_is_invalid():
    x = extract_file(server(b"<html>login</html>"), "https://s3/a.pdf", "pdf", no_refresh, MB)
    assert x.status == INVALID and x.sections == [] and x.error


def test_refresh_once_only_when_new_url_also_fails():
    for status in (400, 403):
        for kind in ("pdf", "docx"):
            calls: list = []

            def refresh(calls=calls):
                calls.append(1)
                return "https://s3/still-expired"
            with pytest.raises(httpx.HTTPStatusError):
                extract_file(server(b"x", expire_first=True, expired_status=status), "https://s3/old", kind, refresh, MB)
            assert len(calls) == 1


def test_expired_url_refreshed_once_for_pdf_and_office():
    for kind, data in (("pdf", make_pdf(["갱신된 URL 에서 받은 계약서 본문"])), ("docx", make_docx(["갱신된 URL 에서 받은 계약서 본문"]))):
        log: list = []
        x = extract_file(server(data, expire_first=True, log=log), "https://s3/old", kind,
                         lambda: "https://s3/fresh", MB)
        assert x.status == OK and "갱신된 URL" in x.sections[0][1]
        assert log[0] == "https://s3/old" and all("fresh" in u for u in log[1:])


def test_transient_http_error_raises():
    with pytest.raises(httpx.HTTPStatusError):
        extract_file(server(b"", status=503), "https://s3/a.pdf", "pdf", no_refresh, MB)
    with pytest.raises(httpx.HTTPStatusError):
        extract_file(server(b"", status=503), "https://s3/a.docx", "docx", no_refresh, MB)


def test_office_sections_normalized_keeping_lines_and_tabs():
    data = make_xlsx([("원가", [["항목", "설명   여러  칸"], ["예비\xad비", "매출액의 약 3%"]])])
    x = extract_file(server(data), "https://s3/a.xlsx", "xlsx", no_refresh, MB)
    assert x.status == OK and x.size == len(data)
    label, text = x.sections[0]
    assert label.startswith("시트 원가")
    assert "항목\t설명 여러 칸\n예비비\t매출액의 약 3%" in text  # 소프트 하이픈은 지운다


def test_office_on_range_ignoring_server_over_limit_is_too_large():
    data = make_docx(["범위 요청을 무시하는 서버의 큰 문서 본문"])
    x = extract_file(server(data, honor_range=False), "https://s3/a.docx", "docx", no_refresh, len(data) - 1)
    assert x.status == TOO_LARGE and x.sections == [] and x.error
    x = extract_file(server(data, honor_range=False), "https://s3/a.docx", "docx", no_refresh, len(data))
    assert x.status == OK


def test_office_without_text_is_no_text():
    x = extract_file(server(make_docx(["짧음"])), "https://s3/a.docx", "docx", no_refresh, MB)
    assert x.status == NO_TEXT and x.error == "추출한 텍스트가 거의 없음"


def test_office_not_zip_is_invalid():
    x = extract_file(server(b"\xd0\xcf\x11\xe0 DRM"), "https://s3/a.docx", "docx", no_refresh, MB)
    assert x.status == INVALID


# 버전별 색인 대상 형식. 형식을 바꾸면 crawler.SCAN_VERSION 을 올리고 새 항목을 추가한다(기존 항목은 고치지 않는다).
# 바뀌지 않아 다시 스캔하지 않는 페이지의 unsupported 첨부 파일은 SCAN_VERSION 을 올려야 다시 처리된다(docs/adr/0002).
KINDS_BY_SCAN_VERSION = {1: {"pdf", "docx", "pptx", "xlsx"}}


def test_scan_version_bumped_when_kinds_change():
    msg = "색인 대상 형식이 바뀌었으면 crawler.SCAN_VERSION 을 올리고 KINDS_BY_SCAN_VERSION 에 새 항목을 추가하세요."
    assert max(KINDS_BY_SCAN_VERSION) == SCAN_VERSION, msg
    assert set(KINDS.values()) == KINDS_BY_SCAN_VERSION[SCAN_VERSION], msg
    versions = sorted(KINDS_BY_SCAN_VERSION)
    assert all(KINDS_BY_SCAN_VERSION[a] != KINDS_BY_SCAN_VERSION[b] for a, b in pairwise(versions)), msg
