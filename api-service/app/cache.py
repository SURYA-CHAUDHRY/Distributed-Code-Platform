"""Tiny in-process response cache for safe GETs.

Only caches `GET /health` always, `GET /submissions` (list), and
`GET /submissions/{id}` when the submission reached a terminal status
(COMPLETED/FAILED/TIMEOUT) — a QUEUED/RUNNING response is never cached,
so polling clients still observe status transitions immediately.

Toggle with API_CACHE_ENABLED / API_CACHE_TTL_SEC, or bypass per request
with `Cache-Control: no-cache` / `X-Bypass-Cache: 1` (used by the load
test to measure with caching off). Adds an `X-Cache: HIT|MISS` header.
"""

import json
import logging
import time
from typing import Callable, Optional

from app.config import settings

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = {"COMPLETED", "FAILED", "TIMEOUT"}


def _is_cacheable_path(path: str, body: bytes) -> bool:
    if path == "/health" or path == "/submissions":
        return True
    if path.startswith("/submissions/"):
        try:
            doc = json.loads(body.decode("utf-8"))
        except Exception:
            return False
        return isinstance(doc, dict) and doc.get("status") in TERMINAL_STATUSES
    return False


class CacheMiddleware:
    def __init__(self, app) -> None:
        self.app = app
        self._store: dict = {}
        self._clock: Callable[[], float] = time.monotonic

    def reset(self) -> None:
        self._store.clear()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("method") != "GET":
            await self.app(scope, receive, send)
            return

        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        bypass = (
            "no-cache" in headers.get("cache-control", "").lower()
            or "x-bypass-cache" in headers
        )
        path = scope.get("path", "")
        cacheable_path = path == "/health" or path.startswith("/submissions")
        if (
            not settings.cache_enabled
            or settings.cache_ttl_sec <= 0
            or bypass
            or not cacheable_path
        ):
            await self._send_with_cache_header(scope, receive, send, "BYPASS")
            return

        key = (scope.get("method"), path, scope.get("query_string", b""))
        now = self._clock()
        entry: Optional[tuple] = self._store.get(key)
        if entry and entry[0] > now:
            _, status, resp_headers, body = entry
            hit_headers = resp_headers + [
                (b"x-cache", b"HIT"),
                (b"content-length", str(len(body)).encode()),
            ]
            await send({"type": "http.response.start", "status": status, "headers": hit_headers})
            await send({"type": "http.response.body", "body": body})
            return

        captured_status: int = 200
        captured_headers: list = []
        chunks: list[bytes] = []

        async def capture_send(message) -> None:
            nonlocal captured_status, captured_headers
            if message["type"] == "http.response.start":
                captured_status = message.get("status", 200)
                captured_headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() not in (b"x-cache", b"content-length")
                ]
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        await self.app(scope, receive, capture_send)
        body = b"".join(chunks)
        resp_headers = captured_headers + [
            (b"x-cache", b"MISS"),
            (b"content-length", str(len(body)).encode()),
        ]
        if captured_status == 200 and _is_cacheable_path(path, body):
            self._store[key] = (
                self._clock() + settings.cache_ttl_sec,
                captured_status,
                captured_headers,
                body,
            )
        await send({"type": "http.response.start", "status": captured_status, "headers": resp_headers})
        await send({"type": "http.response.body", "body": body})

    async def _send_with_cache_header(self, scope, receive, send, value: str) -> None:
        async def wrapped(message) -> None:
            if message["type"] == "http.response.start":
                hdrs = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != b"x-cache"
                ]
                hdrs.append((b"x-cache", value.encode()))
                message = {**message, "headers": hdrs}
            await send(message)

        await self.app(scope, receive, wrapped)
