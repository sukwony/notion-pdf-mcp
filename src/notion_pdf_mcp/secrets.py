"""PAT 저장. OS 별 저장소를 모듈을 불러올 때 한 번만 고른다.

- macOS: 키체인. /usr/bin/security 로 처리해 백그라운드 실행 중 권한 대화상자가 뜨지 않게 한다.
- Windows: 자격 증명 관리자(keyring 의 WinVault 백엔드).
"""

from __future__ import annotations

import subprocess
import sys

from .config import CREDENTIAL_ACCOUNT, CREDENTIAL_SERVICE

SECURITY = "/usr/bin/security"
MISSING_TOKEN_MSG = "저장된 Notion 토큰이 없습니다. `notion-pdf auth` 로 등록하세요."


class CredentialError(RuntimeError):
    """토큰이 없거나 저장소를 쓸 수 없다. 다시 실행해도 해결되지 않으므로 재시도하지 않는다."""


def _validate(token: str) -> str:
    token = token.strip()
    if not token or any(c in token for c in ' "\\\n'):
        raise CredentialError("토큰 형식이 올바르지 않습니다.")
    return token


def _mac_store(token: str) -> None:
    # -i 모드로 stdin 을 통해 전달해 토큰이 프로세스 인자에 노출되지 않게 한다.
    cmd = f'add-generic-password -U -s {CREDENTIAL_SERVICE} -a {CREDENTIAL_ACCOUNT} -w "{token}"\n'
    r = subprocess.run([SECURITY, "-i"], input=cmd, text=True, capture_output=True, check=False)
    if r.returncode != 0:
        raise CredentialError(f"키체인 저장 실패: {r.stderr.strip()}")


def _mac_load() -> str | None:
    r = subprocess.run(
        [SECURITY, "find-generic-password", "-s", CREDENTIAL_SERVICE, "-a", CREDENTIAL_ACCOUNT, "-w"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,  # 항목이 없으면 실패한다
    )
    return r.stdout if r.returncode == 0 else None


def _win_store(token: str) -> None:
    import keyring

    # WinVault 백엔드는 CredWrite 실패(pywintypes.error)를 KeyringError 로 바꾸지 않으므로 모든 예외를 받는다.
    try:
        keyring.set_password(CREDENTIAL_SERVICE, CREDENTIAL_ACCOUNT, token)
    except Exception as e:
        raise CredentialError(f"자격 증명 관리자 저장 실패: {e}") from e


def _win_load() -> str | None:
    import keyring

    try:
        return keyring.get_password(CREDENTIAL_SERVICE, CREDENTIAL_ACCOUNT)
    except Exception as e:
        raise CredentialError(f"자격 증명 관리자 조회 실패: {e}") from e


if sys.platform == "win32":
    STORE_NAME, _store, _load = "자격 증명 관리자", _win_store, _win_load
else:
    STORE_NAME, _store, _load = "키체인", _mac_store, _mac_load


def store_token(token: str) -> None:
    _store(_validate(token))


def load_token() -> str:
    token = (_load() or "").strip()
    if not token:
        raise CredentialError(MISSING_TOKEN_MSG)
    return token
