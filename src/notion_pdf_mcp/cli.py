"""notion-pdf CLI: auth / index / search / read / status / schedule."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time

from .config import RETRY_MINUTES, db_path, load_settings, log_path


def _setup_logging(verbose: bool) -> None:
    handlers: list[logging.Handler] = [logging.FileHandler(log_path(), encoding="utf-8")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def cmd_auth(args: argparse.Namespace) -> int:
    from .notion import Notion
    from .secrets import STORE_NAME, store_token

    if sys.stdin.isatty():
        import getpass

        token = getpass.getpass("Notion PAT: ")
    else:
        token = sys.stdin.read()
    token = token.strip()
    me = Notion(token).me()  # 저장 전에 토큰이 유효한지 확인
    store_token(token)
    print(f"토큰을 {STORE_NAME}에 저장했습니다. (이름: {me.get('name')}, 유형: {me.get('type')})")
    return 0


def cmd_index(args: argparse.Namespace) -> int:
    _setup_logging(args.verbose)
    log = logging.getLogger("notion_pdf_mcp")
    while True:
        try:
            return _index_once(args, log)
        except Exception:
            if not args.retry:
                raise
            log.exception("색인이 실패했습니다. %d분 뒤 다시 실행합니다.", RETRY_MINUTES)
            time.sleep(RETRY_MINUTES * 60)


def _index_once(args: argparse.Namespace, log: logging.Logger) -> int:
    from .crawler import AlreadyRunning, Indexer, RunLock
    from .notion import Notion
    from .secrets import load_token
    from .store import Store

    try:
        with RunLock():
            token = load_token()
            log.info("저장된 토큰을 읽었습니다.")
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
    from .service import read_file

    try:
        print(read_file(args.file_id, args.sections))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from .service import index_status

    print(json.dumps(index_status(), ensure_ascii=False, indent=2))
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    from . import schedule

    settings = load_settings()
    if args.action == "install":
        where = schedule.install(settings)
        print(f"등록했습니다: {where} ({settings.incremental_hours}시간마다, 전체 색인은 {settings.full_days}일마다 자동)")
    elif args.action == "uninstall":
        schedule.uninstall()
        print("해제했습니다.")
    elif args.action == "run":
        schedule.run_now()
        print("실행을 요청했습니다. 진행 상황은 index.log 를 확인하세요.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="notion-pdf", description="Notion 첨부 파일(PDF·docx·pptx·xlsx) 본문 색인·검색")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("auth", help="Notion PAT 를 키체인(Windows: 자격 증명 관리자)에 저장 (stdin 또는 프롬프트로 입력)")
    a.set_defaults(func=cmd_auth)

    i = sub.add_parser("index", help="색인 실행 (기본: 마지막 전체 색인 후 일정 기간이 지났으면 전체, 아니면 증분)")
    g = i.add_mutually_exclusive_group()
    g.add_argument("--full", action="store_true", help="전체 색인(삭제·권한 변화 정리 포함)")
    g.add_argument("--incremental", action="store_true", help="증분 색인")
    i.add_argument("--rescan", action="store_true", help="수정되지 않은 페이지도 다시 스캔(제외 목록 변경 후 사용)")
    i.add_argument("-v", "--verbose", action="store_true")
    # Windows 작업 스케줄러 전용: 실패하면 RETRY_MINUTES 뒤 다시 실행한다(launchd KeepAlive 와 같은 동작).
    i.add_argument("--retry", action="store_true", help=argparse.SUPPRESS)
    i.set_defaults(func=cmd_index)

    s = sub.add_parser("search", help="색인 검색")
    s.add_argument("query", nargs="+")
    s.add_argument("-n", "--limit", type=int, default=10)
    s.set_defaults(func=cmd_search)

    r = sub.add_parser("read", help="파일의 특정 구간 텍스트 출력")
    r.add_argument("file_id")
    r.add_argument("sections", nargs="?", default="1-3")
    r.set_defaults(func=cmd_read)

    st = sub.add_parser("status", help="색인 상태")
    st.set_defaults(func=cmd_status)

    sc = sub.add_parser("schedule", help="주기 실행 관리 (macOS: launchd, Windows: 작업 스케줄러)")
    sc.add_argument("action", choices=["install", "uninstall", "run"])
    sc.set_defaults(func=cmd_schedule)
    return p


def _ensure_streams() -> None:
    """pythonw.exe(작업 스케줄러)로 실행하면 stdout/stderr 가 None 이므로 파일로 보낸다."""
    if sys.stdout is None or sys.stderr is None:
        f = open(log_path().with_name("task.out.log"), "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or f
        sys.stderr = sys.stderr or f
    if sys.platform == "win32":
        # 출력을 파이프·파일로 보내면 로캘 코드 페이지(cp949 등)를 쓰므로 표현할 수 없는 PDF 문자에서 실패하지 않게 한다.
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(errors="replace")


def main(argv: list[str] | None = None) -> int:
    _ensure_streams()
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
