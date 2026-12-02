from notion_pdf_mcp.store import Store, make_snippet


def _store(tmp_path):
    s = Store(tmp_path / "t.db")
    s.upsert_page("p1", "샘플 페이지", "https://notion.so/p1", "page_id", "root", "2026-01-01T00:00:00.000Z", 1)
    s.upsert_page("root", "상위", "", "workspace", None, "2026-01-01T00:00:00.000Z", 1)
    s.save_file("f1", "p1", "b1", None, "가이드.pdf", 10, "ok", None,
                ["첫 쪽 소개", "주문시주의할점 취소 수수료가 발생할 수 있음", "Loan policy 대출 운영 규정"], 1)
    return s


def test_whitespace_insensitive(tmp_path):
    s = _store(tmp_path)
    hits = s.search("주문 시 주의할")
    assert [h.pdf_page for h in hits] == [2]
    assert hits[0].notion_path == "상위"
    assert "**" in hits[0].snippet


def test_short_terms_and_mixed(tmp_path):
    s = _store(tmp_path)
    assert [h.pdf_page for h in s.search("대출")] == [3]
    assert [h.pdf_page for h in s.search("취소수수료 발생")] == [2]
    assert [h.pdf_page for h in s.search("대출 운영규정")] == [3]
    assert s.search("대출 주의할") == []


def test_case_insensitive_and_quotes(tmp_path):
    s = _store(tmp_path)
    assert [h.pdf_page for h in s.search("LOAN")] == [3]
    assert s.search('"따옴표"') == []
    assert s.search("50%") == []


def test_delete_and_prune(tmp_path):
    s = _store(tmp_path)
    s.save_file("f2", "p1", "b2", None, "old.pdf", 1, "ok", None, ["오래된 내용입니다"], 0)
    files, _ = s.prune(1)
    assert files == 1
    assert s.search("오래된") == []
    assert s.search("취소수수료")


def test_snippet_bolds_across_spaces():
    out = make_snippet("앞부분 조회 값 설정 뒷부분", ["조회값"])
    assert "**조회 값**" in out
