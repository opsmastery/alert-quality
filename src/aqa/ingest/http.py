"""A small read-only HTTP client. Every request carries the aqa source tag."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from .. import SOURCE_TAG, USER_AGENT


class SourceError(RuntimeError):
    """A backend failed. The run stops: aqa never returns partial results silently."""


# A transport takes (url, headers, timeout) and returns (status, body bytes).
Transport = Callable[[str, dict[str, str], float], tuple[int, bytes]]


def urllib_transport(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b""


class HttpClient:
    def __init__(
        self,
        base_url: str,
        headers: dict[str, str] | None = None,
        transport: Transport | None = None,
        timeout: float = 60.0,
        retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.base_url = base_url.rstrip("/")
        self.headers = {
            "User-Agent": USER_AGENT,
            "X-Source": SOURCE_TAG,
            "Accept": "application/json",
            **(headers or {}),
        }
        self.transport = transport or urllib_transport
        self.timeout = timeout
        self.retries = retries
        self.sleep = sleep

    def get_json(self, path: str, params: list[tuple[str, Any]] | None = None) -> Any:
        query = urllib.parse.urlencode([(k, str(v)) for k, v in (params or [])])
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        last = ""
        for attempt in range(self.retries + 1):
            try:
                status, body = self.transport(url, self.headers, self.timeout)
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                last = f"{type(exc).__name__}: {exc}"
                status, body = 0, b""
            if status == 200:
                try:
                    return json.loads(body)
                except ValueError as exc:
                    raise SourceError(f"GET {self._safe(url)}: response is not JSON") from exc
            if status in (0, 429, 500, 502, 503, 504) and attempt < self.retries:
                self.sleep(2**attempt)
                continue
            if status:
                last = f"HTTP {status}: {body[:300].decode(errors='replace')}"
            break
        raise SourceError(f"GET {self._safe(url)} failed: {last}")

    @staticmethod
    def _safe(url: str) -> str:
        # Never echo query strings that might carry secrets; paths are enough to debug.
        return url.split("?", 1)[0]
