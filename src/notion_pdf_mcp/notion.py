"""최소한의 Notion REST 클라이언트. 호출 간격 제한과 429/5xx 재시도를 처리한다."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from typing import Any

import httpx

API = "https://api.notion.com/v1"
NOTION_VERSION = "2025-09-03"
MIN_INTERVAL = 0.34  # 평균 초당 3회 제한
MAX_ATTEMPTS = 12

log = logging.getLogger("notion_pdf_mcp")


class NotionError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"Notion API {status}: {message}")
        self.status = status


class Notion:
    def __init__(self, token: str, client: httpx.Client | None = None):
        self._c = client or httpx.Client(
            base_url=API,
            timeout=60,
            headers={
                "Authorization": f"Bearer {token}",
                "Notion-Version": NOTION_VERSION,
                "Content-Type": "application/json",
            },
        )
        self._last = 0.0
        self.calls = 0
        self.throttled = 0

    def request(self, method: str, path: str, **kw: Any) -> dict:
        # 잠자기·네트워크 전환 중에도 긴 색인이 중단되지 않도록 넉넉히 재시도한다(최대 약 10분).
        for attempt in range(MAX_ATTEMPTS):
            wait = self._last + MIN_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1
            try:
                r = self._c.request(method, path, **kw)
            except httpx.TransportError:
                if attempt == MAX_ATTEMPTS - 1:
                    raise
                time.sleep(min(2**attempt, 120))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                delay = float(r.headers.get("Retry-After", min(2**attempt, 120)))
                self.throttled += 1
                log.warning("Notion API %s, %.0f초 후 재시도 (%s %s)", r.status_code, delay, method, path)
                time.sleep(delay)
                continue
            if r.status_code >= 400:
                try:
                    msg = r.json().get("message", r.text)
                except ValueError:
                    msg = r.text
                raise NotionError(r.status_code, msg)
            return r.json()
        raise NotionError(429, "재시도 횟수를 초과했습니다.")

    def me(self) -> dict:
        return self.request("GET", "/users/me")

    def search_pages(self, newest_first: bool = True) -> Iterator[dict]:
        body: dict[str, Any] = {
            "filter": {"property": "object", "value": "page"},
            "sort": {"timestamp": "last_edited_time", "direction": "descending" if newest_first else "ascending"},
            "page_size": 100,
        }
        while True:
            res = self.request("POST", "/search", json=body)
            yield from res.get("results", [])
            if not res.get("has_more"):
                return
            body["start_cursor"] = res["next_cursor"]

    def block_children(self, block_id: str) -> Iterator[dict]:
        params: dict[str, Any] = {"page_size": 100}
        while True:
            res = self.request("GET", f"/blocks/{block_id}/children", params=params)
            yield from res.get("results", [])
            if not res.get("has_more"):
                return
            params["start_cursor"] = res["next_cursor"]

    def block(self, block_id: str) -> dict:
        return self.request("GET", f"/blocks/{block_id}")

    def page(self, page_id: str) -> dict:
        return self.request("GET", f"/pages/{page_id}")
