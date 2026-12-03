import io

import httpx
import pytest
from conftest import make_docx, make_pptx, make_xlsx, make_zip

from notion_pdf_mcp import office
from notion_pdf_mcp.errors import InvalidFile, TooLarge
from notion_pdf_mcp.extract import kind_of
from notion_pdf_mcp.office import extract_office, has_text
from notion_pdf_mcp.remote import RangeFile


def ex(data: bytes, kind: str):
    return extract_office(io.BytesIO(data), kind)


def test_kind_of_prefers_first_name_and_falls_back():
    assert kind_of("보고서.DOCX ") == "docx"
    assert kind_of("표시 이름", "a.pptx") == "pptx"
    assert kind_of("a.hwp", "a.hwp") is None
    assert kind_of("old.doc") is None


def test_docx_body_header_footnote_and_split_runs():
    textbox = ("<w:p><w:r><mc:AlternateContent><mc:Choice Requires=\"wps\"><w:txbxContent>"
               "<w:p><w:r><w:t>글상자 문구</w:t></w:r></w:p></w:txbxContent></mc:Choice>"
               "<mc:Fallback><w:txbxContent><w:p><w:r><w:t>글상자 문구</w:t></w:r></w:p></w:txbxContent>"
               "</mc:Fallback></mc:AlternateContent></w:r></w:p>")
    data = make_docx(["발명의 효과", "Nets|P|resso".replace("|", "</w:t></w:r><w:r><w:t>")],
                     header="가나다 대외비", footnote="각주 내용", extra_body=textbox)
    secs = ex(data, "docx")
    assert len(secs) == 1 and secs[0].label == "구간 1"
    text = secs[0].text
    assert "NetsPresso" in text
    assert text.count("글상자 문구") == 1  # mc:Fallback 사본은 읽지 않는다
    assert "가나다 대외비" in text and "각주 내용" in text
    assert "\t" not in text  # 문단 서식의 탭 위치 정의는 텍스트가 아니다
    assert text.split("\n")[0] == "발명의 효과"


def test_docx_sections_split_at_paragraph_boundaries():
    paras = [f"{i}번 문단 " + "가" * 290 for i in range(20)]  # 문단당 약 300자
    secs = ex(make_docx(paras), "docx")
    assert [s.label for s in secs] == ["구간 1", "구간 2", "구간 3", "구간 4"]  # 6+6+6+2 문단
    for s in secs:
        assert len(s.text) <= office.SECTION_CHARS
        assert all(line.split("번")[0].isdigit() for line in s.text.split("\n"))  # 문단 중간에서 끊지 않음


def test_pptx_order_notes_and_fields():
    data = make_pptx(["둘째로 보이는 슬라이드", "첫 슬라이드 제목"], order=[2, 1], notes={1: "발표자 노트 문장"})
    secs = ex(data, "pptx")
    assert [s.label for s in secs] == ["슬라이드 1", "슬라이드 2"]
    assert secs[0].text == "첫 슬라이드 제목"
    assert secs[1].text.split("\n") == ["둘째로 보이는 슬라이드", "[노트]", "발표자 노트 문장"]
    assert "99" not in secs[0].text  # 슬라이드 번호 필드는 읽지 않는다


def test_xlsx_strings_only_with_sheet_names():
    data = make_xlsx([
        ("인건비", [["이름", "등급", 3.5], [("inline", "인라인 값"), 28250000], [("str", "수식 결과")]]),
        ("빈 시트", []),
    ])
    secs = ex(data, "xlsx")
    assert [s.label for s in secs] == ["시트 인건비", "시트 빈 시트"]
    assert secs[0].text.split("\n") == ["[인건비]", "이름\t등급", "인라인 값", "수식 결과"]
    assert "28250000" not in secs[0].text and "3.5" not in secs[0].text
    assert secs[1].text == "[빈 시트]" and secs[1].body_chars == 0


def test_xlsx_large_sheet_split_by_row_ranges():
    rows = [[f"{i}행 항목", "설명 " + "나" * 40] for i in range(1, 201)]
    secs = ex(make_xlsx([("목록", rows)]), "xlsx")
    assert len(secs) > 1
    assert secs[0].label.startswith("시트 목록 1–")
    first_end = int(secs[0].label.split("–")[1].rstrip("행"))
    assert secs[1].label.startswith(f"시트 목록 {first_end + 1}–")
    assert secs[-1].label.endswith("–200행")
    assert all(s.text.startswith("[목록]\n") for s in secs)


def test_xlsx_phonetic_runs_ignored():
    data = make_zip({
        "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                           'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                           '<sheets><sheet name="S" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                      '<Relationship Id="rId1" Type="x/worksheet" Target="worksheets/sheet1.xml"/>'
                                      '</Relationships>',
        "xl/sharedStrings.xml": '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                                '<si><r><t>東京</t></r><rPh><t>トウキョウ</t></rPh></si></sst>',
        "xl/worksheets/sheet1.xml": '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                                    '<sheetData><row><c t="s"><v>0</v></c></row></sheetData></worksheet>',
    })
    assert ex(data, "xlsx")[0].text == "[S]\n東京"


def test_not_a_zip_is_invalid():
    with pytest.raises(InvalidFile):
        ex(b"\xd0\xcf\x11\xe0 encrypted or DRM", "docx")
    with pytest.raises(InvalidFile):
        ex(make_zip({"other.txt": "x"}), "docx")


def test_text_xml_cap(monkeypatch):
    monkeypatch.setattr(office, "MAX_TEXT_XML_BYTES", 100)
    with pytest.raises(TooLarge):
        ex(make_docx(["가" * 200]), "docx")


def test_has_text():
    assert not has_text(ex(make_pptx(["", ""]), "pptx"))
    assert has_text(ex(make_docx(["충분히 긴 본문 문장입니다 열다섯 글자 이상"]), "docx"))


# ---- Range 요청 ----
def range_server(data: bytes, log: list, honor_range=True, expire_first=False):
    state = {"expired": expire_first}

    def handler(req):
        if state["expired"] and "fresh" not in str(req.url):
            return httpx.Response(403)
        h = req.headers.get("range")
        log.append(h)
        if not data:
            return httpx.Response(416)
        if not honor_range or not h:
            return httpx.Response(200, content=data)
        spec = h.split("=", 1)[1]
        a, b = spec.split("-")
        if a == "":
            start, end = max(0, len(data) - int(b)), len(data) - 1
        else:
            start, end = int(a), min(int(b), len(data) - 1)
        return httpx.Response(206, content=data[start:end + 1],
                              headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_range_reads_only_text_parts_of_large_pptx():
    import os
    media = os.urandom(5 * 1024 * 1024)  # 압축되지 않는 5MB 이미지
    data = make_pptx(["회사 소개 슬라이드"] * 3, media=media)
    log: list = []
    f = RangeFile(range_server(data, log), "https://s3/x.pptx", lambda: None, 100)
    secs = extract_office(f, "pptx")
    assert [s.text for s in secs] == ["회사 소개 슬라이드"] * 3
    assert f.size == len(data)
    assert f.transferred < 512 * 1024 and f.requests <= 6


def test_range_ignored_falls_back_to_full_download_with_limit():
    data = make_docx(["범위 요청 미지원 서버"])
    f = RangeFile(range_server(data, [], honor_range=False), "https://s3/x.docx", lambda: None, 10 * 1024 * 1024)
    assert "범위 요청 미지원 서버" in extract_office(f, "docx")[0].text
    with pytest.raises(TooLarge):
        RangeFile(range_server(data, [], honor_range=False), "https://s3/x.docx", lambda: None, 100)


def test_range_expired_url_refreshed_once():
    data = make_docx(["갱신된 URL"])
    refreshed = []

    def refresh():
        refreshed.append(1)
        return "https://s3/fresh.docx"

    f = RangeFile(range_server(data, [], expire_first=True), "https://s3/old.docx", refresh, 100)
    assert "갱신된 URL" in extract_office(f, "docx")[0].text
    assert refreshed == [1]


def test_range_empty_object_is_invalid():
    with pytest.raises(InvalidFile):
        RangeFile(range_server(b"", []), "https://s3/empty.xlsx", lambda: None, 100)


def test_range_prefetch_handles_scattered_parts():
    import os
    import zipfile
    src = zipfile.ZipFile(io.BytesIO(make_pptx([f"슬라이드 본문 {i}" for i in range(20)],
                                               notes={i: f"노트 {i}" for i in range(1, 21)})))
    parts = {}
    for k, name in enumerate(src.namelist()):
        parts[name] = src.read(name)
        if k % 10 == 9:
            parts[f"ppt/media/pad{k}.bin"] = os.urandom(2 * 1024 * 1024)  # 파트 10개마다 2MB 이미지
    data = make_zip(parts)
    log: list = []
    f = RangeFile(range_server(data, log), "https://s3/x.pptx", lambda: None, 100)
    secs = extract_office(f, "pptx")
    assert len(secs) == 20 and secs[0].text.endswith("노트 1")
    clusters = len([n for n in parts if n.startswith("ppt/media/pad")]) + 1
    assert f.requests <= clusters + 3, log  # 파트마다 요청하지 않고 가까운 파트끼리 합쳐서 받는다
    assert f.transferred < len(data) // 10


# ---- 리뷰 반영: Strict OOXML, 파트 크기, 손상 파트, 문서 본문 파트 경로, 구간 합치기 상한 ----
STRICT_R = "http://purl.oclc.org/ooxml/officeDocument/relationships"


def _to_strict(data: bytes) -> bytes:
    import zipfile
    src = zipfile.ZipFile(io.BytesIO(data))
    old = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    return make_zip({n: src.read(n).replace(old.encode(), STRICT_R.encode()) for n in src.namelist()})


def test_strict_ooxml_xlsx_and_pptx_order():
    secs = ex(_to_strict(make_xlsx([("요약", [["엄격 형식 통합 문서 본문"]])])), "xlsx")
    assert secs and "엄격 형식 통합 문서 본문" in secs[0].text
    secs = ex(_to_strict(make_pptx(["첫 번째 파일 슬라이드", "두 번째 파일 슬라이드"], order=[2, 1])), "pptx")
    assert [s.text for s in secs] == ["두 번째 파일 슬라이드", "첫 번째 파일 슬라이드"]


def test_every_part_size_checked_before_reading(monkeypatch):
    data = make_xlsx([("A", [["짧은 문자열"]])])
    import zipfile
    src = zipfile.ZipFile(io.BytesIO(data))
    parts = {n: src.read(n) for n in src.namelist()}
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(b"<sheets>", b"<!--" + b"x" * 5000 + b"--><sheets>")
    monkeypatch.setattr(office, "MAX_TEXT_XML_BYTES", 2000)
    with pytest.raises(TooLarge):
        ex(make_zip(parts), "xlsx")


def test_corrupt_part_is_invalid():
    data = bytearray(make_docx(["손상된 압축 데이터가 들어 있는 문서 본문입니다 " * 20]))
    import zipfile
    info = zipfile.ZipFile(io.BytesIO(bytes(data))).getinfo("word/document.xml")
    start = info.header_offset + 30 + len(info.filename) + len(info.extra)
    for k in range(start + 5, start + 15):
        data[k] ^= 0xFF
    with pytest.raises(InvalidFile):
        ex(bytes(data), "docx")


def test_docx_main_part_from_root_rels():
    from conftest import REL, W
    doc = f"<w:document {W}><w:body><w:p><w:r><w:t>다른 이름의 본문 파트에서 읽은 문장</w:t></w:r></w:p></w:body></w:document>"
    rel = (f'<Relationships {REL}><Relationship Id="rId1" Target="/word/document2.xml" '
           'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/></Relationships>')
    secs = ex(make_zip({"_rels/.rels": rel, "word/document2.xml": doc}), "docx")
    assert "다른 이름의 본문 파트에서 읽은 문장" in secs[0].text


def test_docx_nested_paragraphs_and_fallback_once():
    from conftest import w_p
    textbox = (f"<w:p><w:r><mc:AlternateContent><mc:Choice><w:txbxContent>{w_p('글상자 안의 문장')}</w:txbxContent>"
               f"</mc:Choice><mc:Fallback><w:txbxContent>{w_p('글상자 안의 문장')}</w:txbxContent></mc:Fallback>"
               "</mc:AlternateContent></w:r></w:p>")
    text = ex(make_docx(["바깥 문단 첫 줄"], extra_body=textbox), "docx")[0].text
    assert text.count("글상자 안의 문장") == 1 and "바깥 문단 첫 줄" in text


def test_prefetch_merge_size_capped():
    import os
    import zipfile
    src = zipfile.ZipFile(io.BytesIO(make_pptx([f"슬라이드 본문 {i}" for i in range(30)])))
    parts = {}
    for name in src.namelist():
        parts[name] = src.read(name)
        if name.startswith("ppt/slides/slide"):
            parts[name + ".pad"] = os.urandom(900 * 1024)  # 슬라이드마다 1MB 미만 이미지가 끼어 있다
    data = make_zip(parts)
    f = RangeFile(range_server(data, []), "https://s3/x.pptx", lambda: None, 100)
    assert len(extract_office(f, "pptx")) == 30
    from notion_pdf_mcp.remote import MAX_MERGED
    assert max(len(d) for _, d in f._blocks) <= MAX_MERGED + 64 * 1024


def test_range_rejects_response_for_other_offset():
    data = make_docx(["구간 응답 확인용 문서"])
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(206, content=data[-64:], headers={"Content-Range": f"bytes {len(data) - 64}-{len(data) - 1}/{len(data)}"})
        return httpx.Response(200, content=data)

    f = RangeFile(httpx.Client(transport=httpx.MockTransport(handler)), "https://s3/x", lambda: None, 10**7)
    with pytest.raises(RuntimeError):
        f.seek(0)
        f.read(10)
