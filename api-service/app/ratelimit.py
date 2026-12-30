"""In-memory sliding-window rate limiter (per API instance).

Good enough for this single-instance deployment; a shared store (Redis)
would be needed to enforce one global limit across many API replicas.
"""

import threading
import time
from collections import deque
from typing import Callable, Optional


class RateLimitExceeded(Exception):
    def __init__(self, retry_after_sec: int):
        super().__init__(f"rate limit exceeded, retry after {retry_after_sec}s")
        self.retry_after_sec = retry_after_sec


class RateLimiter:
    def __init__(
        self,
        limit_per_minute: int = 10,
        window_sec: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit_per_minute = limit_per_minute
        self.window_sec = window_sec
        self._clock = clock
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()

    def check(self, key: str, limit: Optional[int] = None) -> None:
        effective = self.limit_per_minute if limit is None else limit
        if effective <= 0:
            raise RateLimitExceeded(retry_after_sec=60)
        now = self._clock()
        cutoff = now - self.window_sec
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= effective:
                retry_after = max(1, int(hits[0] + self.window_sec - now + 0.999))
                raise RateLimitExceeded(retry_after_sec=retry_after)
            hits.append(now)


submission_limiter = RateLimiter(limit_per_minute=10)
