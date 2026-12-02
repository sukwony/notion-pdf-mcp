import httpx
import pytest

from notion_pdf_mcp.config import Settings
from notion_pdf_mcp.crawler import Indexer, file_id_from_url
from notion_pdf_mcp.notion import NotionError
from notion_pdf_mcp.store import Store
from conftest import make_pdf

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
    n, store, idx, downloads = setup(tmp_path)
    st = idx.run(full=True)
    assert st.pdfs_indexed == 2 and len(downloads) == 2
    hits = store.search("계약서 본문")
    assert hits and hits[0].file_name == "중첩.pdf" and hits[0].pdf_page == 1
    assert store.search("견적서")[0].notion_page_title == "페이지 p2"


def test_unchanged_pages_not_rescanned_or_redownloaded(tmp_path):
    n, store, idx, downloads = setup(tmp_path)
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
    n, store, idx, _ = setup(tmp_path)
    idx.run(full=True)
    store.set_meta("last_ok_start", "2026-06-01T00:00:00Z")
    st = idx.run(full=False)
    assert st.pages_listed == 0


def test_scanned_pdf_marked_no_text(tmp_path):
    n, store, idx, _ = setup(tmp_path)
    import pymupdf
    doc = pymupdf.open(); doc.new_page(); blank = doc.tobytes()
    idx.http = make_http({FID1: blank, FID2: blank}, [])
    idx.run(full=True)
    assert store.status()["pdf_files"] == {"no_text": 2}


def test_excluded_subtree(tmp_path):
    n, store, idx, downloads = setup(tmp_path)
    idx.cfg.exclude_page_ids = {"p1"}
    idx.run(full=True)
    assert store.search("계약서") == [] and len(downloads) == 1
