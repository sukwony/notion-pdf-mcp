import httpx
import pytest
from conftest import big_pdf, make_pdf

from notion_pdf_mcp.config import Settings
from notion_pdf_mcp.crawler import Indexer, file_id_from_url
from notion_pdf_mcp.notion import NotionError
from notion_pdf_mcp.store import Store

FID1 = "11111111-1111-1111-1111-111111111111"
FID2 = "22222222-2222-2222-2222-222222222222"


def s3(fid, name):
    return f"https://files.example/space/{fid}/{name}?X-Amz-Expires=3600"


def file_block(bid, fid, name, kind="file"):
    return {"id": bid, "type": kind, "has_children": False,
            kind: {"type": "file", "name": name, "file": {"url": s3(fid, name)}}}


class FakeNotion:
    def __init__(self):
        self.calls = 0
        self.pages = []
        self.children = {}

    def search_pages(self, newest_first=True):
        self.calls += 1
        yield from self.pages

    def block_children(self, bid):
        self.calls += 1
        if bid not in self.children and bid.startswith("gone"):
            raise NotionError(404, "not found")
        yield from self.children.get(bid, [])

    def block(self, bid):
        for blocks in self.children.values():
            for b in blocks:
                if b["id"] == bid:
                    return b
        raise NotionError(404, "nf")

    def page(self, pid):
        for p in self.pages:
            if p["id"] == pid:
                return p
        raise NotionError(404, "nf")

    def request(self, *a, **k):
        raise NotionError(404, "nf")


def page(pid, edited, props=None, parent=None):
    return {"id": pid, "last_edited_time": edited, "url": f"https://notion.so/{pid}",
            "parent": parent or {"type": "workspace", "workspace": True},
            "properties": {"이름": {"type": "title", "title": [{"plain_text": f"페이지 {pid}"}]}, **(props or {})}}


def make_http(files, counter):
    def handler(req):
        counter.append(req.url.path)
        for fid, data in files.items():
            if fid in req.url.path:
                return httpx.Response(200, content=data)
        return httpx.Response(404)
    return httpx.Client(transport=httpx.MockTransport(handler))


def setup(tmp_path):
    n = FakeNotion()
    toggle = {"id": "t1", "type": "toggle", "has_children": True, "toggle": {}}
    n.pages = [page("p1", "2026-01-02T00:00:00.000Z"),
               page("p2", "2026-01-01T00:00:00.000Z", props={
                   "첨부": {"type": "files", "files": [
                       {"name": "속성.pdf", "type": "file", "file": {"url": s3(FID2, "a.pdf")}},
                       {"name": "그림.png", "type": "file", "file": {"url": s3("33333333333333333333333333333333", "b.png")}},
                   ]}})]
    n.children = {"p1": [toggle], "t1": [file_block("b1", FID1, "중첩.pdf"),
                                         {"id": "ext", "type": "pdf", "has_children": False,
                                          "pdf": {"type": "external", "external": {"url": "https://x/y.pdf"}}}],
                  "p2": []}
    downloads = []
    files = {FID1: make_pdf(["중첩된 토글 안의 계약서 본문입니다", "둘째 쪽 내용"]),
             FID2: make_pdf(["데이터베이스 속성에 첨부한 견적서"])}
    store = Store(tmp_path / "i.db")
    idx = Indexer(n, store, Settings(), http=make_http(files, downloads))
    return n, store, idx, downloads


def test_file_id_from_url():
    assert file_id_from_url(s3(FID1, "x.pdf")) == FID1


def test_full_index_finds_nested_and_property_pdfs(tmp_path):
    _n, store, idx, downloads = setup(tmp_path)
    st = idx.run(full=True)
    assert st.files_indexed == 2 and len(downloads) == 2
    hits = store.search("계약서 본문")
    assert hits and hits[0].file_name == "중첩.pdf" and hits[0].section == 1 and hits[0].section_label == "1쪽"
    assert store.search("견적서")[0].notion_page_title == "페이지 p2"


def test_unchanged_pages_not_rescanned_or_redownloaded(tmp_path):
    n, _store, idx, downloads = setup(tmp_path)
    idx.run(full=True)
    calls_before = n.calls
    idx.run(full=True)
    assert len(downloads) == 2
    assert n.calls - calls_before == 1  # 검색 목록만 호출


def test_removed_block_and_lost_page_are_cleaned(tmp_path):
    n, store, idx, _ = setup(tmp_path)
    idx.run(full=True)
    n.children["t1"] = []
    n.pages[0]["last_edited_time"] = "2026-01-03T00:00:00.000Z"
    store.set_meta("last_ok_start", "2026-01-02T12:00:00Z")
    st = idx.run(full=False)
    assert st.pages_listed == 1
    assert store.search("계약서") == []
    n.pages = n.pages[:1]  # p2 접근 권한 상실
    idx.run(full=True)
    assert store.search("견적서") == []


def test_fatal_error_keeps_index(tmp_path):
    n, store, idx, _ = setup(tmp_path)
    idx.run(full=True)

    def boom(newest_first=True):
        raise NotionError(401, "unauthorized")
        yield

    n.search_pages = boom
    with pytest.raises(NotionError):
        idx.run(full=True)
    assert store.search("견적서")
    assert "401" in store.get_meta("last_error")


def test_incremental_stops_at_watermark(tmp_path):
    _n, store, idx, _ = setup(tmp_path)
    idx.run(full=True)
    store.set_meta("last_ok_start", "2026-06-01T00:00:00Z")
    st = idx.run(full=False)
    assert st.pages_listed == 0


def test_scanned_pdf_marked_no_text(tmp_path):
    _n, store, idx, _ = setup(tmp_path)
    import pymupdf
    doc = pymupdf.open(); doc.new_page(); blank = doc.tobytes()
    idx.http = make_http({FID1: blank, FID2: blank}, [])
    idx.run(full=True)
    assert store.status()["files"] == {"pdf": {"no_text": 2}}


def test_excluded_subtree(tmp_path):
    _n, store, idx, downloads = setup(tmp_path)
    idx.cfg.exclude_page_ids = {"p1"}
    idx.run(full=True)
    assert store.search("계약서") == [] and len(downloads) == 1


# ---- Office 파일·모든 첨부 파일 기록·스캔 버전 ----
from datetime import UTC

from conftest import make_docx, make_pptx, make_xlsx

from notion_pdf_mcp.crawler import SCAN_VERSION

FID3 = "33333333-3333-3333-3333-333333333333"
FID4 = "44444444-4444-4444-4444-444444444444"
FID5 = "55555555-5555-5555-5555-555555555555"
FID6 = "66666666-6666-6666-6666-666666666666"


def make_range_http(files, counter):
    def handler(req):
        counter.append((req.url.path, req.headers.get("range")))
        for fid, data in files.items():
            if fid in req.url.path:
                h = req.headers.get("range")
                if not data:
                    return httpx.Response(416)
                if not h:
                    return httpx.Response(200, content=data)
                a, b = h.split("=", 1)[1].split("-")
                start, end = (len(data) - int(b), len(data) - 1) if a == "" else (int(a), min(int(b), len(data) - 1))
                start = max(start, 0)
                return httpx.Response(206, content=data[start:end + 1],
                                      headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"})
        return httpx.Response(404)
    return httpx.Client(transport=httpx.MockTransport(handler))


def office_setup(tmp_path):
    n = FakeNotion()
    n.pages = [page("p1", "2026-01-02T00:00:00.000Z", props={
        # 표시 이름에 확장자가 없어도 URL 의 파일 이름으로 형식을 판별한다.
        "첨부": {"type": "files", "files": [
            {"name": "회사소개서", "type": "file", "file": {"url": s3(FID4, "intro.pptx")}}]}})]
    n.children = {"p1": [file_block("b1", FID3, "기술설명서.docx"),
                         file_block("b2", FID5, "공문.hwp"),
                         file_block("b3", FID6, "예산.xlsx")]}
    files = {FID3: make_docx(["위에 작성한 솔루션의 효과와 종래발명 대비 우수성 기재"]),
             FID4: make_pptx(["배터리 소비 전력 감소를 통한 배터리 효율성 증가"]),
             FID5: b"HWP binary",
             FID6: make_xlsx([("원가", [["일반관리 운영 예비비", 1000, "매출액의 약 3퍼센트"]])])}
    log = []
    store = Store(tmp_path / "i.db")
    idx = Indexer(n, store, Settings(), http=make_range_http(files, log))
    return n, store, idx, log


def test_office_files_indexed_and_unsupported_recorded(tmp_path):
    _n, store, idx, log = office_setup(tmp_path)
    st = idx.run(full=True)
    assert st.files_seen == 4 and st.files_indexed == 3
    hit = store.search("종래발명 대비 우수성")[0]
    assert (hit.file_name, hit.kind, hit.section_label) == ("기술설명서.docx", "docx", "구간 1")
    hit = store.search("배터리 소비 전력")[0]
    assert (hit.kind, hit.section_label, hit.file_name) == ("pptx", "슬라이드 1", "회사소개서")
    hit = store.search("예비비")[0]
    assert hit.section_label == "시트 원가" and "1000" not in hit.snippet
    assert not any(FID5 in path for path, _ in log)  # hwp 는 내려받지 않는다
    assert all(r is not None for path, r in log)  # Office 는 모두 Range 요청
    status = store.status()
    assert status["files"] == {"docx": {"ok": 1}, "pptx": {"ok": 1}, "xlsx": {"ok": 1}}
    assert status["unsupported_files"] == 1 and status["unsupported_top_extensions"] == {"hwp": 1}
    assert all(p["status"] != "unsupported" for p in status["problem_files"])


def test_invalid_office_file(tmp_path):
    _n, store, idx, _ = office_setup(tmp_path)
    idx.http = make_range_http({FID3: b"\xd0\xcf\x11\xe0 DRM", FID4: b"", FID6: b"x"}, [])
    idx.run(full=True)
    assert store.file(FID3)["status"] == "invalid"


def test_unsupported_row_processed_once_format_becomes_supported(tmp_path, monkeypatch):
    n, store, idx, _ = office_setup(tmp_path)
    idx.run(full=True)
    assert store.file(FID5)["status"] == "unsupported"
    # 같은 파일이 이후 버전에서 색인 대상 형식이 되면 다시 처리한다.
    from notion_pdf_mcp import crawler
    real = crawler.kind_of
    monkeypatch.setattr(crawler, "kind_of", lambda *names: "docx" if names[0].endswith(".hwp") else real(*names))
    n.pages[0]["last_edited_time"] = "2026-01-03T00:00:00.000Z"
    idx.run(full=True)
    assert store.file(FID5)["status"] == "invalid"  # 처리를 시도했다(합성 데이터라 ZIP 아님)


def test_old_scan_version_pages_rescanned_without_edit(tmp_path):
    _n, store, idx, _log = office_setup(tmp_path)
    idx.run(full=True)
    assert store.page("p1")["scan_version"] == SCAN_VERSION
    # 이전 버전 크롤러가 스캔한 상태를 흉내 낸다: 버전 0, Office 파일 기록 없음.
    store.db.execute("UPDATE pages SET scan_version=0")
    store.db.execute("DELETE FROM files")
    store.set_meta("full_scan_version", None)
    store.set_meta("last_ok_start", "2026-06-01T00:00:00Z")
    st = idx.run()  # 모드 지정 없음: 이 버전으로 전체 색인을 마친 적이 없으므로 전체 색인
    assert st.mode == "full" and st.pages_scanned == 1
    assert store.search("종래발명")
    st = idx.run()
    assert st.mode == "incremental"


def test_migrates_previous_schema(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE pages (id TEXT PRIMARY KEY, title TEXT, url TEXT, parent_type TEXT, parent_id TEXT,
        last_edited TEXT, scanned_edited TEXT, seen_run INTEGER);
    CREATE TABLE containers (id TEXT PRIMARY KEY, kind TEXT, title TEXT, parent_type TEXT, parent_id TEXT);
    CREATE TABLE files (file_id TEXT PRIMARY KEY, page_id TEXT NOT NULL, block_id TEXT, property TEXT, name TEXT,
        size INTEGER, page_count INTEGER, status TEXT, error TEXT, indexed_at TEXT, seen_run INTEGER);
    CREATE TABLE chunks (id INTEGER PRIMARY KEY, file_id TEXT NOT NULL, page_no INTEGER NOT NULL,
        text TEXT NOT NULL, compact TEXT NOT NULL);
    INSERT INTO pages VALUES ('p1','t','u','workspace',NULL,'2026-01-01','2026-01-01',1);
    INSERT INTO files VALUES ('f1','p1','b1',NULL,'a.pdf',1,1,'ok',NULL,'x',1);
    INSERT INTO files VALUES ('f2','p1','b2',NULL,'b.pdf',1,NULL,'not_pdf','PDF 아님','x',1);
    INSERT INTO files VALUES ('f3','p1','b3',NULL,'c.pdf',1,NULL,'excluded',NULL,'x',1);
    INSERT INTO chunks(file_id,page_no,text,compact) VALUES ('f1',1,'이전 버전 본문','이전버전본문');
    """)
    db.commit()
    db.close()
    s = Store(path)
    assert s.page("p1")["scan_version"] == 0
    assert s.file("f1")["kind"] == "pdf" and s.file("f2")["status"] == "invalid"
    assert s.search("이전 버전")[0].section_label == "1쪽"
    # 연결 테이블이 없던 버전: 파일마다 기록된 페이지로 연결을 하나씩 만든다
    assert [tuple(r) for r in s.db.execute(
        "SELECT file_id, page_id, block_id, excluded, seen_run FROM file_refs ORDER BY file_id")] == [
        ("f1", "p1", "b1", 0, 1), ("f2", "p1", "b2", 0, 1), ("f3", "p1", "b3", 1, 1)]
    s.db.execute("DELETE FROM file_refs WHERE file_id='f2'")
    Store(path)  # 두 번 열어도 문제없고, 열 때마다 다시 채우지는 않는다(색인 실행을 시작할 때 채운다)
    assert s.db.execute("SELECT count(*) FROM file_refs").fetchone()[0] == 2


# ---- 리뷰 반영 ----
def later(hours):
    """지금부터 hours 시간 뒤를 돌려주는 시계(error 재시도 간격 확인용)."""
    from datetime import datetime, timedelta
    return lambda: datetime.now(UTC) + timedelta(hours=hours)


def test_transient_error_retried_on_unchanged_page(tmp_path):
    n, store, idx, _downloads = setup(tmp_path)
    good = idx.http
    idx.http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503)))
    idx.run(full=True)
    assert store.file(FID1)["status"] == "error"
    idx.http = good
    idx.run(full=True)  # 페이지는 바뀌지 않았지만 일시적 오류가 있었으므로 다시 스캔한다
    assert store.file(FID1)["status"] == "ok" and store.search("계약서 본문")
    calls = n.calls
    idx.run(full=True)
    assert n.calls - calls == 1  # 성공한 뒤에는 다시 스캔하지 않는다


def test_encrypted_pdf_is_permanent_invalid(tmp_path):
    import pymupdf
    doc = pymupdf.open()
    doc.new_page().insert_text((50, 72), "secret")
    enc = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")
    _n, store, idx, downloads = setup(tmp_path)
    idx.http = make_http({FID1: enc, FID2: make_pdf(["견적서"])}, downloads)
    idx.run(full=True)
    assert store.file(FID1)["status"] == "invalid"
    before = len(downloads)
    idx.run(full=True)
    assert len(downloads) == before


def test_progress_saved_while_skipping_and_done_only_on_success(tmp_path):
    import json
    n, store, idx, _ = setup(tmp_path)
    n.pages = [page(f"q{i}", "2026-01-01T00:00:00.000Z") for i in range(30)]
    idx.run(full=True)
    seen = []
    real = store.set_meta

    def spy(k, v):
        if k == "progress":
            seen.append(json.loads(v))
        real(k, v)
    store.set_meta = spy
    idx.run(full=True)  # 모두 바뀌지 않은 페이지
    assert any(p["pages_listed"] == 25 and not p["done"] for p in seen)
    assert seen[-1]["done"] is True

    def boom(newest_first=True):
        yield n.pages[0]
        raise RuntimeError("목록 조회 실패")
    n.search_pages = boom
    with pytest.raises(RuntimeError):
        idx.run(full=True)
    assert seen[-1]["done"] is False


def test_kind_from_url_name_over_display_name():
    from notion_pdf_mcp.crawler import attachment_in_block
    ref = attachment_in_block(file_block("b", FID1, "x.docx") | {
        "file": {"type": "file", "name": "x.docx", "file": {"url": s3(FID1, "real.pdf")}}}, "p")
    assert ref.kind == "pdf"


def test_incremental_run_retries_error_files_after_interval(tmp_path):
    _n, store, idx, _downloads = setup(tmp_path)
    good = idx.http
    idx.http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503)))
    idx.run(full=True)
    assert store.file(FID1)["status"] == "error"
    idx.http = good
    idx.run(full=False)  # 마지막 시도 직후에는 다시 받지 않는다
    assert store.file(FID1)["status"] == "error"
    idx.clock = later(hours=13)
    st = idx.run(full=False)
    assert st.mode == "incremental" and store.file(FID1)["status"] == "ok"
    assert store.search("계약서 본문")


def test_error_retry_of_deleted_page_waits_for_interval(tmp_path):
    n, store, idx, _ = setup(tmp_path)
    good = idx.http
    idx.http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503)))
    idx.run(full=True)
    idx.http = good
    n.pages = n.pages[1:]  # p1 삭제
    idx.clock = later(hours=13)
    assert idx.run(full=False).errors  # 한 번 시도한다
    assert not idx.run(full=False).errors  # 12시간 안에는 다시 시도하지 않는다
    idx.run(full=True)
    assert store.file(FID1) is None  # 전체 색인에서 정리된다


def test_unreadable_nested_block_does_not_block_page(tmp_path):
    """하위 블록 하나를 읽지 못해도 나머지 첨부는 색인하고, 그 페이지는 스캔 완료로 기록하지 않는다."""
    n, store, idx, _ = setup(tmp_path)
    n.children["p1"].append({"id": "gone1", "type": "synced_block", "has_children": True, "synced_block": {}})
    st = idx.run(full=True)
    assert store.search("계약서 본문")
    assert any("gone1" in e for e in st.errors)
    assert store.page("p1")["scanned_edited"] in (None, "")


def test_file_kept_when_its_block_cannot_be_read(tmp_path):
    """읽지 못한 블록 안에 있을 수 있는 기존 파일은 지우지 않는다(전체 색인의 정리에서도)."""
    n, store, idx, _ = setup(tmp_path)
    idx.run(full=True)
    n.children["p1"] = [{"id": "gone1", "type": "synced_block", "has_children": True, "synced_block": {}}]
    n.pages[0]["last_edited_time"] = "2026-01-03T00:00:00.000Z"
    idx.run(full=True)
    assert store.search("계약서 본문")


# ---- 크기 상한을 올리면 too_large 파일을 다시 처리(#5) ----
def test_too_large_reprocessed_on_unchanged_page_after_limit_raised(tmp_path):
    n, store, _idx, downloads = setup(tmp_path)
    http = make_http({FID1: big_pdf(2, "상한을 넘던 보고서 본문입니다"), FID2: make_pdf(["견적서"])}, downloads)
    idx = Indexer(n, store, Settings(max_pdf_mb=1), http=http)
    idx.run(full=True)
    assert store.file(FID1)["status"] == "too_large"
    before = len(downloads)
    idx.run(full=False)
    assert len(downloads) == before  # 상한이 그대로면 다시 받지 않는다
    idx = Indexer(n, store, Settings(max_pdf_mb=3), http=http)
    idx.run(full=True)  # 전체 색인은 바뀌지 않은 페이지를 다시 스캔하지 않는다
    assert store.file(FID1)["status"] == "too_large"
    idx.run(full=False)  # 다음 증분 색인에서 처리한다
    assert store.file(FID1)["status"] == "ok" and store.search("상한을 넘던 보고서")
    assert len(downloads) == before + 1
    idx.run(full=False)
    assert len(downloads) == before + 1  # 처리한 뒤에는 다시 받지 않는다


def test_too_large_retry_of_unreadable_page_runs_once_per_limit(tmp_path):
    n, store, _idx, downloads = setup(tmp_path)
    http = make_http({FID1: big_pdf(2), FID2: make_pdf(["견적서"])}, downloads)
    Indexer(n, store, Settings(max_pdf_mb=1), http=http).run(full=True)
    n.pages = [p for p in n.pages if p["id"] != "p1"]  # 권한이 없어진 페이지(404)
    requested = []
    real_page = n.page
    n.page = lambda pid: requested.append(pid) or real_page(pid)
    idx = Indexer(n, store, Settings(max_pdf_mb=3), http=http)
    idx.run(full=False)
    idx.run(full=False)
    assert requested == ["p1"]  # 페이지 요청(404)을 실행마다 반복하지 않는다
    assert store.file(FID1)["status"] == "too_large"


def test_too_large_after_limit_lowered_reprocessed_when_raised_again(tmp_path):
    n, store, _idx, downloads = setup(tmp_path)
    fid3 = "44444444-4444-4444-4444-444444444444"
    http = make_http({FID1: make_pdf(["계약서"]), FID2: make_pdf(["견적서"]),
                      fid3: big_pdf(2, "상한을 내렸다 올린 보고서 본문")}, downloads)
    Indexer(n, store, Settings(max_pdf_mb=3), http=http).run(full=True)
    Indexer(n, store, Settings(max_pdf_mb=3), http=http).run(full=False)  # 상한 3MB 까지 재처리했다고 기록
    from datetime import datetime
    n.pages.insert(0, page("p3", datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")))  # 증분 색인이 보도록 지금 수정
    n.children["p3"] = [file_block("b3", fid3, "보고서.pdf")]
    Indexer(n, store, Settings(max_pdf_mb=1), http=http).run(full=False)  # 상한을 내린 동안 새로 첨부
    assert store.file(fid3)["status"] == "too_large"
    Indexer(n, store, Settings(max_pdf_mb=3), http=http).run(full=False)
    assert store.file(fid3)["status"] == "ok"


def test_leftover_temp_files_cleared_at_run_start(tmp_path):
    from notion_pdf_mcp.config import data_dir
    _n, _store, idx, _downloads = setup(tmp_path)
    (data_dir() / "tmp").mkdir(parents=True)
    (data_dir() / "tmp" / "tmpabc.pdf").write_bytes(b"partial")  # 강제 종료로 남은 파일
    idx.run(full=True)
    assert list((data_dir() / "tmp").iterdir()) == []


# ---- 여러 페이지에 연결된 파일(#8) ----
def synced_setup(tmp_path):
    """동기화 블록 원본(pa)과 사본(pb). 사본의 하위 블록은 원본과 같은 블록 id·파일 UUID 로 조회된다."""
    n = FakeNotion()
    n.pages = [page("pa", "2026-01-02T00:00:00.000Z"), page("pb", "2026-01-01T00:00:00.000Z")]
    shared = [file_block("b1", FID1, "공유.pdf")]
    n.children = {"pa": [{"id": "sa", "type": "synced_block", "has_children": True,
                          "synced_block": {"synced_from": None}}],
                  "pb": [{"id": "sb", "type": "synced_block", "has_children": True,
                          "synced_block": {"synced_from": {"type": "block_id", "block_id": "sa"}}}],
                  "sa": shared, "sb": shared}
    downloads = []
    store = Store(tmp_path / "i.db")
    idx = Indexer(n, store, Settings(), http=make_http({FID1: make_pdf(["동기화 블록의 회의록"])}, downloads))
    return n, store, idx, downloads


def refs_of(store, fid):
    return sorted(r[0] for r in store.db.execute("SELECT page_id FROM file_refs WHERE file_id=?", (fid,)))


def edit(n, pid, ts):
    """페이지를 수정한다. search 는 최근 수정 순이므로 목록 맨 앞으로 옮긴다."""
    pg = next(p for p in n.pages if p["id"] == pid)
    pg["last_edited_time"] = ts
    n.pages.remove(pg)
    n.pages.insert(0, pg)


@pytest.mark.parametrize("removed, kept", [("pa", "pb"), ("pb", "pa")])
def test_attachment_removed_from_one_page_stays_searchable(tmp_path, removed, kept):
    n, store, idx, downloads = synced_setup(tmp_path)
    idx.run(full=True)
    assert len(downloads) == 1 and refs_of(store, FID1) == ["pa", "pb"]
    n.children[removed] = []  # 한 페이지에서만 동기화 블록을 지움
    edit(n, removed, "2026-01-03T00:00:00.000Z")
    store.set_meta("last_ok_start", "2026-01-02T12:00:00Z")
    idx.run(full=False)
    hits = store.search("회의록")
    assert hits and hits[0].notion_page_title == f"페이지 {kept}"  # 대표 페이지가 남은 연결로 바뀐다
    n.children[kept] = []
    edit(n, kept, "2026-01-04T00:00:00.000Z")
    store.set_meta("last_ok_start", "2026-01-03T12:00:00Z")
    idx.run(full=False)
    assert store.file(FID1) is None and store.search("회의록") == []  # 두 페이지에서 모두 지우면 삭제
    assert refs_of(store, FID1) == []


def test_representative_follows_last_scanned_page(tmp_path):
    n, store, idx, _ = synced_setup(tmp_path)
    idx.run(full=True)
    assert refs_of(store, FID1) == ["pa", "pb"]
    first = store.file(FID1)["page_id"]
    other = "pa" if first == "pb" else "pb"
    edit(n, other, "2026-01-03T00:00:00.000Z")
    store.set_meta("last_ok_start", "2026-01-02T12:00:00Z")
    idx.run(full=False)
    assert store.file(FID1)["page_id"] == other


@pytest.mark.parametrize("trashed, kept", [("pa", "pb"), ("pb", "pa")])
def test_trashed_page_keeps_attachment_of_other_page(tmp_path, trashed, kept):
    n, store, idx, downloads = synced_setup(tmp_path)
    idx.run(full=True)
    next(p for p in n.pages if p["id"] == trashed)["in_trash"] = True
    st = idx.run(full=True)  # 다른 페이지는 바뀌지 않아 다시 스캔하지 않는다
    assert st.pages_scanned == 0 and st.removed_files == 0
    hits = store.search("회의록")
    assert hits and hits[0].notion_page_title == f"페이지 {kept}"
    assert len(downloads) == 1 and refs_of(store, FID1) == [kept]
    n.pages = []
    assert idx.run(full=True).removed_files == 1
    assert store.file(FID1) is None


def test_attachment_indexed_while_any_linked_page_not_excluded(tmp_path):
    n, store, idx, downloads = synced_setup(tmp_path)
    idx.cfg = Settings(exclude_page_ids={"pa"})
    idx.run(full=True)
    assert store.file(FID1)["status"] == "ok" and store.file(FID1)["page_id"] == "pb"
    edit(n, "pa", "2026-01-03T00:00:00.000Z")  # 제외 페이지를 나중에 다시 스캔해도 대표 페이지는 바뀌지 않는다
    store.set_meta("last_ok_start", "2026-01-02T12:00:00Z")
    idx.run(full=False)
    assert store.file(FID1)["page_id"] == "pb" and store.search("회의록")
    n.children["pb"] = []
    edit(n, "pb", "2026-01-04T00:00:00.000Z")
    store.set_meta("last_ok_start", "2026-01-03T12:00:00Z")
    idx.run(full=False)
    row = store.file(FID1)
    assert (row["status"], row["page_id"]) == ("excluded", "pa") and store.search("회의록") == []
    assert len(downloads) == 1


def test_trashing_last_included_page_marks_file_excluded(tmp_path):
    n, store, idx, _ = synced_setup(tmp_path)
    idx.cfg = Settings(exclude_page_ids={"pa"})
    idx.run(full=True)
    next(p for p in n.pages if p["id"] == "pb")["in_trash"] = True
    idx.run(full=True)  # prune 이 제외되지 않은 마지막 연결을 지운다
    row = store.file(FID1)
    assert (row["status"], row["page_id"]) == ("excluded", "pa") and store.search("회의록") == []


def test_files_without_links_survive_full_runs(tmp_path):
    # 마이그레이션 뒤에 이전 버전 코드가 기록한 파일(연결 없음)
    _n, store, idx, _ = setup(tmp_path)
    idx.run(full=True)
    store.db.execute("DELETE FROM file_refs")
    idx.run(full=True)
    st = idx.run(full=True)
    assert st.removed_files == 0 and store.search("계약서 본문") and store.search("견적서")
    assert refs_of(store, FID1) == ["p1"]


def test_representative_moved_by_old_code_is_linked(tmp_path):
    # 이전 버전 코드가 사본 페이지(pb)를 스캔하면 연결 없이 대표 페이지만 pb 로 바꾼다
    n, store, idx, _ = synced_setup(tmp_path)
    idx.run(full=True)
    store.db.execute("DELETE FROM file_refs WHERE page_id='pb'")
    store.db.execute("UPDATE files SET page_id='pb'")
    next(p for p in n.pages if p["id"] == "pa")["in_trash"] = True
    st = idx.run(full=True)  # pb 는 바뀌지 않아 다시 스캔하지 않는다
    assert st.removed_files == 0 and store.search("회의록") and refs_of(store, FID1) == ["pb"]


# ---- 블록 트리의 순환과 깊이 상한(#16) ----
def test_self_referencing_synced_block_does_not_loop(tmp_path, caplog):
    """원본 동기화 블록 안에 자기 자신의 참조 블록이 있으면 API 는 참조 블록의 하위 블록으로 원본의 하위 블록을
    돌려준다. 같은 블록을 다시 읽지 않고 끝내며, 페이지는 스캔 완료로 기록한다."""
    n = FakeNotion()
    n.pages = [page("p1", "2026-01-02T00:00:00.000Z")]
    ref = {"id": "r1", "type": "synced_block", "has_children": True,
           "synced_block": {"synced_from": {"type": "block_id", "block_id": "s1"}}}
    original = [file_block("b1", FID1, "데모.pdf"), ref]
    n.children = {"p1": [{"id": "s1", "type": "synced_block", "has_children": True,
                          "synced_block": {"synced_from": None}}],
                  "s1": original, "r1": original}
    store = Store(tmp_path / "i.db")
    idx = Indexer(n, store, Settings(), http=make_http({FID1: make_pdf(["부스 데모 구성"])}, []))
    with caplog.at_level("WARNING", logger="notion_pdf_mcp"):
        st = idx.run(full=True)
    assert not st.errors and store.search("부스 데모")
    assert n.calls <= 5  # 검색 1회 + p1·s1·r1 의 하위 블록 조회
    assert store.page("p1")["scanned_edited"] == "2026-01-02T00:00:00.000Z"
    assert any("r1" in r.getMessage() for r in caplog.records)


def test_same_original_referenced_twice_is_read_once_without_warning(tmp_path, caplog):
    """한 페이지에 같은 원본의 참조 블록이 둘 있으면 하위 블록 id 가 같다. 순환이 아니므로 경고하지 않는다."""
    n = FakeNotion()
    n.pages = [page("p1", "2026-01-02T00:00:00.000Z")]
    toggle = {"id": "t1", "type": "toggle", "has_children": True, "toggle": {}}
    shared = [toggle]
    n.children = {"p1": [{"id": "r1", "type": "synced_block", "has_children": True, "synced_block": {}},
                         {"id": "r2", "type": "synced_block", "has_children": True, "synced_block": {}}],
                  "r1": shared, "r2": shared, "t1": [file_block("b1", FID1, "공유.pdf")]}
    store = Store(tmp_path / "i.db")
    idx = Indexer(n, store, Settings(), http=make_http({FID1: make_pdf(["공유 회의록"])}, []))
    with caplog.at_level("WARNING", logger="notion_pdf_mcp"):
        st = idx.run(full=True)
    assert not st.errors and store.search("회의록")
    assert not caplog.records
    assert store.page("p1")["scanned_edited"] == "2026-01-02T00:00:00.000Z"


def test_too_deep_block_tree_recorded_as_unread(tmp_path, monkeypatch):
    """깊이 상한을 넘는 하위 블록은 읽지 않고 failed 에 기록한다. 그 위의 첨부는 색인하고 페이지는 스캔 완료로
    기록하지 않는다."""
    monkeypatch.setattr("notion_pdf_mcp.crawler.MAX_BLOCK_DEPTH", 3)
    n = FakeNotion()
    n.pages = [page("p1", "2026-01-02T00:00:00.000Z")]

    def toggle(i):
        return {"id": f"t{i}", "type": "toggle", "has_children": True, "toggle": {}}
    n.children = {"p1": [file_block("b1", FID1, "위.pdf"), toggle(1)], "t1": [toggle(2)], "t2": [toggle(3)],
                  "t3": [toggle(4)], "t4": [file_block("b2", FID2, "아래.pdf")]}
    store = Store(tmp_path / "i.db")
    files = {FID1: make_pdf(["위쪽 첨부"]), FID2: make_pdf(["아래쪽 첨부"])}
    idx = Indexer(n, store, Settings(), http=make_http(files, []))
    st = idx.run(full=True)
    assert store.search("위쪽") and not store.search("아래쪽")
    assert any("t3" in e for e in st.errors)
    assert store.page("p1")["scanned_edited"] in (None, "")
