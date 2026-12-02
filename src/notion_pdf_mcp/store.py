"""SQLite 색인 저장소와 검색.

공백 처리: PDF 추출기마다 한국어 띄어쓰기를 다르게 복원한다(공백 누락·과도한 줄바꿈).
그래서 검색은 공백을 모두 제거한 `compact` 열을 기준으로 하고, 검색어도 단어별로 공백을 제거해 AND 로 비교한다.
FTS5 trigram 은 3글자 미만 단어를 찾지 못하므로, 그런 단어는 LIKE 조건으로 처리한다.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS pages (
    id TEXT PRIMARY KEY,
    title TEXT,
    url TEXT,
    parent_type TEXT,
    parent_id TEXT,
    last_edited TEXT,
    scanned_edited TEXT,      -- 블록을 마지막으로 스캔했을 때의 last_edited
    seen_run INTEGER
);

-- 페이지가 아닌 상위 항목(블록·데이터베이스) 정보. 경로 표시와 제외 목록 확인에 사용한다.
CREATE TABLE IF NOT EXISTS containers (
    id TEXT PRIMARY KEY,
    kind TEXT,
    title TEXT,
    parent_type TEXT,
    parent_id TEXT
);

CREATE TABLE IF NOT EXISTS files (
    file_id TEXT PRIMARY KEY,  -- Notion 업로드 파일 UUID (S3 경로 기준, 변하지 않음)
    page_id TEXT NOT NULL,
    block_id TEXT,             -- 블록 첨부면 블록 id, 속성 첨부면 NULL
    property TEXT,             -- 속성 첨부면 속성 이름
    name TEXT,
    size INTEGER,
    page_count INTEGER,
    status TEXT,               -- ok | no_text | too_large | not_pdf | error | excluded
    error TEXT,
    indexed_at TEXT,
    seen_run INTEGER
);
CREATE INDEX IF NOT EXISTS files_page ON files(page_id);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY,
    file_id TEXT NOT NULL,
    page_no INTEGER NOT NULL,
    text TEXT NOT NULL,
    compact TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_file ON chunks(file_id, page_no);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    compact, content='chunks', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, compact) VALUES (new.id, new.compact);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, compact) VALUES ('delete', old.id, old.compact);
END;
"""

_WS = re.compile(r"\s+")


def compact(s: str) -> str:
    return _WS.sub("", s).lower()


def normalize_text(s: str) -> str:
    return _WS.sub(" ", s).strip()


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@dataclass
class Hit:
    file_id: str
    file_name: str
    pdf_page: int
    pdf_page_count: int
    snippet: str
    notion_page_title: str
    notion_url: str
    notion_path: str
    page_last_edited: str


class Store:
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript(SCHEMA)

    # ---- meta ----
    def get_meta(self, key: str) -> str | None:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    def set_meta(self, key: str, value: str | None) -> None:
        if value is None:
            self.db.execute("DELETE FROM meta WHERE key=?", (key,))
        else:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))

    # ---- pages / containers ----
    def upsert_page(self, pid: str, title: str, url: str, parent_type: str, parent_id: str | None,
                    last_edited: str, run: int) -> None:
        self.db.execute(
            """INSERT INTO pages(id,title,url,parent_type,parent_id,last_edited,seen_run)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET title=excluded.title, url=excluded.url,
                 parent_type=excluded.parent_type, parent_id=excluded.parent_id,
                 last_edited=excluded.last_edited, seen_run=excluded.seen_run""",
            (pid, title, url, parent_type, parent_id, last_edited, run),
        )

    def page(self, pid: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM pages WHERE id=?", (pid,)).fetchone()

    def mark_scanned(self, pid: str, last_edited: str) -> None:
        self.db.execute("UPDATE pages SET scanned_edited=? WHERE id=?", (last_edited, pid))

    def container(self, cid: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM containers WHERE id=?", (cid,)).fetchone()

    def upsert_container(self, cid: str, kind: str, title: str, parent_type: str, parent_id: str | None) -> None:
        self.db.execute("INSERT OR REPLACE INTO containers VALUES (?,?,?,?,?)",
                        (cid, kind, title, parent_type, parent_id))

    # ---- files ----
    def file(self, file_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM files WHERE file_id=?", (file_id,)).fetchone()

    def files_of_page(self, pid: str) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT file_id FROM files WHERE page_id=?", (pid,))]

    def touch_file(self, file_id: str, page_id: str, block_id: str | None, prop: str | None,
                   name: str, run: int) -> None:
        self.db.execute(
            "UPDATE files SET page_id=?, block_id=?, property=?, name=?, seen_run=? WHERE file_id=?",
            (page_id, block_id, prop, name, run, file_id),
        )

    def save_file(self, file_id: str, page_id: str, block_id: str | None, prop: str | None, name: str,
                  size: int | None, status: str, error: str | None, pages: list[str] | None, run: int) -> None:
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("DELETE FROM chunks WHERE file_id=?", (file_id,))
            self.db.execute(
                """INSERT OR REPLACE INTO files(file_id,page_id,block_id,property,name,size,page_count,
                   status,error,indexed_at,seen_run) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (file_id, page_id, block_id, prop, name, size, len(pages) if pages else None,
                 status, error, now_iso(), run),
            )
            for i, t in enumerate(pages or [], start=1):
                text = normalize_text(t)
                c = compact(text)
                if c:
                    self.db.execute("INSERT INTO chunks(file_id,page_no,text,compact) VALUES (?,?,?,?)",
                                    (file_id, i, text, c))

    def delete_file(self, file_id: str) -> None:
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("DELETE FROM chunks WHERE file_id=?", (file_id,))
            self.db.execute("DELETE FROM files WHERE file_id=?", (file_id,))

    def prune(self, run: int) -> tuple[int, int]:
        """이번 전체 색인에서 보지 못한 페이지·파일을 삭제한다."""
        gone = [r[0] for r in self.db.execute("SELECT file_id FROM files WHERE seen_run IS NOT ?", (run,))]
        for f in gone:
            self.delete_file(f)
        n = self.db.execute("DELETE FROM pages WHERE seen_run IS NOT ?", (run,)).rowcount
        return len(gone), n

    # ---- 조회 ----
    def path_of(self, pid: str, limit: int = 12) -> str:
        names: list[str] = []
        cur_type, cur = "page_id", pid
        for _ in range(limit):
            if cur is None or cur_type == "workspace":
                break
            if cur_type == "page_id":
                r = self.page(cur)
            else:
                r = self.container(cur)
            if r is None:
                break
            if r["title"] and cur != pid:
                names.append(r["title"])
            cur_type, cur = r["parent_type"], r["parent_id"]
        return " / ".join(reversed(names))

    def search(self, query: str, limit: int = 10) -> list[Hit]:
        terms = [compact(t) for t in query.split()]
        terms = [t for t in dict.fromkeys(terms) if t]
        if not terms:
            return []
        long_terms = [t for t in terms if len(t) >= 3]
        short_terms = [t for t in terms if len(t) < 3]
        where, params = [], []
        for t in short_terms:
            esc = t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("c.compact LIKE ? ESCAPE '\\'")
            params.append(f"%{esc}%")
        sql = (
            "SELECT c.file_id, c.page_no, c.text, c.compact, f.name, f.page_count, f.page_id, "
            "p.title AS ptitle, p.url AS purl, p.last_edited AS pedited "
        )
        if long_terms:
            match = " AND ".join('"' + t.replace('"', '""') + '"' for t in long_terms)
            sql += ("FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid "
                    "JOIN files f ON f.file_id = c.file_id LEFT JOIN pages p ON p.id = f.page_id "
                    "WHERE chunks_fts MATCH ? ")
            params.insert(0, match)
            if where:
                sql += "AND " + " AND ".join(where) + " "
            sql += "ORDER BY bm25(chunks_fts) LIMIT 500"
        else:
            sql += ("FROM chunks c JOIN files f ON f.file_id = c.file_id LEFT JOIN pages p ON p.id = f.page_id "
                    "WHERE " + " AND ".join(where) + " LIMIT 2000")
        rows = self.db.execute(sql, params).fetchall()
        if not long_terms:
            rows.sort(key=lambda r: -sum(r["compact"].count(t) for t in terms))
        hits = []
        for r in rows[:limit]:
            hits.append(Hit(
                file_id=r["file_id"], file_name=r["name"] or "", pdf_page=r["page_no"],
                pdf_page_count=r["page_count"] or 0, snippet=make_snippet(r["text"], terms),
                notion_page_title=r["ptitle"] or "", notion_url=r["purl"] or "",
                notion_path=self.path_of(r["page_id"]), page_last_edited=r["pedited"] or "",
            ))
        return hits

    def read(self, file_id: str, first: int, last: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT page_no, text FROM chunks WHERE file_id=? AND page_no BETWEEN ? AND ? ORDER BY page_no",
            (file_id, first, last),
        ).fetchall()

    def status(self) -> dict:
        q = lambda s: self.db.execute(s).fetchall()  # noqa: E731
        by_status = {r[0]: r[1] for r in q("SELECT status, count(*) FROM files GROUP BY status")}
        problems = [dict(r) for r in q(
            "SELECT f.file_id, f.name, f.status, f.error, p.title AS page_title, p.url AS page_url "
            "FROM files f LEFT JOIN pages p ON p.id=f.page_id WHERE f.status NOT IN ('ok','excluded') "
            "ORDER BY f.indexed_at DESC LIMIT 50")]
        meta = {r[0]: r[1] for r in q("SELECT key, value FROM meta WHERE key != 'running'")}
        return {
            "pages_known": q("SELECT count(*) FROM pages")[0][0],
            "pdf_files": by_status,
            "pdf_pages_indexed": q("SELECT count(*) FROM chunks")[0][0],
            "runs": meta,
            "problem_files": problems,
        }


def make_snippet(text: str, terms: list[str], width: int = 90) -> str:
    """공백을 무시하고 검색어 위치를 찾아 앞뒤 문맥을 잘라 내고 검색어를 **굵게** 표시한다."""
    pats = [re.compile(r"\s*".join(map(re.escape, t)), re.IGNORECASE) for t in terms]
    first = None
    for p in pats:
        m = p.search(text)
        if m and (first is None or m.start() < first.start()):
            first = m
    if first is None:
        return text[: width * 2] + ("…" if len(text) > width * 2 else "")
    a = max(0, first.start() - width)
    b = min(len(text), first.end() + width)
    s = text[a:b]
    for p in pats:
        s = p.sub(lambda m: f"**{m.group(0)}**", s)
    s = s.replace("****", "")  # 붙어 있는 강조 구간 합치기
    return ("…" if a > 0 else "") + s + ("…" if b < len(text) else "")
