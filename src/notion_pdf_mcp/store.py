"""SQLite 색인 저장소와 검색.

색인 대상 파일은 구간(PDF 쪽, pptx 슬라이드, xlsx 시트·행 범위, docx 일정 길이 부분) 단위로 저장한다.

공백 처리: PDF 추출기마다 한국어 띄어쓰기를 다르게 복원한다(공백 누락·과도한 줄바꿈).
그래서 검색은 공백을 모두 제거한 `compact` 열을 기준으로 하고, 검색어도 단어별로 공백을 제거해 AND 로 비교한다.
FTS5 trigram 은 3글자 미만 단어를 찾지 못하므로, 그런 단어는 LIKE 조건으로 처리한다.
"""

from __future__ import annotations

import re
import sqlite3
import time
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

# 처리 상태(GLOSSARY.md). files.status 에 저장하는 값이다.
OK = "ok"
NO_TEXT = "no_text"
TOO_LARGE = "too_large"
INVALID = "invalid"
UNSUPPORTED = "unsupported"
ERROR = "error"
EXCLUDED = "excluded"
# 영구 결과: 다시 처리해도 같으므로 다시 처리하지 않는다. 단 unsupported 는 형식이 색인 대상이 되면(docs/adr/0002),
# too_large 는 크기 상한이 기록된 크기 이상으로 올라가면 다시 처리한다.
# error 는 ERROR_RETRY_HOURS 뒤에, excluded 는 첨부 파일을 다시 볼 때마다 다시 판단한다.
FINAL_STATUSES = (OK, NO_TEXT, TOO_LARGE, INVALID, UNSUPPORTED)
ERROR_RETRY_HOURS = 12  # 일시적 오류(error) 파일을 다시 시도하는 최소 간격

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
    seen_run INTEGER,
    scan_version INTEGER NOT NULL DEFAULT 0  -- 스캔한 크롤러 버전(crawler.SCAN_VERSION 보다 낮으면 다시 스캔)
);

-- 페이지가 아닌 상위 항목(블록·데이터베이스) 정보. 경로 표시와 제외 목록 확인에 사용한다.
CREATE TABLE IF NOT EXISTS containers (
    id TEXT PRIMARY KEY,
    kind TEXT,
    title TEXT,
    parent_type TEXT,
    parent_id TEXT
);

-- page_id·block_id·property 는 대표 페이지(검색 결과에 표시하는 연결)다. 연결 전체는 file_refs 에 있다.
CREATE TABLE IF NOT EXISTS files (
    file_id TEXT PRIMARY KEY,  -- Notion 업로드 파일 UUID (S3 경로 기준, 변하지 않음)
    page_id TEXT NOT NULL,
    block_id TEXT,             -- 블록 첨부면 블록 id, 속성 첨부면 NULL
    property TEXT,             -- 속성 첨부면 속성 이름
    name TEXT,
    kind TEXT,                 -- pdf | docx | pptx | xlsx, 색인 대상이 아니면 NULL
    size INTEGER,
    page_count INTEGER,        -- 구간 수
    status TEXT,               -- 처리 상태(위의 OK 등 상수)
    error TEXT,
    indexed_at TEXT,
    -- 어느 연결에서든 마지막으로 본 실행. 정리(prune)는 file_refs.seen_run 을 기준으로 하고, 연결이 없는 파일만 이 값을 쓴다
    seen_run INTEGER
);
CREATE INDEX IF NOT EXISTS files_page ON files(page_id);

-- 연결(GLOSSARY.md): 첨부 파일이 어느 페이지에 있는지. 동기화 블록 사본을 조회하면 원본과 같은 파일이 조회되므로
-- 파일 하나가 여러 페이지에 연결될 수 있다. 파일은 연결이 하나도 남지 않을 때 삭제한다(docs/adr/0003).
-- 한 페이지 안에서는 파일마다 연결 하나만 기록한다(크롤러가 페이지 안의 같은 파일을 한 번만 처리한다).
CREATE TABLE IF NOT EXISTS file_refs (
    file_id TEXT NOT NULL,
    page_id TEXT NOT NULL,
    block_id TEXT,
    property TEXT,
    excluded INTEGER NOT NULL DEFAULT 0,  -- 이 페이지가 제외 목록에 포함되면 1
    seen_run INTEGER,
    PRIMARY KEY (file_id, page_id)
);
CREATE INDEX IF NOT EXISTS file_refs_page ON file_refs(page_id);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY,
    file_id TEXT NOT NULL,
    page_no INTEGER NOT NULL,  -- 구간 번호(1부터)
    label TEXT,                -- 구간 표시 이름(예: "슬라이드 3"). PDF 는 NULL 이고 "N쪽"으로 표시한다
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

# 이전 버전 DB 에 없는 열. SCHEMA 의 CREATE TABLE IF NOT EXISTS 는 기존 표에 열을 추가하지 않는다.
_ADDED_COLUMNS = [
    ("pages", "scan_version", "INTEGER NOT NULL DEFAULT 0"),
    ("files", "kind", "TEXT"),
    ("chunks", "label", "TEXT"),
]


# 제어 문자(NUL 등)와 소프트 하이픈. NUL 이 있으면 LIKE 비교가 그 뒤를 보지 못하고 FTS 구문 오류가 난다.
# extract.py 의 _CTRL(저장할 구간 텍스트 정규화)과 같은 문자 집합이다. 바꾸면 함께 바꾼다.
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\xad]")


def compact(s: str) -> str:
    """검색 비교용 문자열. 한글 자모 분리형(NFD)·호환 문자·합자를 NFKC 로 맞추고 공백·제어 문자를 지운다.
    저장하는 본문과 검색어에 모두 적용하므로 양쪽이 같은 형태가 된다."""
    return _WS.sub("", _CTRL.sub("", unicodedata.normalize("NFKC", s))).lower()


def _legacy_compact(s: str) -> str:
    """NFKC 를 적용하지 않던 이전 compact. 이전 버전이 색인한 구간은 이 형태로 저장되어 있다."""
    return _WS.sub("", _CTRL.sub("", s)).lower()


def term_forms(term: str) -> list[str]:
    """검색어 하나를 비교할 형태들. 이전 버전이 저장한 구간(NFKC 미적용)도 찾도록 두 형태를 모두 쓴다."""
    return [t for t in dict.fromkeys((compact(term), _legacy_compact(term))) if t]


def section_label(page_no: int, label: str | None) -> str:
    return label or f"{page_no}쪽"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Hit:
    file_id: str
    file_name: str
    kind: str
    section: int
    section_label: str
    section_count: int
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
        self._migrate()

    def _missing_columns(self) -> list[tuple[str, str, str]]:
        return [(t, c, d) for t, c, d in _ADDED_COLUMNS
                if c not in {r[1] for r in self.db.execute(f"PRAGMA table_info({t})")}]

    def _migrate(self) -> None:
        if self._missing_columns():
            # 열 추가와 기존 행 갱신을 한 트랜잭션으로 처리한다. 색인 프로세스와 MCP 서버가 동시에 열어도
            # 쓰기 잠금을 잡은 뒤 다시 확인하므로 같은 열을 두 번 추가하지 않는다.
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                for table, col, decl in self._missing_columns():
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                    if (table, col) == ("files", "kind"):
                        self.db.execute("UPDATE files SET kind='pdf'")  # 이전 버전은 PDF 만 기록했다
        # 이전 버전의 not_pdf → invalid. 바꿀 행이 있을 때만 쓴다(MCP 조회마다 쓰기 잠금을 잡지 않도록).
        if self.db.execute("SELECT 1 FROM files WHERE status='not_pdf' LIMIT 1").fetchone():
            self.db.execute("UPDATE files SET status=? WHERE status='not_pdf'", (INVALID,))
        # 연결 테이블이 없던 버전의 DB. 표를 만든 뒤 채우기 전에 종료되어도 다시 채우도록 완료 여부를 meta 에 기록한다.
        # 이후 이전 버전 코드가 기록한 파일은 색인 실행을 시작할 때 link_unlinked_files 가 처리한다.
        if self.get_meta("file_refs_ready") is None:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self.get_meta("file_refs_ready") is None:
                    self.link_unlinked_files()
                    self.set_meta("file_refs_ready", "1")

    def link_unlinked_files(self) -> int:
        """대표 페이지와의 연결이 없는 파일마다 그 연결을 만들고, 만든 개수를 돌려준다.

        연결 테이블이 없던 버전의 DB, 또는 마이그레이션 뒤에 이전 버전 코드가 기록한 파일이 해당한다(이전 버전은
        연결 없이 대표 페이지를 바꾼다). 이 코드에서는 대표 페이지를 항상 연결 중에서 고르므로 해당하는 파일이 없다.
        그런 파일은 바뀌지 않은 대표 페이지에서 본 것으로 기록되지 않아 전체 색인의 prune 에서 지워지므로,
        색인 실행을 시작할 때마다 호출한다. 다른 페이지의 연결은 그 페이지를 다시 스캔할 때 추가된다(docs/adr/0003)."""
        return self.db.execute(
            "INSERT OR IGNORE INTO file_refs(file_id,page_id,block_id,property,excluded,seen_run) "
            "SELECT file_id, page_id, block_id, property, coalesce(status=?, 0), seen_run FROM files f "
            "WHERE NOT EXISTS (SELECT 1 FROM file_refs r WHERE r.file_id=f.file_id AND r.page_id=f.page_id)", (EXCLUDED,)).rowcount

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

    def mark_scanned(self, pid: str, last_edited: str, version: int) -> None:
        self.db.execute("UPDATE pages SET scanned_edited=?, scan_version=? WHERE id=?", (last_edited, version, pid))

    def container(self, cid: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM containers WHERE id=?", (cid,)).fetchone()

    def upsert_container(self, cid: str, kind: str, title: str, parent_type: str, parent_id: str | None) -> None:
        self.db.execute("INSERT OR REPLACE INTO containers VALUES (?,?,?,?,?)",
                        (cid, kind, title, parent_type, parent_id))

    # ---- files ----
    def file(self, file_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM files WHERE file_id=?", (file_id,)).fetchone()

    def begin_file(self, file_id: str, page_id: str, block_id: str | None, prop: str | None, name: str,
                   kind: str | None, excluded: bool, run: int, max_bytes: int) -> bool:
        """스캔한 페이지에서 찾은 첨부 파일을 기록하고, 본문을 추출해야 하면 True 를 돌려준다.

        True 면 호출자가 추출한 뒤 결과를 save_file 로 기록해야 한다(그 전에는 파일 행이 이번 실행에서 본 것으로
        기록되지 않는다. 연결은 먼저 기록한다).
        False 면 여기서 기록을 마쳤다:
        - 영구 결과로 끝난 파일은 연결·대표 페이지·이름만 갱신한다. unsupported 인데 형식(kind)이 생겼으면,
          too_large 인데 기록된 크기가 지금 크기 상한(max_bytes) 이하이면 다시 추출한다(크기를 모르면 다시 추출하지 않는다.
          Range 미지원 서버의 Office 파일, 텍스트 XML 상한을 넘은 Office 파일 등).
          Content-Length 없이 받다가 멈춘 PDF 는 받은 데까지의 크기가 기록되므로 상한을 올릴 때마다 한 번 다시 받는다.
          이 조건은 too_large_retry_pages 와 같다. 바꾸면 함께 바꾼다.
        - 제외 목록에 포함된 페이지(하위 페이지 포함)의 파일(excluded=True)은 excluded 로 기록하고 기존 구간을 지운다.
          색인 대상이 아닌 형식이어도 excluded 를 우선한다.
        - 색인 대상이 아닌 형식(kind=None)은 내려받지 않고 unsupported 로 기록한다(docs/adr/0002).

        이 페이지와 파일의 연결을 기록한다. 제외 여부는 연결마다 기록하고, 제외되지 않은 연결이 하나라도 있으면
        제외하지 않는다. 대표 페이지는 _choose_representative 가 정한다.
        """
        old = self.file(file_id)
        if old is None:  # 처음 보는 파일. 남아 있는 연결은 추출 도중 중단된 실행이 남긴 것이므로 지운다
            self.db.execute("DELETE FROM file_refs WHERE file_id=?", (file_id,))
        self._link(file_id, page_id, block_id, prop, excluded, run)
        if excluded and old is not None and self.db.execute(
                "SELECT 1 FROM file_refs WHERE file_id=? AND excluded=0 LIMIT 1", (file_id,)).fetchone():
            excluded = False
        if old is not None and not excluded and old["status"] in FINAL_STATUSES \
                and not (old["status"] == UNSUPPORTED and kind) \
                and not (old["status"] == TOO_LARGE and old["size"] is not None and old["size"] <= max_bytes):
            self.db.execute("UPDATE files SET name=?, seen_run=? WHERE file_id=?", (name, run, file_id))
            self._choose_representative(file_id, page_id)
            return False
        if excluded or kind is None:
            self.save_file(file_id, page_id, block_id, prop, name, kind, None,
                           EXCLUDED if excluded else UNSUPPORTED, None, None, run)
            return False
        return True

    def _link(self, file_id: str, page_id: str, block_id: str | None, prop: str | None, excluded: bool,
              run: int) -> None:
        self.db.execute(
            """INSERT INTO file_refs(file_id,page_id,block_id,property,excluded,seen_run) VALUES (?,?,?,?,?,?)
               ON CONFLICT(file_id,page_id) DO UPDATE SET block_id=excluded.block_id, property=excluded.property,
                 excluded=excluded.excluded, seen_run=excluded.seen_run""",
            (file_id, page_id, block_id, prop, int(excluded), run),
        )

    def _choose_representative(self, file_id: str, prefer_page: str | None) -> None:
        """대표 페이지를 정한다. 제외되지 않은 연결을 우선하고, 그중 prefer_page(방금 본 페이지),
        그다음 가장 최근에 본 연결을 고른다."""
        r = self.db.execute(
            "SELECT page_id, block_id, property FROM file_refs WHERE file_id=? "
            "ORDER BY excluded, page_id IS ? DESC, seen_run DESC LIMIT 1", (file_id, prefer_page)).fetchone()
        if r is not None:
            self.db.execute("UPDATE files SET page_id=?, block_id=?, property=? WHERE file_id=?",
                            (r["page_id"], r["block_id"], r["property"], file_id))

    def keep_page_files(self, page_id: str, run: int) -> None:
        """페이지의 첨부 파일을 모두 이번 실행에서 본 것으로 기록한다(전체 색인의 prune 에서 지우지 않는다).
        바뀌지 않아 다시 스캔하지 않은 페이지, 스캔하지 못한 페이지(404 등)에 쓴다.
        이 페이지와의 연결만 기록한다. 대표 페이지가 다른 페이지인 파일도 해당한다."""
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("UPDATE file_refs SET seen_run=? WHERE page_id=?", (run, page_id))
            self.db.execute("UPDATE files SET seen_run=? WHERE file_id IN "
                            "(SELECT file_id FROM file_refs WHERE page_id=?)", (run, page_id))

    def sync_page_files(self, page_id: str, present: set[str], run: int, complete: bool) -> None:
        """스캔한 페이지에 더는 없는 첨부 파일(present 에 없는 기존 파일)을 정리한다.

        complete=False(읽지 못한 블록이 있음)면 그 블록 안의 파일일 수 있으므로 지우지 않고 본 것으로 기록한다.
        지우는 것은 이 페이지와의 연결이다. 파일은 다른 페이지와의 연결이 남아 있으면 유지한다(_unlink).
        """
        gone = [r[0] for r in self.db.execute("SELECT file_id FROM file_refs WHERE page_id=?", (page_id,))
                if r[0] not in present]
        for fid in gone:
            if complete:
                self._unlink(fid, page_id)
            else:
                self.db.execute("UPDATE file_refs SET seen_run=? WHERE file_id=? AND page_id=?", (run, fid, page_id))
                self.db.execute("UPDATE files SET seen_run=? WHERE file_id=?", (run, fid))

    def _unlink(self, file_id: str, page_id: str) -> bool:
        """연결 하나를 지운다. 남은 연결이 없으면 파일을 삭제하고 True 를 돌려준다.
        남은 연결이 모두 제외 대상이면 excluded 로 기록하고 구간을 지운다. 대표 페이지는 남은 연결 중에서 다시 고른다."""
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("DELETE FROM file_refs WHERE file_id=? AND page_id=?", (file_id, page_id))
            left = self.db.execute("SELECT count(*), sum(excluded=0) FROM file_refs WHERE file_id=?",
                                   (file_id,)).fetchone()
            if left[0] == 0:
                return self._delete_file_rows(file_id)
            if not left[1]:
                self.db.execute("DELETE FROM chunks WHERE file_id=?", (file_id,))
                self.db.execute("UPDATE files SET status=?, size=NULL, page_count=NULL, error=NULL, indexed_at=? "
                                "WHERE file_id=? AND status IS NOT ?", (EXCLUDED, now_iso(), file_id, EXCLUDED))
            self._choose_representative(file_id, None)
        return False

    def claim_error_retry_pages(self, now: datetime | None = None) -> Iterator[str]:
        """일시적 오류(error) 파일이 있고 마지막 시도 후 ERROR_RETRY_HOURS 가 지난 페이지(파일의 대표 페이지) id 를
        하나씩 돌려준다. 파일이 여러 페이지에 연결되어 있어도 대표 페이지 하나만 다시 스캔하면 다시 추출된다.

        돌려주기 직전에 그 페이지 error 파일의 시도 시각을 기록한다(now 에 호출 후 지난 시간을 더한 시각).
        그래서 페이지를 다시 스캔하지 못해도(삭제·휴지통 등) ERROR_RETRY_HOURS 뒤에만 다시 돌려주고,
        실행이 중간에 끝나면 남은 페이지는 다음 실행에서 돌려준다.
        """
        now = now or datetime.now(UTC)
        cutoff = _iso(now - timedelta(hours=ERROR_RETRY_HOURS))
        pids = [r[0] for r in self.db.execute(
            "SELECT DISTINCT page_id FROM files WHERE status=? AND indexed_at < ?", (ERROR, cutoff))]
        started = time.monotonic()
        for pid in pids:
            at = now + timedelta(seconds=time.monotonic() - started)
            self.db.execute("UPDATE files SET indexed_at=? WHERE page_id=? AND status=?", (_iso(at), pid, ERROR))
            yield pid

    def too_large_retry_pages(self, max_bytes: int) -> list[str]:
        """기록된 크기가 지금 크기 상한(max_bytes) 이하인 too_large 파일의 대표 페이지 id.
        크기 상한을 올리면 바뀌지 않은 페이지의 파일도 다시 처리하도록 한다(begin_file 이 다시 추출한다).
        크기를 모르는 파일(size 가 NULL)은 다시 처리하지 않는다. 조건은 begin_file 과 같다. 바꾸면 함께 바꾼다."""
        return [r[0] for r in self.db.execute(
            "SELECT DISTINCT page_id FROM files WHERE status=? AND size IS NOT NULL AND size <= ?", (TOO_LARGE, max_bytes))]

    def save_file(self, file_id: str, page_id: str, block_id: str | None, prop: str | None, name: str,
                  kind: str | None, size: int | None, status: str, error: str | None,
                  sections: list[tuple[str | None, str]] | None, run: int) -> None:
        """sections: (구간 표시 이름, 텍스트) 목록. 텍스트는 정규화된 형태로 받아 그대로 저장한다(extract.py). PDF 는 표시 이름이 None."""
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("DELETE FROM chunks WHERE file_id=?", (file_id,))
            self.db.execute(
                """INSERT OR REPLACE INTO files(file_id,page_id,block_id,property,name,kind,size,page_count,
                   status,error,indexed_at,seen_run) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (file_id, page_id, block_id, prop, name, kind, size, len(sections) if sections else None,
                 status, error, now_iso(), run),
            )
            # begin_file 이 이미 연결을 기록했다. 직접 호출(테스트 등)에 대비해 없으면 만든다.
            self.db.execute(
                """INSERT INTO file_refs(file_id,page_id,block_id,property,excluded,seen_run) VALUES (?,?,?,?,?,?)
                   ON CONFLICT(file_id,page_id) DO UPDATE SET block_id=excluded.block_id,
                     property=excluded.property, seen_run=excluded.seen_run""",
                (file_id, page_id, block_id, prop, int(status == EXCLUDED), run),
            )
            self._choose_representative(file_id, page_id)
            for i, (label, text) in enumerate(sections or [], start=1):
                c = compact(text)
                if c:
                    self.db.execute("INSERT INTO chunks(file_id,page_no,label,text,compact) VALUES (?,?,?,?,?)",
                                    (file_id, i, label, text, c))

    def _delete_file_rows(self, file_id: str) -> bool:
        """파일 행·구간·연결을 지운다. 파일 행이 있었으면 True."""
        self.db.execute("DELETE FROM chunks WHERE file_id=?", (file_id,))
        self.db.execute("DELETE FROM file_refs WHERE file_id=?", (file_id,))
        return self.db.execute("DELETE FROM files WHERE file_id=?", (file_id,)).rowcount > 0

    def prune(self, run: int) -> tuple[int, int]:
        """이번 전체 색인에서 보지 못한 연결·페이지를 지우고, 연결이 남지 않은 파일을 삭제한다."""
        removed = 0
        for fid, pid in self.db.execute("SELECT file_id, page_id FROM file_refs WHERE seen_run IS NOT ?",
                                        (run,)).fetchall():
            removed += self._unlink(fid, pid)
        # 연결이 없는 파일(이전 버전 코드가 기록한 행 등)은 파일 자체를 이번 실행에서 보지 못했을 때만 지운다.
        for (fid,) in self.db.execute(
                "SELECT file_id FROM files f WHERE seen_run IS NOT ? AND NOT EXISTS "
                "(SELECT 1 FROM file_refs r WHERE r.file_id=f.file_id)", (run,)).fetchall():
            with self.db:
                self.db.execute("BEGIN")
                self._delete_file_rows(fid)
            removed += 1
        # 파일 행이 없는 연결: 추출 도중 중단된 실행이 남긴 것
        self.db.execute("DELETE FROM file_refs WHERE file_id NOT IN (SELECT file_id FROM files)")
        n = self.db.execute("DELETE FROM pages WHERE seen_run IS NOT ?", (run,)).rowcount
        return removed, n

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
        groups = [g for g in (term_forms(t) for t in dict.fromkeys(query.split())) if g]
        groups = list({tuple(g): g for g in groups}.values())
        if not groups:
            return []
        terms = [t for g in groups for t in g]  # 발췌문 강조용
        # 형태 중 하나라도 3글자 미만이면 trigram 으로 찾지 못하므로 그 단어는 LIKE 로 비교한다.
        long_groups = [g for g in groups if min(map(len, g)) >= 3]
        short_groups = [g for g in groups if min(map(len, g)) < 3]
        short_terms = [t for g in short_groups for t in g]
        where, params = [], []
        for g in short_groups:
            where.append("(" + " OR ".join("c.compact LIKE ? ESCAPE '\\'" for _ in g) + ")")
            for t in g:
                esc = t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                params.append(f"%{esc}%")
        sql = (
            "SELECT c.file_id, c.page_no, c.label, c.text, c.compact, f.name, f.kind, f.page_count, f.page_id, "
            "p.title AS ptitle, p.url AS purl, p.last_edited AS pedited "
        )
        if long_groups:
            match = " AND ".join("(" + " OR ".join('"' + t.replace('"', '""') + '"' for t in g) + ")"
                                 for g in long_groups)
            sql += ("FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid "
                    "JOIN files f ON f.file_id = c.file_id LEFT JOIN pages p ON p.id = f.page_id "
                    "WHERE chunks_fts MATCH ? ")
            params.insert(0, match)
            if where:
                sql += "AND " + " AND ".join(where) + " "
            sql += "ORDER BY bm25(chunks_fts) LIMIT 500"
        else:
            # 결과를 자르기 전에 검색어가 나온 횟수(같으면 최근 색인)로 정렬한다. 2글자 단어는 일치하는 구간이 많아
            # 정렬 없이 자르면 오래된 구간만 남는다.
            score = " + ".join("(length(c.compact) - length(replace(c.compact, ?, ''))) / length(?)"
                               for _ in short_terms)
            for t in short_terms:
                params += [t, t]
            sql += ("FROM chunks c JOIN files f ON f.file_id = c.file_id LEFT JOIN pages p ON p.id = f.page_id "
                    "WHERE " + " AND ".join(where) + f" ORDER BY {score} DESC, c.id DESC LIMIT ?")
            params.append(limit)
        rows = self.db.execute(sql, params).fetchall()
        hits = []
        for r in rows[:limit]:
            hits.append(Hit(
                file_id=r["file_id"], file_name=r["name"] or "", kind=r["kind"] or "pdf",
                section=r["page_no"], section_label=section_label(r["page_no"], r["label"]),
                section_count=r["page_count"] or 0, snippet=make_snippet(r["text"], terms),
                notion_page_title=r["ptitle"] or "", notion_url=r["purl"] or "",
                notion_path=self.path_of(r["page_id"]), page_last_edited=r["pedited"] or "",
            ))
        return hits

    def read(self, file_id: str, first: int, last: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT page_no, label, text FROM chunks WHERE file_id=? AND page_no BETWEEN ? AND ? ORDER BY page_no",
            (file_id, first, last),
        ).fetchall()

    def status(self) -> dict:
        q = lambda s: self.db.execute(s).fetchall()
        by_kind: dict[str, dict[str, int]] = {}
        for kind, status, n in q("SELECT kind, status, count(*) FROM files WHERE kind IS NOT NULL "
                                 "GROUP BY kind, status"):
            by_kind.setdefault(kind, {})[status] = n
        ext_counts: dict[str, int] = {}
        for (name,) in self.db.execute("SELECT name FROM files WHERE status=?", (UNSUPPORTED,)):
            base = (name or "").strip().lower()
            ext = base.rsplit(".", 1)[1] if "." in base else ""
            ext = ext or "(확장자 없음)"
            ext = ext if len(ext) <= 10 else "(기타)"
            ext_counts[ext] = ext_counts.get(ext, 0) + 1
        top_ext = dict(sorted(ext_counts.items(), key=lambda kv: -kv[1])[:10])
        problems = [dict(r) for r in self.db.execute(
            "SELECT f.file_id, f.name, f.kind, f.status, f.error, p.title AS page_title, p.url AS page_url "
            "FROM files f LEFT JOIN pages p ON p.id=f.page_id "
            "WHERE f.status NOT IN (?,?,?) "
            "ORDER BY f.indexed_at DESC LIMIT 50", (OK, EXCLUDED, UNSUPPORTED))]
        meta = {r[0]: r[1] for r in q("SELECT key, value FROM meta WHERE key != 'running'")}
        return {
            "pages_known": q("SELECT count(*) FROM pages")[0][0],
            "files": by_kind,
            "sections_indexed": q("SELECT count(*) FROM chunks")[0][0],
            "unsupported_files": sum(ext_counts.values()),
            "unsupported_top_extensions": top_ext,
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
        return _WS.sub(" ", text[: width * 2]) + ("…" if len(text) > width * 2 else "")
    a = max(0, first.start() - width)
    b = min(len(text), first.end() + width)
    s = text[a:b]
    # 겹치거나 붙어 있는 일치 구간을 합친 뒤 한 번에 표시한다(본문의 * 는 그대로 둔다).
    spans = sorted((m.start(), m.end()) for p in pats for m in p.finditer(s) if m.end() > m.start())
    merged: list[list[int]] = []
    for st, en in spans:
        if merged and st <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], en)
        else:
            merged.append([st, en])
    for st, en in reversed(merged):
        s = s[:st] + "**" + s[st:en] + "**" + s[en:]
    s = _WS.sub(" ", s)  # Office 텍스트의 줄바꿈·탭은 발췌문에서 한 줄로 표시한다
    return ("…" if a > 0 else "") + s + ("…" if b < len(text) else "")
