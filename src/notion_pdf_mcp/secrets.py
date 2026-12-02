"""macOS 키체인에 PAT 저장. /usr/bin/security 로 처리해 백그라운드 실행 중 권한 대화상자가 뜨지 않게 한다."""

from __future__ import annotations

import subprocess

from .config import KEYCHAIN_ACCOUNT, KEYCHAIN_SERVICE

SECURITY = "/usr/bin/security"


def store_token(token: str) -> None:
    token = token.strip()
    if not token or any(c in token for c in ' "\\\n'):
        raise ValueError("토큰 형식이 올바르지 않습니다.")
    # -i 모드로 stdin 을 통해 전달해 토큰이 프로세스 인자에 노출되지 않게 한다.
    cmd = f'add-generic-password -U -s {KEYCHAIN_SERVICE} -a {KEYCHAIN_ACCOUNT} -w "{token}"\n'
    r = subprocess.run([SECURITY, "-i"], input=cmd, text=True, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"키체인 저장 실패: {r.stderr.strip()}")


def load_token() -> str:
    r = subprocess.run(
        [SECURITY, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if r.returncode != 0:
        raise RuntimeError("키체인에 Notion 토큰이 없습니다. `notion-pdf auth` 로 등록하세요.")
    return r.stdout.strip()
