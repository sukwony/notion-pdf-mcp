"""Notion 크롤링과 색인.

동작 순서:
1. search API 로 페이지 목록을 최근 수정 순으로 받는다. 증분 색인은 기준 시각보다 오래된 페이지가 나오면 멈춘다.
2. 마지막 스캔 이후 수정된 페이지(또는 이전 크롤러 버전으로 스캔한 페이지)만 블록 트리를 끝까지 읽어 첨부 파일을 찾는다
   (하위 페이지·DB 는 search 결과로 따로 처리). 데이터베이스 행의 파일 속성은 search 결과에 포함된 properties 에서 찾는다.
3. 처음 보는 색인 대상 파일만 텍스트를 추출한다. PDF 는 전체를 내려받고, Office 파일은 Range 요청으로 텍스트 XML 만 받는다.
   색인 대상이 아닌 첨부 파일은 내려받지 않고 기록만 한다(docs/adr/0002).
   파일 id 는 S3 경로의 UUID 라서 같은 파일을 다시 받지 않는다.
4. 전체 색인이 오류 없이 끝났을 때만, 이번에 보지 못한 페이지·파일을 삭제한다.
"""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Callable, Iterator
from typing import IO
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlparse

import httpx

from .config import Settings, data_dir, normalize_id
from .extract import InvalidFile, TooLarge, extract_pages, has_text_layer, kind_of
from .notion import Notion, NotionError
from .office import extract_office
from .office import has_text as office_has_text
from .remote import RangeFile
from .store import Store, now_iso

log = logging.getLogger("notion_pdf_mcp")

WATERMARK_MARGIN = timedelta(hours=1)
# 첨부 파일을 찾는 방식이 바뀌면 올린다. 저장된 버전이 낮은 페이지는 수정되지 않았어도 다시 스캔하고,
# 이 버전으로 전체 색인을 마칠 때까지는 증분 대신 전체 색인을 실행한다.
# 1: 모든 첨부 파일 기록, Office 파일 색인
SCAN_VERSION = 1
# 이 상태의 파일은 다시 처리하지 않는다(unsupported 는 형식이 색인 대상이 되면 다시 처리).
ERROR_RETRY_HOURS = 12  # 일시적 오류(error) 파일을 다시 시도하는 최소 간격
DONE_STATUSES = ("ok", "no_text", "too_large", "invalid", "unsupported")


@dataclass
class FileRef:
    file_id: str
    name: str
    url: str
    page_id: str
    kind: str | None = None  # 색인 대상 형식, 대상이 아니면 None
    block_id: str | None = None
    prop: str | None = None


@dataclass
class RunStats:
    mode: str = ""
    pages_listed: int = 0
    pages_scanned: int = 0
    files_seen: int = 0
    files_indexed: int = 0
    file_errors: int = 0
    removed_files: int = 0
    removed_pages: int = 0
    api_calls: int = 0
    seconds: float = 0.0
    errors: list[str] = field(default_factory=list)


class AlreadyRunning(RuntimeError):
    pass


def _parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def page_title(page: dict) -> str:
    for prop in page.get("properties", {}).values():
        if prop.get("type") == "title":
            return "".join(t.get("plain_text", "") for t in prop.get("title", []))
    return ""


def parent_of(obj: dict) -> tuple[str, str | None]:
    p = obj.get("parent") or {}
    t = p.get("type", "workspace")
    if t == "data_source_id":
        # 경로 표시에는 데이터베이스 단위가 충분하다.
        return "database_id", p.get("database_id")
    if t in ("page_id", "block_id", "database_id"):
        return t, p.get(t)
    return "workspace", None


def file_id_from_url(url: str) -> str | None:
    """Notion 업로드 파일 URL(.../{space}/{file_uuid}/{name}?...)에서 파일 UUID 를 뽑는다."""
    parts = [x for x in urlparse(url).path.split("/") if x]
    if len(parts) >= 3:
        try:
            return normalize_id(parts[-2])
        except ValueError:
            return None
    return None


def name_from_url(url: str) -> str:
    return unquote(urlparse(url).path.rsplit("/", 1)[-1])


def attachment_in_block(b: dict, page_id: str) -> FileRef | None:
    """파일·PDF 블록의 첨부 파일. 형식과 관계없이 돌려준다(외부 링크는 제외)."""
    t = b.get("type")
    if t not in ("file", "pdf"):
        return None
    body = b.get(t) or {}
    if body.get("type") != "file":  # external 링크·업로드 진행 중 파일은 제외
        return None
    url = (body.get("file") or {}).get("url", "")
    name = body.get("name") or name_from_url(url)
    fid = file_id_from_url(url)
    if not fid:
        return None
    kind = "pdf" if t == "pdf" else kind_of(name_from_url(url), name)
    return FileRef(fid, name, url, page_id, kind=kind, block_id=b["id"])


def attachments_in_properties(page: dict) -> list[FileRef]:
    """"파일과 미디어" 속성의 첨부 파일. 표시 이름은 바꿀 수 있으므로 형식은 URL 의 파일 이름을 우선한다."""
    out = []
    for pname, prop in (page.get("properties") or {}).items():
        if prop.get("type") != "files":
            continue
        for f in prop.get("files", []):
            if f.get("type") != "file":
                continue
            url = f["file"].get("url", "")
            name = f.get("name") or name_from_url(url)
            fid = file_id_from_url(url)
            if fid:
                out.append(FileRef(fid, name, url, page["id"], kind=kind_of(name_from_url(url), name), prop=pname))
    return out


class Indexer:
    def __init__(self, notion: Notion, store: Store, settings: Settings,
                 http: httpx.Client | None = None, progress: Callable[[str], None] | None = None):
        self.n = notion
        self.s = store
        self.cfg = settings
        self.http = http or httpx.Client(timeout=120, follow_redirects=True)
        self.progress = progress or (lambda msg: log.info(msg))

    # ---- 페이지 블록 스캔 ----
    def walk_blocks(self, block_id: str, page_id: str, failed: list[str] | None = None) -> Iterator[FileRef]:
        """블록 트리의 첨부 파일. failed 를 넘기면 하위 블록 하나를 읽지 못해도(400·403·404 등) 나머지를 계속 읽고
        읽지 못한 블록을 failed 에 기록한다. 맨 위(페이지) 블록을 읽지 못하면 그대로 오류를 낸다."""
        for b in self.n.block_children(block_id):
            ref = attachment_in_block(b, page_id)
            if ref:
                yield ref
            if b.get("has_children") and b.get("type") not in ("child_page", "child_database"):
                if failed is None:
                    yield from self.walk_blocks(b["id"], page_id)
                    continue
                try:
                    yield from self.walk_blocks(b["id"], page_id, failed)
                except NotionError as e:
                    # 인증 오류, 재시도를 다 쓴 429·5xx 는 다른 페이지에도 해당하므로 그대로 낸다.
                    if e.status == 401 or e.status == 429 or e.status >= 500:
                        raise
                    failed.append(f"block {b['id']}: {e}")

    # ---- 상위 경로(제외 목록·경로 표시) ----
    def resolve_ancestors(self, page_id: str, limit: int = 30) -> list[str]:
        """페이지의 상위 id 목록. 모르는 블록·데이터베이스 부모는 API 로 한 번 조회해 저장한다."""
        chain = [page_id]
        row = self.s.page(page_id)
        cur_type, cur = (row["parent_type"], row["parent_id"]) if row else ("workspace", None)
        for _ in range(limit):
            if cur is None or cur_type == "workspace":
                break
            chain.append(cur)
            if cur_type == "page_id":
                r = self.s.page(cur)
                if r is None:
                    try:
                        pg = self.n.page(cur)
                    except NotionError:
                        break
                    pt, pid = parent_of(pg)
                    self.s.upsert_page(cur, page_title(pg), pg.get("url", ""), pt, pid,
                                       pg.get("last_edited_time", ""), -1)
                    r = self.s.page(cur)
            else:
                r = self.s.container(cur)
                if r is None:
                    try:
                        if cur_type == "database_id":
                            obj = self.n.request("GET", f"/databases/{cur}")
                            title = "".join(t.get("plain_text", "") for t in obj.get("title", []))
                        else:
                            obj = self.n.block(cur)
                            title = ""
                    except NotionError:
                        break
                    pt, pid = parent_of(obj)
                    self.s.upsert_container(cur, cur_type, title, pt, pid)
                    r = self.s.container(cur)
            cur_type, cur = r["parent_type"], r["parent_id"]
        return chain

    def excluded(self, page_id: str) -> bool:
        if not self.cfg.exclude_page_ids:
            return False
        return any(x in self.cfg.exclude_page_ids for x in self.resolve_ancestors(page_id))

    # ---- 파일 처리 ----
    def _download(self, ref: FileRef) -> tuple[bytes | None, int | None, str | None]:
        limit = self.cfg.max_pdf_mb * 1024 * 1024
        url = ref.url
        for attempt in range(2):
            with self.http.stream("GET", url) as r:
                if r.status_code in (400, 403) and attempt == 0:
                    url = self._refresh_url(ref)
                    if url:
                        continue
                r.raise_for_status()
                size = int(r.headers.get("content-length") or 0) or None
                if size and size > limit:
                    return None, size, "too_large"
                buf = bytearray()
                for chunk in r.iter_bytes():
                    buf += chunk
                    if len(buf) > limit:
                        return None, len(buf), "too_large"
                return bytes(buf), len(buf), None
        raise RuntimeError("다운로드 URL 을 갱신하지 못했습니다.")

    def _refresh_url(self, ref: FileRef) -> str | None:
        """서명 URL 이 만료되면 블록·페이지를 다시 조회해 새 URL 을 받는다."""
        if ref.block_id:
            new = attachment_in_block(self.n.block(ref.block_id), ref.page_id)
            return new.url if new else None
        for f in attachments_in_properties(self.n.page(ref.page_id)):
            if f.file_id == ref.file_id:
                return f.url
        return None

    def _extract(self, ref: FileRef) -> tuple[list[tuple[str | None, str]], int | None, str, str | None]:
        """(구간 목록, 크기, 상태, 오류 설명). 크기 초과는 TooLarge, 형식 불일치는 InvalidFile 을 낸다."""
        if ref.kind == "pdf":
            data, size, skip = self._download(ref)
            if skip:
                raise TooLarge(f"{self.cfg.max_pdf_mb}MB 초과", size)
            pages = extract_pages(data)
            ok = has_text_layer(pages)
            return [(None, p) for p in pages], size, ("ok" if ok else "no_text"), \
                (None if ok else "텍스트 레이어 없음(스캔본 추정)")
        f = RangeFile(self.http, ref.url, lambda: self._refresh_url(ref), self.cfg.max_pdf_mb * 1024 * 1024)
        try:
            sections = extract_office(f, ref.kind)
        finally:
            f.close()
        ok = office_has_text(sections)
        return [(s.label, s.text) for s in sections], f.size, ("ok" if ok else "no_text"), \
            (None if ok else "추출한 텍스트가 거의 없음")

    def process_file(self, ref: FileRef, run: int, st: RunStats) -> bool:
        """파일 하나를 처리한다. 일시적 오류(error)로 끝나면 False."""
        st.files_seen += 1
        old = self.s.file(ref.file_id)
        excluded = self.excluded(ref.page_id)
        save = lambda *a: self.s.save_file(ref.file_id, ref.page_id, ref.block_id, ref.prop, ref.name,  # noqa: E731
                                           ref.kind, *a, run)
        if old is not None and not excluded and old["status"] in DONE_STATUSES \
                and not (old["status"] == "unsupported" and ref.kind):
            self.s.touch_file(ref.file_id, ref.page_id, ref.block_id, ref.prop, ref.name, run)
            return True
        if excluded:
            save(None, "excluded", None, None)
            return True
        if ref.kind is None:
            save(None, "unsupported", None, None)
            return True
        try:
            sections, size, status, error = self._extract(ref)
            save(size, status, error, sections)
            st.files_indexed += 1
            self.progress(f"색인: {ref.name} ({len(sections)}개 구간, {status})")
        except TooLarge as e:
            size = e.args[1] if len(e.args) > 1 else None
            save(size, "too_large", str(e.args[0]), None)
        except InvalidFile as e:
            save(None, "invalid", str(e), None)
        except NotionError:
            raise
        except Exception as e:  # noqa: BLE001 - 파일 하나의 실패로 전체 색인을 멈추지 않는다
            st.file_errors += 1
            save(None, "error", f"{type(e).__name__}: {e}"[:500], None)
            log.warning("파일 처리 실패 %s: %s", ref.name, e)
            return False
        return True

    def scan_page(self, page: dict, run: int, st: RunStats) -> None:
        pid = page["id"]
        t0, c0 = time.time(), self.n.calls
        refs = attachments_in_properties(page)
        failed: list[str] = []
        refs += list(self.walk_blocks(pid, pid, failed))
        st.pages_scanned += 1
        if failed:
            st.errors.extend(f"page {pid}: {f}" for f in failed)
            log.warning("페이지 %s 에서 읽지 못한 블록 %d개: %s", pid, len(failed), failed[0])
        current = set()
        all_ok = True
        for ref in refs:
            if ref.file_id in current:
                continue
            current.add(ref.file_id)
            all_ok &= self.process_file(ref, run, st)
        # 페이지에서 빠진 첨부 파일은 바로 삭제한다. 읽지 못한 블록이 있으면 그 안의 파일일 수 있으므로
        # 삭제하지 않고 이번 실행에서 본 것으로 기록한다(전체 색인의 prune 에서 지우지 않도록).
        for fid in self.s.files_of_page(pid):
            if fid in current:
                continue
            if failed:
                self.s.db.execute("UPDATE files SET seen_run=? WHERE file_id=?", (run, fid))
            else:
                self.s.delete_file(fid)
        # 일시적 오류로 끝난 파일이 있거나 읽지 못한 블록이 있으면 스캔 완료로 기록하지 않는다.
        # 전체 색인은 이 페이지를 다시 스캔한다. 증분 색인은 오류 파일이 있는 페이지만 _retry_error_pages 에서
        # 다시 시도하므로, 읽지 못한 블록만 있는 페이지는 페이지가 수정되거나 다음 전체 색인 때 다시 본다.
        if all_ok and not failed:
            self.s.mark_scanned(pid, page.get("last_edited_time", ""), SCAN_VERSION)
        took = time.time() - t0
        if took > 30:
            log.info("오래 걸린 페이지 %s: %.0f초, API 호출 %d회", pid, took, self.n.calls - c0)

    def _scan_keeping_files_on_error(self, page: dict, run: int, st: RunStats) -> None:
        pid = page["id"]
        try:
            self.scan_page(page, run, st)
        except NotionError as e:
            if e.status in (401,):
                raise
            # 404 등: 스캔 도중 권한·삭제가 바뀐 페이지. 기존 파일을 유지하고 다음 실행에 다시 본다.
            self.s.db.execute("UPDATE files SET seen_run=? WHERE page_id=?", (run, pid))
            st.errors.append(f"page {pid}: {e}")

    def _retry_error_pages(self, run: int, st: RunStats) -> None:
        """일시적 오류(error)로 끝난 파일이 있는 페이지를 다시 스캔한다.

        증분 색인은 최근 수정된 페이지까지만 보므로, 바뀌지 않은 페이지의 오류 파일은 여기서 다시 시도한다.
        같은 오류가 반복되는 파일을 매번 내려받지 않도록 마지막 시도 후 ERROR_RETRY_HOURS 가 지난 것만 본다.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=ERROR_RETRY_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        pids = [r[0] for r in self.s.db.execute(
            "SELECT DISTINCT page_id FROM files WHERE status='error' AND indexed_at < ?", (cutoff,))]
        for pid in pids:
            # 시도 시각을 먼저 기록한다. 페이지가 삭제됐거나(404) 휴지통에 있어도 ERROR_RETRY_HOURS 뒤에만 다시 본다
            # (그런 페이지의 파일은 다음 전체 색인에서 정리된다).
            self.s.db.execute("UPDATE files SET indexed_at=? WHERE page_id=? AND status='error'", (now_iso(), pid))
            try:
                page = self.n.page(pid)
            except NotionError as e:
                if e.status in (401,):
                    raise
                st.errors.append(f"page {pid}: {e}")
                continue
            if not (page.get("in_trash") or page.get("archived")):
                self._scan_keeping_files_on_error(page, run, st)

    def _save_progress(self, st: RunStats, started: float, position: str | None, done: bool = False) -> None:
        import json

        mins = max((time.time() - started) / 60, 1e-6)
        total = self.s.get_meta("pages_total_last_full")
        prog = {
            "mode": st.mode, "done": done,
            "elapsed_min": round(mins, 1),
            "pages_listed": st.pages_listed, "pages_scanned": st.pages_scanned,
            "files_found": st.files_seen, "files_newly_indexed": st.files_indexed,
            "pages_per_min": round(st.pages_listed / mins, 1),
            # 최근 수정 순으로 진행하므로, 이 시각보다 최근에 수정된 페이지는 이미 처리되었다.
            "processed_back_to": position,
            "pages_total_estimate": int(total) if total else None,
        }
        self.s.set_meta("progress", json.dumps(prog, ensure_ascii=False))

    # ---- 실행 ----
    def run(self, full: bool | None = None, rescan: bool = False) -> RunStats:
        started = time.time()
        start_iso = now_iso()
        run = int(self.s.get_meta("run_seq") or 0) + 1
        self.s.set_meta("run_seq", str(run))
        st = RunStats()
        if full is None:
            last_full = self.s.get_meta("last_full_ok")
            full = last_full is None or (
                datetime.now(timezone.utc) - _parse_ts(last_full) > timedelta(days=self.cfg.full_days)) or (
                self.s.get_meta("full_scan_version") != str(SCAN_VERSION))
        st.mode = "full" if full else "incremental"
        watermark = None
        if not full:
            last_ok = self.s.get_meta("last_ok_start")
            if last_ok:
                watermark = _parse_ts(last_ok) - WATERMARK_MARGIN
        self.s.set_meta("last_run_start", start_iso)
        self.s.set_meta("last_run_mode", st.mode)
        self.progress(f"{st.mode} 색인 시작")
        completed = False
        try:
            for page in self.n.search_pages(newest_first=True):
                edited = page.get("last_edited_time", "")
                if watermark and edited and _parse_ts(edited) < watermark:
                    break
                if page.get("in_trash") or page.get("archived"):
                    continue
                st.pages_listed += 1
                pid = page["id"]
                prev = self.s.page(pid)
                pt, parent = parent_of(page)
                self.s.upsert_page(pid, page_title(page), page.get("url", ""), pt, parent, edited, run)
                if (not rescan and prev is not None and prev["scanned_edited"] == edited
                        and prev["scan_version"] >= SCAN_VERSION):
                    # 바뀌지 않은 페이지: 파일만 "보았음"으로 표시한다.
                    self.s.db.execute("UPDATE files SET seen_run=? WHERE page_id=?", (run, pid))
                else:
                    self._scan_keeping_files_on_error(page, run, st)
                # 건너뛴 페이지도 진행 상황에 포함한다(재개한 실행이 오래 건너뛰는 동안 index_status 가 멈춰 보이지 않도록).
                if st.pages_listed % 25 == 0:
                    self._save_progress(st, started, edited)
                if st.pages_listed % 200 == 0:
                    self.progress(f"페이지 {st.pages_listed}개 확인, 첨부 파일 {st.files_seen}개 발견")
            if not full:
                self._retry_error_pages(run, st)
            # 페이지 단위 오류(404 등)는 해당 파일을 유지한 채 진행했으므로 정리해도 안전하다.
            if full:
                self.s.set_meta("pages_total_last_full", str(st.pages_listed))
                st.removed_files, st.removed_pages = self.s.prune(run)
                self.s.set_meta("last_full_ok", start_iso)
                self.s.set_meta("full_scan_version", str(SCAN_VERSION))
            self.s.set_meta("last_ok_start", start_iso)
            self.s.set_meta("last_error", None if not st.errors else "; ".join(st.errors[:5]))
            completed = True
        except Exception as e:
            self.s.set_meta("last_error", f"{now_iso()} {type(e).__name__}: {e}"[:1000])
            raise
        finally:
            st.api_calls = self.n.calls
            st.seconds = round(time.time() - started, 1)
            self.s.set_meta("last_run_end", now_iso())
            self._save_progress(st, started, None, done=completed)
            self.s.set_meta("last_run_stats", str({k: v for k, v in st.__dict__.items() if k != "errors"}))
        self.progress(f"{st.mode} 색인 완료: {st.__dict__}")
        return st


def _try_lock(fh: IO[str]) -> bool:
    """비차단 배타 잠금. 다른 프로세스가 쥐고 있으면 False. 프로세스가 끝나면 OS 가 잠금을 풀어 준다."""
    if sys.platform == "win32":
        import msvcrt

        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(fh: IO[str]) -> None:
    if sys.platform == "win32":
        import msvcrt

        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(fh, fcntl.LOCK_UN)


def _try_lock_retry(fh: IO[str], tries: int, wait: float) -> bool:
    """잠금을 몇 번 다시 시도한다. is_running() 이 상태 확인을 위해 잠금을 잠깐 잡는 동안
    색인이 시작되거나 다른 확인과 겹쳐도 실행 중으로 잘못 판단하지 않도록 한다."""
    for i in range(tries):
        if _try_lock(fh):
            return True
        if i < tries - 1:
            time.sleep(wait)
    return False


def is_running() -> bool:
    """색인 프로세스가 잠금을 쥐고 있는지 확인한다(프로세스가 강제 종료되어도 정확하다)."""
    with open(data_dir() / "index.lock", "a") as fh:
        if not _try_lock_retry(fh, 3, 0.05):
            return True
        _unlock(fh)
        return False


class RunLock:
    def __init__(self) -> None:
        self.path = data_dir() / "index.lock"
        self.fh = None

    def __enter__(self) -> "RunLock":
        # "w" 로 열면 Windows 에서 다른 프로세스가 잠근 파일을 자르려다 실패하므로 "a" 로 연다.
        self.fh = open(self.path, "a")
        if not _try_lock_retry(self.fh, 10, 0.1):
            self.fh.close()
            raise AlreadyRunning("다른 색인 작업이 실행 중입니다.")
        return self

    def __exit__(self, *exc: object) -> None:
        if self.fh:
            _unlock(self.fh)
            self.fh.close()
