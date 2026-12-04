from notion_pdf_mcp.store import Store, make_snippet


def _store(tmp_path):
    s = Store(tmp_path / "t.db")
    s.upsert_page("p1", "샘플 페이지", "https://notion.so/p1", "page_id", "root", "2026-01-01T00:00:00.000Z", 1)
    s.upsert_page("root", "상위", "", "workspace", None, "2026-01-01T00:00:00.000Z", 1)
    s.save_file("f1", "p1", "b1", None, "가이드.pdf", "pdf", 10, "ok", None,
                [(None, "첫 쪽 소개"), (None, "주문시주의할점 취소 수수료가 발생할 수 있음"),
                 (None, "Loan policy 대출 운영 규정")], 1)
    return s


def test_whitespace_insensitive(tmp_path):
    s = _store(tmp_path)
    hits = s.search("주문 시 주의할")
    assert [h.section for h in hits] == [2]
    assert hits[0].notion_path == "상위"
    assert "**" in hits[0].snippet


def test_short_terms_and_mixed(tmp_path):
    s = _store(tmp_path)
    assert [h.section for h in s.search("대출")] == [3]
    assert [h.section for h in s.search("취소수수료 발생")] == [2]
    assert [h.section for h in s.search("대출 운영규정")] == [3]
    assert s.search("대출 주의할") == []


def test_case_insensitive_and_quotes(tmp_path):
    s = _store(tmp_path)
    assert [h.section for h in s.search("LOAN")] == [3]
    assert s.search('"따옴표"') == []
    assert s.search("50%") == []


def test_delete_and_prune(tmp_path):
    s = _store(tmp_path)
    s.save_file("f2", "p1", "b2", None, "old.pdf", "pdf", 1, "ok", None, [(None, "오래된 내용입니다")], 0)
    files, _ = s.prune(1)
    assert files == 1
    assert s.search("오래된") == []
    assert s.search("취소수수료")


def test_snippet_bolds_across_spaces():
    out = make_snippet("앞부분 조회 값 설정 뒷부분", ["조회값"])
    assert "**조회 값**" in out


def test_office_sections_keep_lines_and_labels(tmp_path):
    from notion_pdf_mcp import service
    from notion_pdf_mcp.config import db_path

    s = Store(db_path())
    s.upsert_page("p1", "예산 페이지", "https://notion.so/p1", "workspace", None, "2026-01-01T00:00:00.000Z", 1)
    s.save_file("x1", "p1", "b1", None, "예산.xlsx", "xlsx", 10, "ok", None,
                [("시트 원가 1–2행", "[원가]\n항목\t설명 여러 칸\n예비비\t매출액의 약 3%"),
                 ("시트 인건비", "[인건비]\n이름\t등급")], 1)
    hit = s.search("예비비 매출액")[0]
    assert (hit.kind, hit.section, hit.section_label, hit.section_count) == ("xlsx", 1, "시트 원가 1–2행", 2)
    assert "\n" not in hit.snippet and "\t" not in hit.snippet
    out = service.read_file("x1", "1-5")
    assert "--- [1] 시트 원가 1–2행 ---\n[원가]\n항목\t설명 여러 칸\n" in out
    assert "--- [2] 시트 인건비 ---" in out and "다음 구간" not in out
    assert service.search_files("등급")["results"][0]["section_label"] == "시트 인건비"


def test_parse_sections_formats():
    import pytest

    from notion_pdf_mcp.service import parse_sections

    assert parse_sections("3") == (3, 3)
    assert parse_sections(" 2 - 5 ") == (2, 5)
    assert parse_sections("") == (1, 1)
    assert parse_sections("1-1000") == (1, 10)
    for bad in ("0", "5-2", "2-", "-3", "1,3", "abc", "슬라이드 5", "2-5-7"):
        with pytest.raises(ValueError, match="형식"):
            parse_sections(bad)


def test_parse_sections_rejects_huge_numbers():
    import pytest

    from notion_pdf_mcp.service import parse_sections

    with pytest.raises(ValueError):
        parse_sections("99999999999999999999")


def test_short_term_ranks_before_limit(tmp_path):
    """2글자 검색어는 일치하는 구간이 많아도 많이 나온 구간을 먼저 돌려준다."""
    s = Store(tmp_path / "t.db")
    s.upsert_page("p1", "p", "", "workspace", None, "", 1)
    for i in range(2100):
        s.save_file(f"f{i}", "p1", None, None, f"{i}.pdf", "pdf", 1, "ok", None, [(None, "대출 한 번")], 1)
    s.save_file("best", "p1", None, None, "best.pdf", "pdf", 1, "ok", None, [(None, "대출 " * 6)], 1)
    assert s.search("대출", limit=1)[0].file_name == "best.pdf"


def test_unicode_normalized_and_control_chars(tmp_path):
    import unicodedata

    s = Store(tmp_path / "t.db")
    s.upsert_page("p1", "p", "", "workspace", None, "", 1)
    nfd = unicodedata.normalize("NFD", "근로계약서 해지 조항")
    s.save_file("f1", "p1", None, None, "a.pdf", "pdf", 2, "ok", None,
                [(None, nfd), (None, "앞부분\x00뒷부분 끝 The proﬁle")], 1)
    assert [h.section for h in s.search("근로계약서")] == [1]
    assert [h.section for h in s.search("해지")] == [1]
    assert [h.section for h in s.search("끝")] == [2]
    assert [h.section for h in s.search("profile")] == [2]
    assert s.search("\x00") == []
    assert s.search("ab\x00c") == []


def test_snippet_keeps_literal_asterisks():
    assert make_snippet("계좌 110-****-1234 입금", ["입금"]) == "계좌 110-****-1234 **입금**"
    assert make_snippet("주문시 주의", ["주문", "시주의"]) == "**주문시 주의**"


def test_finds_chunks_stored_by_previous_version(tmp_path):
    """이전 버전은 NFKC 없이 compact 를 저장했다. ㈜·①·전각 문자 검색어로 그런 구간도 찾는다."""
    s = Store(tmp_path / "t.db")
    s.upsert_page("p1", "p", "", "workspace", None, "", 1)
    s.save_file("f1", "p1", None, None, "a.pdf", "pdf", 1, "ok", None, [(None, "x")], 1)
    old = "㈜가나다 제①항 ＡＩ모델 100㎡"
    s.db.execute("DELETE FROM chunks WHERE file_id='f1'")
    s.db.execute("INSERT INTO chunks(file_id, page_no, text, compact) VALUES ('f1', 1, ?, ?)",
                 (old, old.replace(" ", "").lower()))
    for q in ("㈜가나다", "①", "ＡＩ모델", "㎡"):  # 이전 버전에서 찾던 검색어
        assert [h.file_id for h in s.search(q)] == ["f1"], q
    assert "**㈜가나다**" in s.search("㈜가나다")[0].snippet


# ---- 첨부 파일 처리 상태 규칙 ----
from datetime import UTC, datetime, timedelta

from notion_pdf_mcp.store import ERROR, EXCLUDED, INVALID, OK, TOO_LARGE, UNSUPPORTED


def _begin(s, fid, kind="pdf", excluded=False, run=2, page="p1", name="a.pdf", max_bytes=100):
    return s.begin_file(fid, page, "b", None, name, kind, excluded, run, max_bytes)


def test_begin_file_decides_what_to_extract(tmp_path):
    s = Store(tmp_path / "t.db")
    assert _begin(s, "new") is True  # 처음 보는 색인 대상 파일
    assert s.file("new") is None  # 추출 결과를 저장하기 전에는 기록하지 않는다
    assert _begin(s, "hwp", kind=None) is False
    assert s.file("hwp")["status"] == UNSUPPORTED
    assert _begin(s, "hwp", kind="docx") is True  # 형식이 색인 대상이 되면 다시 추출
    for status in (OK, INVALID):
        s.save_file(status, "p1", "b", None, "a.pdf", "pdf", 1, status, None, [(None, f"{status} 파일 본문")], 1)
        assert _begin(s, status, run=3, page="p2", name="새 이름.pdf") is False
        row = s.file(status)
        assert (row["seen_run"], row["page_id"], row["name"]) == (3, "p2", "새 이름.pdf")
    assert s.search("ok 파일 본문")  # 구간을 지우지 않는다
    s.save_file("err", "p1", "b", None, "a.pdf", "pdf", 1, ERROR, "503", None, 1)
    assert _begin(s, "err") is True  # error 는 다시 추출


def test_too_large_reextracted_only_when_limit_reaches_recorded_size(tmp_path):
    s = Store(tmp_path / "t.db")
    s.save_file("big", "p1", "b", None, "a.pdf", "pdf", 150, TOO_LARGE, "100MB 초과", None, 1)
    s.save_file("unknown", "p2", "b", None, "b.docx", "docx", None, TOO_LARGE, "Range 미지원", None, 1)
    s.save_file("ok", "p3", "b", None, "c.pdf", "pdf", 10, OK, None, None, 1)
    assert s.too_large_retry_pages(149) == []
    assert _begin(s, "big", max_bytes=149) is False  # 상한이 그대로면 다시 받지 않는다
    assert s.too_large_retry_pages(150) == ["p1"]  # 크기를 모르는 파일은 대상이 아니다
    assert _begin(s, "big", max_bytes=150) is True
    assert _begin(s, "unknown", kind="docx", max_bytes=10**9) is False


def test_begin_file_excluded_drops_sections(tmp_path):
    s = _store(tmp_path)
    assert _begin(s, "f1", excluded=True) is False
    assert s.file("f1")["status"] == EXCLUDED and s.search("대출") == []
    assert _begin(s, "f1") is True  # 제외 목록에서 빠지면 다시 추출
    assert _begin(s, "x", kind=None, excluded=True) is False
    assert s.file("x")["status"] == EXCLUDED  # 색인 대상이 아닌 형식이어도 excluded 를 우선한다


def test_sync_page_files_keeps_missing_files_when_scan_incomplete(tmp_path):
    s = _store(tmp_path)
    s.save_file("f2", "p1", "b2", None, "b.pdf", "pdf", 1, OK, None, [(None, "둘째 파일 본문")], 1)
    s.save_file("other", "p2", "b", None, "c.pdf", "pdf", 1, OK, None, [(None, "다른 페이지")], 1)
    s.sync_page_files("p1", {"f2"}, run=2, complete=False)
    assert s.file("f1")["seen_run"] == 2  # 읽지 못한 블록 안에 있을 수 있으므로 유지
    assert s.file("other")["seen_run"] == 1  # 다른 페이지의 파일은 건드리지 않는다
    s.prune(2)  # 이번 실행에서 기록되지 않은 파일(f2: 처리 결과를 저장하지 않음, other)은 정리된다
    assert s.file("f1") is not None and s.file("f2") is None and s.file("other") is None
    s.save_file("f3", "p1", "b3", None, "d.pdf", "pdf", 1, OK, None, [(None, "셋째")], 3)
    s.save_file("q", "p2", "b", None, "q.pdf", "pdf", 1, OK, None, [(None, "다른 페이지")], 3)
    s.sync_page_files("p1", {"f3"}, run=3, complete=True)
    assert s.file("f1") is None  # 페이지에서 빠진 파일은 바로 지운다
    assert s.file("f3") is not None and s.file("q") is not None


def test_keep_page_files_protects_from_prune(tmp_path):
    s = _store(tmp_path)
    s.save_file("other", "p2", "b", None, "c.pdf", "pdf", 1, OK, None, None, 1)
    s.keep_page_files("p1", 5)
    assert s.prune(5)[0] == 1  # 다른 페이지의 파일만 정리된다
    assert s.file("f1") is not None and s.file("other") is None


def test_claim_error_retry_pages_waits_for_interval(tmp_path):
    s = Store(tmp_path / "t.db")
    s.save_file("e1", "p1", "b", None, "a.pdf", "pdf", None, ERROR, "503", None, 1)
    s.save_file("ok", "p2", "b", None, "b.pdf", "pdf", 1, OK, None, None, 1)
    now = datetime.now(UTC)
    assert list(s.claim_error_retry_pages(now)) == []  # 방금 실패했다
    t = now + timedelta(hours=13)
    assert list(s.claim_error_retry_pages(t)) == ["p1"]
    assert list(s.claim_error_retry_pages(t + timedelta(hours=1))) == []  # 시도 시각이 갱신되었다
    assert list(s.claim_error_retry_pages(t + timedelta(hours=13))) == ["p1"]


def test_claim_error_retry_pages_stamps_only_claimed_page_errors(tmp_path):
    s = Store(tmp_path / "t.db")
    for fid, pid in (("e1", "p1"), ("e2", "p2")):
        s.save_file(fid, pid, "b", None, "a.pdf", "pdf", None, ERROR, "503", None, 1)
    s.save_file("ok1", "p1", "b", None, "b.pdf", "pdf", 1, OK, None, None, 1)
    ok_at = s.file("ok1")["indexed_at"]
    t = datetime.now(UTC) + timedelta(hours=13)
    it = s.claim_error_retry_pages(t)
    first = next(it)
    del it  # 실행이 중간에 끝났다
    assert s.file("ok1")["indexed_at"] == ok_at  # error 파일만 시도 시각을 기록한다
    assert list(s.claim_error_retry_pages(t)) == [p for p in ("p1", "p2") if p != first]


def test_shared_file_kept_when_scan_incomplete_and_unlinked_per_page(tmp_path):
    s = _store(tmp_path)
    assert _begin(s, "f1", page="p2") is False  # 다른 페이지에서도 본다(동기화 블록 사본)
    s.sync_page_files("p1", set(), run=3, complete=False)
    assert s.db.execute("SELECT seen_run FROM file_refs WHERE file_id='f1' AND page_id='p1'").fetchone()[0] == 3
    s.sync_page_files("p1", set(), run=3, complete=True)
    assert s.file("f1")["page_id"] == "p2" and s.search("대출")  # p2 와의 연결이 남아 있다
    s.sync_page_files("p2", set(), run=3, complete=True)
    assert s.file("f1") is None and s.search("대출") == []


def test_stale_link_from_interrupted_extraction_is_dropped(tmp_path):
    s = Store(tmp_path / "t.db")
    assert _begin(s, "new", page="p1") is True  # 추출 전에 실행이 중단됨
    assert _begin(s, "new", page="p2", excluded=True) is False
    assert s.file("new")["status"] == EXCLUDED
    assert [r[0] for r in s.db.execute("SELECT page_id FROM file_refs WHERE file_id='new'")] == ["p2"]
    assert _begin(s, "other", page="p1") is True  # 이번에는 파일 행 없이 실행이 끝남
    assert s.prune(5) == (1, 0)  # 남은 연결은 지우지만 삭제한 파일 수에는 포함하지 않는다(new 만 해당)
