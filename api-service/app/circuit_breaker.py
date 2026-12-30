"""Circuit breaker for downstream calls (RabbitMQ publishes).

Closed -> calls flow. After `failure_threshold` consecutive failures the
breaker opens and calls fail fast with CircuitOpenError instead of
buffering/hanging against a dead broker. After `reset_timeout_sec` one
half-open trial call is allowed; success closes the breaker, failure
re-opens it.
"""

import asyncio
import logging
import time
from typing import Awaitable, Callable, Optional, TypeVar

from app.config import settings

logger = logging.getLogger(__name__)

T = TypeVar("T")


class CircuitOpenError(Exception):
    pass


class CircuitBreaker:
    def __init__(
        self,
        failure_threshold: int = 5,
        reset_timeout_sec: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.reset_timeout_sec = reset_timeout_sec
        self._clock = clock
        self._consecutive_failures = 0
        self._opened_at: Optional[float] = None
        self._lock = asyncio.Lock()

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        if self._clock() - self._opened_at >= self.reset_timeout_sec:
            return "half_open"
        return "open"

    def reset(self) -> None:
        self._consecutive_failures = 0
        self._opened_at = None

    async def call(self, fn: Callable[[], Awaitable[T]]) -> T:
        if self.state == "open":
            raise CircuitOpenError("circuit breaker is open")
        try:
            result = await fn()
        except Exception:
            async with self._lock:
                self._consecutive_failures += 1
                if self._consecutive_failures >= self.failure_threshold:
                    self._opened_at = self._clock()
                    logger.warning(
                        "Circuit breaker opened after %s consecutive failures",
                        self._consecutive_failures,
                    )
            raise
        async with self._lock:
            self._consecutive_failures = 0
            self._opened_at = None
        return result


publish_breaker = CircuitBreaker(
    failure_threshold=settings.circuit_breaker_failure_threshold,
    reset_timeout_sec=settings.circuit_breaker_reset_timeout_sec,
)
