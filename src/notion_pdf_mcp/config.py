"""경로·설정. 모든 상태는 하나의 데이터 폴더에 저장한다."""

from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

APP = "notion-pdf-mcp"
# 키체인·자격 증명 관리자 항목 이름. 기존 설치의 저장 항목을 그대로 쓰도록 값을 바꾸지 않는다.
CREDENTIAL_SERVICE = APP
CREDENTIAL_ACCOUNT = "notion-pat"
# 색인이 실패하면 이 시간 뒤 다시 실행한다(launchd ThrottleInterval, Windows index --retry).
RETRY_MINUTES = 10
SUPPORTED_PLATFORMS = ("darwin", "win32")


class ConfigError(ValueError):
    """config.toml 이 잘못되었다. 고칠 때까지 다시 실행해도 같은 오류가 나므로 재시도하지 않는다."""


def _default_data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / APP
    return Path.home() / "Library" / "Application Support" / APP


def data_dir() -> Path:
    override = os.environ.get("NOTION_PDF_MCP_HOME")
    d = Path(override) if override else _default_data_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path() -> Path:
    return data_dir() / "index.db"


def log_path() -> Path:
    return data_dir() / "index.log"


@dataclass
class Settings:
    exclude_page_ids: set[str] = field(default_factory=set)
    max_pdf_mb: int = 100
    incremental_hours: int = 3
    full_days: int = 7


def normalize_id(raw: str) -> str:
    """URL 이나 하이픈 유무와 관계없이 Notion id 를 하이픈 있는 UUID 로 바꾼다."""
    m = re.findall(r"[0-9a-fA-F]{32}", raw.replace("-", ""))
    if not m:
        raise ValueError(f"Notion id 가 아닙니다: {raw}")
    s = m[-1].lower()
    return f"{s[:8]}-{s[8:12]}-{s[12:16]}-{s[16:20]}-{s[20:]}"


def load_settings() -> Settings:
    p = data_dir() / "config.toml"
    if not p.exists():
        return Settings()
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
        s = Settings()
        s.exclude_page_ids = {normalize_id(x) for x in raw.get("exclude_page_ids", [])}
        for k in ("max_pdf_mb", "incremental_hours", "full_days"):
            if k in raw:
                v = raw[k]
                if not isinstance(v, int) or isinstance(v, bool) or v < 1:
                    raise ValueError(f"{k} 는 1 이상의 정수여야 합니다: {v!r}")
                setattr(s, k, v)
    except (ValueError, TypeError) as e:  # tomllib.TOMLDecodeError 는 ValueError 의 하위 클래스
        raise ConfigError(f"{p} 설정 오류: {e}") from e
    return s
