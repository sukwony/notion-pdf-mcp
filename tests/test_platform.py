"""OS별로 분기한 부분(데이터 폴더·잠금·작업 스케줄러 XML) 테스트. macOS·Windows CI 양쪽에서 실행한다."""

import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import pytest

from notion_pdf_mcp import config
from notion_pdf_mcp.config import Settings
from notion_pdf_mcp.crawler import AlreadyRunning, RunLock, is_running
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
        with pytest.raises(AlreadyRunning):
            with RunLock():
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
    get = lambda path: root.find(path, NS).text  # noqa: E731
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


def test_index_without_retry_raises(monkeypatch):
    from notion_pdf_mcp import cli

    def once(args, log):
        raise RuntimeError("네트워크 끊김")

    monkeypatch.setattr(cli, "_index_once", once)
    with pytest.raises(RuntimeError):
        cli.main(["index"])


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 작업 스케줄러 전용")
def test_task_xml_accepted_by_schtasks(tmp_path):
    """실제 schtasks 가 XML 을 받아들이는지 확인한다(실행하지 않고 등록·조회·삭제만 한다)."""
    import subprocess

    name = "notion-pdf-mcp-ci-test"
    xml = task_xml(Settings(), sys.executable, datetime.now().replace(microsecond=0))
    p = tmp_path / "task.xml"
    p.write_text(xml, encoding="utf-16")
    try:
        r = subprocess.run(["schtasks", "/create", "/tn", name, "/xml", str(p), "/f"], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr or r.stdout
        # 조회 출력은 콘솔 코드 페이지라 디코딩하지 않고 바이트로 비교한다.
        r = subprocess.run(["schtasks", "/query", "/tn", name, "/xml"], capture_output=True)
        assert r.returncode == 0
        assert b"PT0S" in r.stdout or "PT0S".encode("utf-16-le") in r.stdout
    finally:
        subprocess.run(["schtasks", "/delete", "/tn", name, "/f"], capture_output=True)


def test_token_roundtrip_and_missing(monkeypatch):
    from notion_pdf_mcp import secrets

    saved: dict[str, str] = {}
    monkeypatch.setattr(secrets, "_store", lambda t: saved.update(t=t))
    monkeypatch.setattr(secrets, "_load", lambda: saved.get("t"))
    with pytest.raises(RuntimeError, match="notion-pdf auth"):
        secrets.load_token()
    secrets.store_token("  ntn_abc123\n")
    assert secrets.load_token() == "ntn_abc123"
    with pytest.raises(ValueError):
        secrets.store_token('bad "token"')
