"""MCP 서버와 CLI 가 함께 쓰는 조회 기능."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import asdict

from .config import db_path, log_path
from .store import Store, section_label

MAX_READ_SECTIONS = 10


def _store() -> Store:
    return Store(db_path())


def search_files(query: str, limit: int = 10) -> dict:
    limit = max(1, min(int(limit), 50))
    s = _store()
    hits = [asdict(h) for h in s.search(query, limit=limit)]
    out: dict = {"query": query, "results": hits}
    if not hits and s.get_meta("last_ok_start") is None:
        out["note"] = "아직 색인이 한 번도 완료되지 않았습니다. index_status 로 상태를 확인하세요."
    return out


_SECTIONS_RE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+)\s*)?$")


def parse_sections(spec: str) -> tuple[int, int]:
    m = _SECTIONS_RE.match(spec or "1")
    first = int(m.group(1)) if m else 0
    last = int(m.group(2) or first) if m else 0
    if first < 1 or last < first or last > 10**9:
        raise ValueError(f"sections={spec!r}: 구간 번호(section)로 '3' 또는 '2-5' 형식이어야 합니다.")
    return first, min(last, first + MAX_READ_SECTIONS - 1)


def read_file(file_id: str, sections: str = "1-3") -> str:
    s = _store()
    f = s.file(file_id)
    if f is None:
        return f"file_id {file_id} 를 색인에서 찾지 못했습니다."
    first, last = parse_sections(sections)
    rows = s.read(file_id, first, last)
    page = s.page(f["page_id"])
    head = (f"# {f['name']} ({f['kind'] or '색인 대상 아님'}, 전체 {f['page_count'] or '?'}개 구간, 상태 {f['status']})\n"
            f"Notion 페이지: {page['title'] if page else ''} {page['url'] if page else ''}\n")
    if not rows:
        span = f"{first}" if first == last else f"{first}-{last}"
        return head + f"\n구간 {span} 에 추출된 텍스트가 없습니다."
    body = "\n\n".join(f"--- [{r['page_no']}] {section_label(r['page_no'], r['label'])} ---\n{r['text']}"
                         for r in rows)
    more = "" if last >= (f["page_count"] or 0) else f"\n\n(다음 구간: sections='{last + 1}-{last + 3}')"
    return head + "\n" + body + more


def index_status() -> dict:
    from .crawler import is_running

    st = _store().status()
    import json

    st["running"] = is_running()
    prog = st["runs"].pop("progress", None)
    if prog:
        st["progress"] = json.loads(prog)
        total = st["progress"].get("pages_total_estimate")
        rate = st["progress"].get("pages_per_min")
        # 증분 색인은 기준 시각에 도달하면 끝나므로 전체 페이지 수 기준의 예상 시간은 맞지 않는다.
        if st["running"] and st["progress"].get("mode") == "full" and total and rate:
            remain = max(total - st["progress"]["pages_listed"], 0)
            st["progress"]["eta_hours"] = round(remain / rate / 60, 1)
    return st


def start_reindex(full: bool = False) -> str:
    """색인을 백그라운드 프로세스로 시작하고 바로 반환한다(잠금으로 중복 실행 방지)."""
    cmd = [sys.executable, "-m", "notion_pdf_mcp.cli", "index"] + (["--full"] if full else ["--incremental"])
    with open(log_path().with_name("reindex.out.log"), "a", encoding="utf-8") as out:
        kw = {"stdin": subprocess.DEVNULL, "stdout": out, "stderr": out}
        if sys.platform != "win32":
            subprocess.Popen(cmd, start_new_session=True, **kw)
        else:
            # MCP 클라이언트가 종료되어도 색인이 계속되도록 창 없는 콘솔로 실행한다.
            # DETACHED_PROCESS 를 쓰면 가상환경의 python.exe(실제 파이썬을 하위 프로세스로 띄우는 런처)에
            # 콘솔이 없어 하위 프로세스가 새 콘솔 창을 띄우므로 CREATE_NO_WINDOW 를 쓴다.
            # 클라이언트가 Job Object 로 하위 프로세스를 묶으면 함께 종료되므로 Job 에서도 분리한다.
            # Job 이 분리를 허용하지 않으면 생성이 실패하므로 그때는 분리 없이 실행한다.
            # 로그 파일은 UTF-8 이므로 하위 프로세스 출력도 로캘 코드 페이지 대신 UTF-8 로 쓴다.
            kw["env"] = {**os.environ, "PYTHONUTF8": "1"}
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                subprocess.Popen(cmd, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
            except OSError:
                subprocess.Popen(cmd, creationflags=flags, **kw)
    return "색인을 백그라운드에서 시작했습니다. 진행 상황은 index_status 로 확인하세요(이미 실행 중이면 이번 요청은 무시됩니다)."
