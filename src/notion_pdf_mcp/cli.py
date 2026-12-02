"""notion-pdf CLI: auth / index / search / read / status / schedule."""

from __future__ import annotations

import argparse
import json
import logging
import os
import plistlib
import subprocess
import sys
from pathlib import Path

from .config import db_path, load_settings, log_path

LABEL = "local.notion-pdf-mcp.index"


def _setup_logging(verbose: bool) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    handlers.append(logging.FileHandler(log_path(), encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def cmd_auth(args: argparse.Namespace) -> int:
    from .notion import Notion
    from .secrets import store_token

    if sys.stdin.isatty():
        import getpass

        token = getpass.getpass("Notion PAT: ")
    else:
        token = sys.stdin.read()
    token = token.strip()
    me = Notion(token).me()  # 저장 전에 토큰이 유효한지 확인
    store_token(token)
    print(f"토큰을 키체인에 저장했습니다. (이름: {me.get('name')}, 유형: {me.get('type')})")
    return 0


def cmd_index(args: argparse.Namespace) -> int:
    from .crawler import AlreadyRunning, Indexer, RunLock
    from .notion import Notion
    from .secrets import load_token
    from .store import Store

    _setup_logging(args.verbose)
    log = logging.getLogger("notion_pdf_mcp")
    try:
        with RunLock():
            token = load_token()
            log.info("키체인에서 토큰을 읽었습니다.")
            idx = Indexer(Notion(token), Store(db_path()), load_settings())
            full = True if args.full else (False if args.incremental else None)
            st = idx.run(full=full, rescan=args.rescan)
    except AlreadyRunning as e:
        log.info(str(e))
        return 0
    print(json.dumps({k: v for k, v in st.__dict__.items()}, ensure_ascii=False, indent=2))
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    from dataclasses import asdict

    from .store import Store

    hits = Store(db_path()).search(" ".join(args.query), limit=args.limit)
    print(json.dumps([asdict(h) for h in hits], ensure_ascii=False, indent=2))
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    from .service import read_pdf

    print(read_pdf(args.file_id, args.pages))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from .service import index_status

    print(json.dumps(index_status(), ensure_ascii=False, indent=2))
    return 0


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _bootout(uid: int) -> None:
    """기존 작업을 내리고 실제로 사라질 때까지 기다린다(bootout 은 비동기라 바로 bootstrap 하면 실패한다)."""
    import time

    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True)
    for _ in range(30):
        if subprocess.run(["launchctl", "print", f"gui/{uid}/{LABEL}"], capture_output=True).returncode != 0:
            return
        time.sleep(0.5)


def cmd_schedule(args: argparse.Namespace) -> int:
    settings = load_settings()
    p = plist_path()
    uid = os.getuid()
    if args.action == "install":
        # launchd 는 PATH 가 최소한이므로 가상환경의 파이썬을 절대 경로로 지정한다.
        plist = {
            "Label": LABEL,
            "ProgramArguments": [sys.executable, "-m", "notion_pdf_mcp.cli", "index"],
            "StartInterval": settings.incremental_hours * 3600,
            "RunAtLoad": True,
            # 실패(네트워크 끊김 등)로 끝나면 10분 뒤 다시 실행한다. 정상 종료면 다음 주기를 기다린다.
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 600,
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "StandardOutPath": str(log_path().with_name("launchd.out.log")),
            "StandardErrorPath": str(log_path().with_name("launchd.err.log")),
        }
        p.parent.mkdir(parents=True, exist_ok=True)
        _bootout(uid)
        p.write_bytes(plistlib.dumps(plist))
        subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(p)], check=True)
        print(f"등록했습니다: {p} ({settings.incremental_hours}시간마다, 전체 색인은 {settings.full_days}일마다 자동)")
    elif args.action == "uninstall":
        _bootout(uid)
        p.unlink(missing_ok=True)
        print("해제했습니다.")
    elif args.action == "run":
        subprocess.run(["launchctl", "kickstart", f"gui/{uid}/{LABEL}"], check=True)
        print("실행을 요청했습니다. 진행 상황은 index.log 를 확인하세요.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="notion-pdf", description="Notion PDF 본문 색인·검색")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("auth", help="Notion PAT 를 키체인에 저장 (stdin 또는 프롬프트로 입력)")
    a.set_defaults(func=cmd_auth)

    i = sub.add_parser("index", help="색인 실행 (기본: 마지막 전체 색인 후 일정 기간이 지났으면 전체, 아니면 증분)")
    g = i.add_mutually_exclusive_group()
    g.add_argument("--full", action="store_true", help="전체 색인(삭제·권한 변화 정리 포함)")
    g.add_argument("--incremental", action="store_true", help="증분 색인")
    i.add_argument("--rescan", action="store_true", help="수정되지 않은 페이지도 다시 스캔(제외 목록 변경 후 사용)")
    i.add_argument("-v", "--verbose", action="store_true")
    i.set_defaults(func=cmd_index)

    s = sub.add_parser("search", help="색인 검색")
    s.add_argument("query", nargs="+")
    s.add_argument("-n", "--limit", type=int, default=10)
    s.set_defaults(func=cmd_search)

    r = sub.add_parser("read", help="PDF 특정 쪽 텍스트 출력")
    r.add_argument("file_id")
    r.add_argument("pages", nargs="?", default="1-3")
    r.set_defaults(func=cmd_read)

    st = sub.add_parser("status", help="색인 상태")
    st.set_defaults(func=cmd_status)

    sc = sub.add_parser("schedule", help="launchd 주기 실행 관리")
    sc.add_argument("action", choices=["install", "uninstall", "run"])
    sc.set_defaults(func=cmd_schedule)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
