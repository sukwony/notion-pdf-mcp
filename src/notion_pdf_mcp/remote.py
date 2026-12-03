"""서명 URL 요청과, HTTP Range 요청으로 원격 파일의 필요한 바이트만 읽는 파일 객체 (docs/adr/0001).

zipfile 은 파일 끝의 central directory 를 먼저 읽고 필요한 파트만 찾아 읽으므로,
큰 Office 파일도 텍스트 XML 부분만 내려받는다.
"""

from __future__ import annotations

import io
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import httpx

from .errors import InvalidFile, TooLarge

MIN_BLOCK = 64 * 1024
MAX_BLOCK = 8 * 1024 * 1024
# prefetch 할 때 이보다 가까운 구간은 한 번의 요청으로 합친다. 요청 한 번의 지연(수백 ms)이 1MB 안팎을 받는 시간과 비슷하다.
MERGE_GAP = 1024 * 1024
MAX_MERGED = 8 * 1024 * 1024  # 합친 구간 하나의 최대 크기(사이사이 미디어를 함께 받는 양을 제한)
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")


@contextmanager
def get_signed(http: httpx.Client, url: str, refresh: Callable[[], str | None],
               headers: dict[str, str] | None = None) -> Iterator[tuple[httpx.Response, str]]:
    """서명 URL 에 GET 요청을 보내 (응답, 사용한 URL) 을 돌려준다.

    서명 URL 이 만료되면(400·403) refresh() 로 새 URL 을 받아 한 번 다시 요청한다. 새 URL 을 받지 못하거나
    다시 요청해도 실패하면 그 응답을 그대로 돌려주므로, 호출자가 상태 코드를 확인한다.
    """
    for attempt in range(2):
        with http.stream("GET", url, headers=headers) as r:
            if r.status_code in (400, 403) and attempt == 0:
                new = refresh()
                if new:
                    url = new
                    continue
            yield r, url
            return


class RangeFile:
    """seek·read 만 지원하는 읽기 전용 파일 객체.

    - 서버가 Range 를 지원하면(206) 읽을 때마다 필요한 구간만 받는다. 연속해서 읽으면 받는 크기를 두 배씩 늘린다.
    - prefetch() 로 읽을 구간을 미리 알려 주면 가까운 구간끼리 합쳐 적은 요청으로 받아 둔다.
    - 서버가 Range 를 무시하고 전체를 보내면(200) max_full_bytes 까지만 메모리로 받는다. 넘으면 TooLarge.
    - 서명 URL 이 만료되면(400·403) refresh() 로 새 URL 을 받아 한 번 다시 요청한다.
    """

    def __init__(self, http: httpx.Client, url: str, refresh: Callable[[], str | None], max_full_bytes: int):
        self.http, self.url, self.refresh = http, url, refresh
        self.max_full_bytes = max_full_bytes
        self.pos = 0
        self.requests = 0
        self.transferred = 0
        self._full: io.BytesIO | None = None
        self._blocks: list[tuple[int, bytes]] = []  # 받아 둔 (시작 위치, 데이터)
        self._last_end = -1
        self._next_block = MIN_BLOCK
        self.size = self._open()

    # ---- HTTP ----
    def _get(self, range_header: str) -> tuple[int, dict, bytes]:
        with get_signed(self.http, self.url, self.refresh, {"Range": range_header}) as (r, self.url):
            if r.status_code == 416:
                raise InvalidFile("빈 파일입니다.")
            r.raise_for_status()
            self.requests += 1
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf += chunk
                if r.status_code == 200 and len(buf) > self.max_full_bytes:
                    raise TooLarge(f"Range 미지원 서버에서 {self.max_full_bytes // (1024 * 1024)}MB 초과")
            self.transferred += len(buf)
            return r.status_code, dict(r.headers), bytes(buf)

    def _open(self) -> int:
        status, headers, data = self._get(f"bytes=-{MIN_BLOCK}")
        if status == 200:
            self._full = io.BytesIO(data)
            return len(data)
        m = _CONTENT_RANGE.match(headers.get("content-range", ""))
        if not m:
            raise RuntimeError(f"Content-Range 헤더를 해석하지 못했습니다: {headers.get('content-range')!r}")
        self._blocks.append((int(m.group(1)), data))
        return int(m.group(3))

    def _fetch(self, start: int, last: int) -> None:
        status, headers, data = self._get(f"bytes={start}-{last}")
        m = _CONTENT_RANGE.match(headers.get("content-range", ""))
        if status != 206 or not m or int(m.group(1)) != start:
            raise RuntimeError(f"요청한 구간과 다른 응답입니다: {status} {headers.get('content-range')!r}")
        self._blocks.append((start, data))
        self._last_end = start + len(data)

    def prefetch(self, ranges: list[tuple[int, int]]) -> None:
        """[시작, 끝) 구간 목록을 받아, 아직 받지 않은 구간을 합쳐서 미리 받는다."""
        if self._full is not None:
            return
        todo = sorted((max(0, a), min(b, self.size)) for a, b in ranges
                      if a < b and self._cached(max(0, a), min(b, self.size) - max(0, a)) is None)
        merged: list[list[int]] = []
        for a, b in todo:
            if merged and a - merged[-1][1] <= MERGE_GAP and b - merged[-1][0] <= MAX_MERGED:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        for a, b in merged:
            self._fetch(a, b - 1)

    def _cached(self, pos: int, n: int) -> bytes | None:
        for start, data in reversed(self._blocks):
            if start <= pos and pos + n <= start + len(data):
                return data[pos - start:pos - start + n]
        return None

    # ---- 파일 객체 ----
    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = 0) -> int:
        pos = offset if whence == 0 else self.pos + offset if whence == 1 else self.size + offset
        if pos < 0:
            # 일반 파일과 같이 동작한다. zipfile 은 이 오류로 ZIP 이 아닌 작은 파일을 판별한다.
            raise OSError("negative seek position")
        self.pos = pos
        return self.pos

    def read(self, n: int = -1) -> bytes:
        if self._full is not None:
            self._full.seek(self.pos)
            d = self._full.read(n)
            self.pos += len(d)
            return d
        if n is None or n < 0:
            n = self.size - self.pos
        n = min(n, self.size - self.pos)
        if n <= 0:
            return b""
        d = self._cached(self.pos, n)
        if d is None:
            # 직전에 받은 블록 바로 뒤를 이어 읽으면 순차 읽기로 보고 받는 크기를 늘린다.
            self._next_block = min(self._next_block * 2, MAX_BLOCK) if self.pos == self._last_end else MIN_BLOCK
            self._fetch(self.pos, min(self.pos + max(n, self._next_block), self.size) - 1)
            d = self._cached(self.pos, n) or b""
        self.pos += len(d)
        return d

    def close(self) -> None:
        self._blocks = []
        self._full = None
