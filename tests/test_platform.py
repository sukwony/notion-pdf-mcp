"""OS별로 분기한 부분(데이터 폴더·잠금·작업 스케줄러 XML) 테스트. macOS·Windows CI 양쪽에서 실행한다."""

import contextlib
import os
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from notion_pdf_mcp import config, secrets
from notion_pdf_mcp.config import Settings
from notion_pdf_mcp.crawler import AlreadyRunning, RunLock, is_running
from notion_pdf_mcp.notion import NotionError
from notion_pdf_mcp.schedule import task_xml

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


def test_default_data_dir_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert config._default_data_dir() == tmp_path / "notion-pdf-mcp"


def test_default_data_dir_macos(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert config._default_data_dir() == Path.home() / "Library" / "Application Support" / "notion-pdf-mcp"


def test_run_lock_blocks_second_run():
    assert not is_running()
    with RunLock():
        assert is_running()
        with pytest.raises(AlreadyRunning), RunLock():
            pass
    assert not is_running()
    with RunLock():  # 풀린 뒤에는 다시 잡을 수 있다
        pass


def test_load_settings_utf8(tmp_path):
    (tmp_path / "config.toml").write_text("# 한글 주석\nmax_pdf_mb = 50\n", encoding="utf-8")
    assert config.load_settings().max_pdf_mb == 50


def test_task_xml_settings():
    s = Settings(incremental_hours=3)
    xml = task_xml(s, r"C:\Users\홍 길동\uv\tools\notion-pdf-mcp\Scripts\pythonw.exe",
                   datetime(2026, 12, 2, 9, 0, 0))
    root = ET.fromstring(xml.split("\n", 1)[1])  # UTF-16 선언은 문자열 파싱에서 제외
    get = lambda path: root.find(path, NS).text
    assert get("t:Triggers/t:TimeTrigger/t:Repetition/t:Interval") == "PT3H"
    assert get("t:Triggers/t:TimeTrigger/t:StartBoundary") == "2026-12-02T09:00:00"
    assert get("t:Settings/t:ExecutionTimeLimit") == "PT0S"
    assert get("t:Settings/t:StartWhenAvailable") == "true"
    assert get("t:Settings/t:DisallowStartIfOnBatteries") == "false"
    assert get("t:Settings/t:StopIfGoingOnBatteries") == "false"
    assert get("t:Settings/t:MultipleInstancesPolicy") == "IgnoreNew"
    assert root.find("t:Principals/t:Principal/t:UserId", NS) is None  # 등록하는 사용자로 실행
    assert get("t:Actions/t:Exec/t:Command").endswith(r"홍 길동\uv\tools\notion-pdf-mcp\Scripts\pythonw.exe")
    assert get("t:Actions/t:Exec/t:Arguments") == "-m notion_pdf_mcp.cli index --retry"


def test_task_xml_escapes_special_chars():
    xml = task_xml(Settings(), r"C:\A&B<x>\pythonw.exe", datetime(2026, 1, 1))
    root = ET.fromstring(xml.split("\n", 1)[1])
    assert root.find("t:Actions/t:Exec/t:Command", NS).text == r"C:\A&B<x>\pythonw.exe"


def test_index_retry_after_failure(monkeypatch):
    from notion_pdf_mcp import cli

    calls, sleeps = [], []

    def once(args, log):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("네트워크 끊김")
        return 0

    monkeypatch.setattr(cli, "_index_once", once)
    monkeypatch.setattr(cli.time, "sleep", sleeps.append)
    assert cli.main(["index", "--retry"]) == 0
    assert len(calls) == 2 and sleeps == [cli.RETRY_MINUTES * 60]


def test_index_without_retry_logs_traceback(monkeypatch, caplog):
    """--retry 가 없으면 한 번만 실행하고, 예상하지 못한 오류는 traceback 과 함께 기록한다."""
    from notion_pdf_mcp import cli

    def once(args, log):
        raise RuntimeError("네트워크 끊김")

    monkeypatch.setattr(cli, "_index_once", once)
    assert cli.main(["index"]) == 1
    assert any(r.exc_info and "네트워크 끊김" in str(r.exc_info[1]) for r in caplog.records)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 작업 스케줄러 전용")
def test_task_xml_accepted_by_schtasks(tmp_path):
    """실제 schtasks 가 XML 을 받아들이는지 확인한다(실행하지 않고 등록·조회·삭제만 한다)."""
    import subprocess

    name = "notion-pdf-mcp-ci-test"
    # 개발자 PC 에서 돌려도 실제 색인이 시작되지 않도록 트리거를 1년 뒤로 두고 작업을 비활성화한다.
    first = datetime.now().replace(microsecond=0) + timedelta(days=365)
    xml = task_xml(Settings(), sys.executable, first).replace("<Enabled>true</Enabled>", "<Enabled>false</Enabled>")
    p = tmp_path / "task.xml"
    p.write_text(xml, encoding="utf-16")
    try:
        r = subprocess.run(["schtasks", "/create", "/tn", name, "/xml", str(p), "/f"], capture_output=True, text=True, check=False)
        assert r.returncode == 0, r.stderr or r.stdout
        # 조회 출력은 콘솔 코드 페이지라 디코딩하지 않고 바이트로 비교한다.
        r = subprocess.run(["schtasks", "/query", "/tn", name, "/xml"], capture_output=True, check=False)
        assert r.returncode == 0
        assert b"PT0S" in r.stdout or "PT0S".encode("utf-16-le") in r.stdout
    finally:
        subprocess.run(["schtasks", "/end", "/tn", name], capture_output=True, check=False)
        subprocess.run(["schtasks", "/delete", "/tn", name, "/f"], capture_output=True, check=False)


def test_token_roundtrip_and_missing(monkeypatch):
    from notion_pdf_mcp import secrets

    saved: dict[str, str] = {}
    monkeypatch.setattr(secrets, "_store", lambda t: saved.update(t=t))
    monkeypatch.setattr(secrets, "_load", lambda: saved.get("t"))
    with pytest.raises(secrets.CredentialError, match="notion-pdf auth"):
        secrets.load_token()
    secrets.store_token("  ntn_abc123\n")
    assert secrets.load_token() == "ntn_abc123"
    with pytest.raises(secrets.CredentialError):
        secrets.store_token('bad "token"')


@pytest.mark.parametrize("make_error", [
    lambda: secrets.CredentialError("토큰 없음"),
    lambda: config.ConfigError("설정 오류"),
    lambda: NotionError(401, "unauthorized"),
])
def test_index_retry_skips_permanent_errors(monkeypatch, caplog, make_error):
    """토큰 없음·만료, 설정 오류는 다시 실행해도 같으므로 반복하지 않고 메시지와 함께 끝낸다."""
    from notion_pdf_mcp import cli

    def once(args, log):
        raise make_error()

    def sleep(seconds):  # 재시도하면 무한 반복이 되므로 바로 실패시킨다
        pytest.fail(f"영구 오류를 재시도했습니다(sleep {seconds})")

    monkeypatch.setattr(cli, "_index_once", once)
    monkeypatch.setattr(cli.time, "sleep", sleep)
    assert cli.main(["index", "--retry"]) == 1
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and errors[0].exc_info is None  # 메시지만 한 번 남긴다


@pytest.mark.parametrize("body", ["incremental_hours = 0\n", "full_days = 1.5\n", "max_pdf_mb = \"many\"\n",
                                  "exclude_page_ids = [\"not-an-id\"]\n", "broken = [\n"])
def test_load_settings_rejects_invalid(tmp_path, body):
    (tmp_path / "config.toml").write_text(body, encoding="utf-8")
    with pytest.raises(config.ConfigError, match="config.toml"):
        config.load_settings()


def test_unsupported_platform_exits_with_message(monkeypatch, capsys):
    from notion_pdf_mcp import cli

    monkeypatch.setattr(sys, "platform", "linux")
    assert cli.main(["status"]) == 1
    assert "macOS" in capsys.readouterr().err


def test_streams_redirected_when_missing(monkeypatch, tmp_path):
    """pythonw 로 실행하면 stdout/stderr 가 None 이므로 task.out.log 로 보낸다."""
    from notion_pdf_mcp import cli

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    cli._ensure_streams()
    try:
        print("출력 확인")
        sys.stdout.flush()
        assert "출력 확인" in (tmp_path / "task.out.log").read_text(encoding="utf-8")
    finally:
        sys.stdout.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 전용")
def test_reindex_windows_creation_flags(monkeypatch):
    import subprocess

    from notion_pdf_mcp import service

    calls = []

    def popen(cmd, **kw):
        calls.append(kw)
        if len(calls) == 1:
            raise OSError("breakaway 허용 안 됨")

    monkeypatch.setattr(subprocess, "Popen", popen)
    service.start_reindex()
    assert len(calls) == 2  # Job 에서 분리하지 못하면 분리 없이 다시 실행
    assert calls[0]["creationflags"] & subprocess.CREATE_BREAKAWAY_FROM_JOB
    assert not calls[1]["creationflags"] & subprocess.CREATE_BREAKAWAY_FROM_JOB
    for kw in calls:
        assert kw["creationflags"] & subprocess.CREATE_NO_WINDOW
        assert not kw["creationflags"] & subprocess.DETACHED_PROCESS
        assert kw["env"]["PYTHONUTF8"] == "1"


@pytest.mark.skipif(sys.platform != "win32" or not os.environ.get("CI"),
                    reason="Windows CI 전용(실제 자격 증명 관리자 사용)")
def test_win_credential_manager_roundtrip(monkeypatch):
    """실제 keyring(WinVault)으로 저장·조회한다. 개발자 토큰과 겹치지 않도록 테스트용 이름을 쓴다."""
    import keyring
    from keyring.errors import PasswordDeleteError

    monkeypatch.setattr(secrets, "CREDENTIAL_SERVICE", "notion-pdf-mcp-ci-test")
    try:
        secrets._win_store("ntn_ci_test")
        assert secrets._win_load() == "ntn_ci_test"
    finally:
        with contextlib.suppress(PasswordDeleteError):  # 저장이 실패했으면 지울 항목이 없다
                keyring.delete_password("notion-pdf-mcp-ci-test", secrets.CREDENTIAL_ACCOUNT)


def test_schtasks_failure_prints_one_line(monkeypatch, capsys):
    """schtasks 실패는 traceback 없이 한 줄로 표시하고 1로 끝낸다."""
    import subprocess

    from notion_pdf_mcp import cli, schedule

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "작업이 없습니다"))
    monkeypatch.setattr(schedule.subprocess, "run", subprocess.run)
    assert cli.main(["schedule", "run"]) == 1
    err = capsys.readouterr().err.strip()
    assert err == "오류: schtasks /run 실패: 작업이 없습니다"


def test_pre_run_error_recorded_in_status(monkeypatch):
    """토큰·설정 오류처럼 색인 시작 전에 끝난 실패도 index_status 의 last_error 에 표시한다."""
    from notion_pdf_mcp import cli, service

    def once(args, log):
        raise secrets.CredentialError("토큰 없음")

    monkeypatch.setattr(cli, "_index_once", once)
    assert cli.main(["index"]) == 1
    assert "토큰 없음" in service.index_status()["runs"]["last_error"]


def test_eta_only_for_full_runs(monkeypatch):
    import json

    from notion_pdf_mcp import crawler, service
    from notion_pdf_mcp.config import db_path
    from notion_pdf_mcp.store import Store

    monkeypatch.setattr(crawler, "is_running", lambda: True)
    s = Store(db_path())
    for mode, has_eta in (("incremental", False), ("full", True)):
        s.set_meta("progress", json.dumps({"mode": mode, "pages_listed": 100, "pages_per_min": 50,
                                           "pages_total_estimate": 225000}))
        assert ("eta_hours" in service.index_status()["progress"]) is has_eta


def test_status_check_does_not_make_indexer_skip(monkeypatch):
    """상태 확인이 잠금을 잠깐 잡는 동안 색인이 시작되어도 건너뛰지 않는다."""
    import threading

    from notion_pdf_mcp import crawler
    from notion_pdf_mcp.config import data_dir

    fh = open(data_dir() / "index.lock", "a")  # noqa: SIM115 - 타이머가 닫는다
    assert crawler._try_lock(fh)
    t = threading.Timer(0.2, lambda: (crawler._unlock(fh), fh.close()))
    t.start()
    with crawler.RunLock():
        pass
    t.join()
