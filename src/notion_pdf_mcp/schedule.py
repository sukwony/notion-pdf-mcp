"""주기 실행 등록. macOS 는 launchd, Windows 는 작업 스케줄러를 사용한다.

두 OS 모두 같은 동작을 목표로 한다.
- incremental_hours 마다 `notion-pdf index` 실행(잠자기 중 놓친 실행은 깨어난 뒤 실행)
- 등록 직후 1회 실행
- 실패하면 다시 실행(Windows: 실패 10분 뒤, macOS: 직전 시작으로부터 10분이 지난 뒤)
  토큰 없음·만료, 설정 오류는 Windows 에서는 다시 실행하지 않는다. macOS 는 launchd 가 종료 코드만 보므로
  다음 주기와 관계없이 10분마다 다시 실행하고 같은 오류를 index.log 에 남긴다.
- 이미 실행 중이면 새 실행은 무시
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

from .config import RETRY_MINUTES, Settings, data_dir, log_path

LABEL = "local.notion-pdf-mcp.index"
TASK_NAME = "notion-pdf-mcp-index"


def install(settings: Settings) -> str:
    """등록하고 바로 1회 실행한다. 반환값은 사용자에게 보여 줄 등록 위치 설명(plist 경로 또는 작업 이름)이다."""
    if sys.platform == "win32":
        return _win_install(settings)
    return _mac_install(settings)


def uninstall() -> None:
    if sys.platform == "win32":
        _win_end()
        _schtasks("/delete", "/tn", TASK_NAME, "/f", check=False)
        return
    _bootout(os.getuid())
    plist_path().unlink(missing_ok=True)


def run_now() -> None:
    if sys.platform == "win32":
        _schtasks("/run", "/tn", TASK_NAME)
        return
    subprocess.run(["launchctl", "kickstart", f"gui/{os.getuid()}/{LABEL}"], check=True)


# --- macOS: launchd ---------------------------------------------------------


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _bootout(uid: int) -> None:
    """기존 작업을 내리고 실제로 사라질 때까지 기다린다(bootout 은 비동기라 바로 bootstrap 하면 실패한다)."""
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True, check=False)  # 등록되지 않았으면 실패한다
    for _ in range(30):
        if subprocess.run(["launchctl", "print", f"gui/{uid}/{LABEL}"], capture_output=True, check=False).returncode != 0:
            return
        time.sleep(0.5)


def _mac_install(settings: Settings) -> str:
    uid = os.getuid()
    p = plist_path()
    # launchd 는 PATH 가 최소한이므로 가상환경의 파이썬을 절대 경로로 지정한다.
    plist = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "notion_pdf_mcp.cli", "index"],
        "StartInterval": settings.incremental_hours * 3600,
        "RunAtLoad": True,
        # 실패(네트워크 끊김 등)로 끝나면 10분 뒤 다시 실행한다. 정상 종료면 다음 주기를 기다린다.
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": RETRY_MINUTES * 60,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "StandardOutPath": str(log_path().with_name("launchd.out.log")),
        "StandardErrorPath": str(log_path().with_name("launchd.err.log")),
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    _bootout(uid)
    p.write_bytes(plistlib.dumps(plist))
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(p)], check=True)
    return str(p)


# --- Windows: 작업 스케줄러 ---------------------------------------------------


class ScheduleError(RuntimeError):
    """주기 실행 등록·실행 요청 실패(예: 등록 전에 run)."""


def _schtasks(*args: str, check: bool = True) -> None:
    r = subprocess.run(["schtasks", *args], capture_output=True, text=True, errors="replace", check=False)
    if check and r.returncode != 0:
        raise ScheduleError(f"schtasks {args[0]} 실패: {(r.stderr or r.stdout).strip()}")


def _win_end() -> None:
    """실행 중인 작업을 끝낸다. /delete 만으로는 실행 중인 색인(--retry 반복 포함)이 계속되므로 먼저 종료한다."""
    _schtasks("/end", "/tn", TASK_NAME, check=False)


def _pythonw() -> str:
    """콘솔 창이 뜨지 않도록 같은 가상환경의 pythonw.exe 를 사용한다."""
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def task_xml(settings: Settings, command: str, first_trigger: datetime) -> str:
    """작업 스케줄러 XML. schtasks 명령줄 옵션으로는 StartWhenAvailable·배터리·실행 시간 제한을 지정할 수 없다.

    - ExecutionTimeLimit PT0S: 기본값(72시간)이면 며칠 걸리는 첫 전체 색인이 강제 종료된다.
    - 작업 스케줄러의 RestartOnFailure 는 종료 코드가 아니라 시작 실패에만 반응하므로,
      실패 후 재실행은 `index --retry` 가 프로세스 안에서 처리한다.
    - UserId 는 넣지 않는다. 생략하면 등록하는 사용자로 실행되고, Entra(AzureAD)·도메인 계정 이름 형식 문제를 피한다.
    """
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Notion 첨부 PDF 본문 색인 (notion-pdf-mcp)</Description>
  </RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <Repetition>
        <Interval>PT{settings.incremental_hours}H</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>{first_trigger.strftime("%Y-%m-%dT%H:%M:%S")}</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(command)}</Command>
      <Arguments>-m notion_pdf_mcp.cli index --retry</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def _win_install(settings: Settings) -> str:
    # 첫 실행은 아래 /run 으로 바로 하고, 주기 트리거는 한 주기 뒤부터 시작해 등록 직후 중복 시작을 피한다.
    first = datetime.now().replace(microsecond=0) + timedelta(hours=settings.incremental_hours)
    xml = task_xml(settings, _pythonw(), first)
    p = data_dir() / "task.xml"
    p.write_text(xml, encoding="utf-16")
    _win_end()  # 이전 설정(다른 파이썬 경로 등)으로 실행 중인 작업을 먼저 끝낸다.
    try:
        _schtasks("/create", "/tn", TASK_NAME, "/xml", str(p), "/f")
    finally:
        p.unlink(missing_ok=True)  # 등록할 때만 필요하다
    _schtasks("/run", "/tn", TASK_NAME)  # 등록 직후 1회 실행
    return f"작업 스케줄러 '{TASK_NAME}'"
