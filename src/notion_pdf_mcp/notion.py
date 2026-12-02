"""최소한의 Notion REST 클라이언트. 호출 간격 제한과 429/5xx 재시도를 처리한다."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import httpx

API = "https://api.notion.com/v1"
NOTION_VERSION = "2025-09-03"
MIN_INTERVAL = 0.34  # 평균 초당 3회 제한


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

    def request(self, method: str, path: str, **kw: Any) -> dict:
        for attempt in range(6):
            wait = self._last + MIN_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1
            try:
                r = self._c.request(method, path, **kw)
            except httpx.TransportError:
                if attempt == 5:
                    raise
                time.sleep(2**attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(float(r.headers.get("Retry-After", 2**attempt)))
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
