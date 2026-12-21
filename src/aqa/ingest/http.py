"""A small read-only HTTP client. Every request carries the aqa source tag.

GET everywhere. ``post_json`` exists for APIs that take a read as a POST (a query in the body),
and each caller names the one path it posts to.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from .. import SOURCE_TAG, USER_AGENT

JSON = "application/json"


class SourceError(RuntimeError):
    """A backend failed. The run stops: aqa never returns partial results silently."""


# A transport takes (url, headers, timeout) and returns (status, body bytes). For a POST it is
# called with a fourth argument, the request body.
Transport = Callable[..., tuple[int, bytes]]


def _send(opener, url: str, headers: dict[str, str], timeout: float, body: bytes | None):
    request = urllib.request.Request(
        url, headers=headers, data=body, method="GET" if body is None else "POST"
    )
    try:
        with opener(request, timeout=timeout) as response:  # noqa: S310
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b""


def urllib_transport(
    url: str, headers: dict[str, str], timeout: float, body: bytes | None = None
) -> tuple[int, bytes]:
    return _send(urllib.request.urlopen, url, headers, timeout, body)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # the 3xx comes back as the answer


def no_redirect_transport(
    url: str, headers: dict[str, str], timeout: float, body: bytes | None = None
) -> tuple[int, bytes]:
    """Like ``urllib_transport``, but a redirect is an error: the token never follows one."""
    return _send(urllib.request.build_opener(_NoRedirect).open, url, headers, timeout, body)


class HttpClient:
    def __init__(
        self,
        base_url: str,
        headers: dict[str, str] | None = None,
        transport: Transport | None = None,
        timeout: float = 60.0,
        retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
        ok_status: tuple[int, ...] = (200,),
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
        self.ok_status = ok_status

    def get_json(self, path: str, params: list[tuple[str, Any]] | None = None) -> Any:
        return self._json("GET", path, params, None)

    def post_json(self, path: str, payload: Any) -> Any:
        """POST a JSON body and read a JSON answer. Only for requests that read."""
        return self._json("POST", path, None, json.dumps(payload, sort_keys=True).encode())

    def _json(
        self, method: str, path: str, params: list[tuple[str, Any]] | None, body: bytes | None
    ) -> Any:
        query = urllib.parse.urlencode([(k, str(v)) for k, v in (params or [])])
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        headers = self.headers if body is None else {**self.headers, "Content-Type": JSON}
        last = ""
        for attempt in range(self.retries + 1):
            try:
                if body is None:
                    status, answer = self.transport(url, headers, self.timeout)
                else:
                    status, answer = self.transport(url, headers, self.timeout, body)
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                last = f"{type(exc).__name__}: {exc}"
                status, answer = 0, b""
            if status in self.ok_status:
                try:
                    return json.loads(answer)
                except ValueError as exc:
                    raise SourceError(f"{method} {self._safe(url)}: response is not JSON") from exc
            if status in (0, 429, 500, 502, 503, 504) and attempt < self.retries:
                self.sleep(2**attempt)
                continue
            if status:
                last = f"HTTP {status}: {answer[:300].decode(errors='replace')}"
            break
        raise SourceError(f"{method} {self._safe(url)} failed: {last}")

    @staticmethod
    def _safe(url: str) -> str:
        # Never echo query strings that might carry secrets; paths are enough to debug.
        return url.split("?", 1)[0]
