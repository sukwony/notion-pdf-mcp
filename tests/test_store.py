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
                [("시트 원가 1–2행", "[원가]\n항목\t설명   여러  칸\n예비비\t매출액의 약 3%"),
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
