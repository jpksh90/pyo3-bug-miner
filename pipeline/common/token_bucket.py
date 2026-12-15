"""Client-side token-bucket rate limiting for GitHub requests, plugged into githubkit as a throttler.

The throttler is reactive by default: requests flow freely until GitHub answers "API rate limit exceeded"
(primary or secondary); from then on every request is paced through the token buckets.
"""
from __future__ import annotations

import threading
import time
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Callable

from githubkit.exception import RateLimitExceeded
from githubkit.throttling import BaseThrottler

from .config import ConfigError
from .log import get_logger

log = get_logger()

MODES = ("off", "on_rate_limit", "always")


class TokenBucket:
    """Holds up to `burst` tokens, refilled at `rate` tokens/second. `acquire` blocks until one is available."""

    def __init__(self, rate: float, burst: int, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        if rate <= 0 or burst < 1:
            raise ValueError(f"token bucket needs rate > 0 and burst >= 1 (got rate={rate}, burst={burst})")
        self.rate, self.capacity = float(rate), float(burst)
        self._tokens = self.capacity
        self._clock, self._sleep = clock, sleep
        self._last = clock()
        self._lock = threading.Lock()

    def drain(self) -> None:
        """Empty the bucket so pacing starts immediately instead of allowing another burst."""
        with self._lock:
            self._tokens = 0.0
            self._last = self._clock()

    def _take(self) -> float:
        """Take a token if available and return 0; otherwise return seconds to wait (nothing is taken)."""
        with self._lock:
            now = self._clock()
            self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
            self._last = now
            if self._tokens >= 1:
                self._tokens -= 1
                return 0.0
            return (1 - self._tokens) / self.rate

    def acquire(self) -> float:
        """Block until a token is taken; returns total seconds waited."""
        waited = 0.0
        while (wait := self._take()) > 0:
            self._sleep(wait)
            waited += wait
        return waited


class TokenBucketThrottler(BaseThrottler):
    """Routes each request to a bucket by URL path prefix (e.g. the search API has its own, much smaller quota)."""

    def __init__(self, default: TokenBucket, by_prefix: dict[str, TokenBucket] | None = None, active: bool = True,
                 max_concurrency: int = 0):
        self._slots = threading.BoundedSemaphore(max_concurrency) if max_concurrency > 0 else None  # GitHub advises few concurrent requests
        self.default = default
        self.by_prefix = dict(by_prefix or {})
        self.active = active

    def engage(self, reason: str = "") -> None:
        """Start pacing requests (idempotent). Called when GitHub reports a rate limit."""
        if self.active:
            return
        self.active = True
        for b in (self.default, *self.by_prefix.values()):
            b.drain()
        log.warning("GitHub rate limit hit%s; pacing further requests with token buckets", f" ({reason})" if reason else "")

    def bucket_for(self, path: str) -> TokenBucket:
        for prefix, bucket in self.by_prefix.items():
            if path.startswith(prefix):
                return bucket
        return self.default

    @contextmanager
    def acquire(self, request: Any):
        if self._slots:
            self._slots.acquire()
        try:
            waited = self.bucket_for(request.url.path).acquire() if self.active else 0.0
            if waited >= 1:
                log.info("rate limiter: waited %.1fs before %s %s", waited, request.method, request.url.path)
            yield
        finally:
            if self._slots:
                self._slots.release()

    @asynccontextmanager
    async def async_acquire(self, request: Any):  # the pipeline is synchronous; kept to satisfy the interface
        if self.active:
            self.bucket_for(request.url.path).acquire()
        yield

    @classmethod
    def from_cfg(cls, cfg: dict[str, Any]) -> "TokenBucketThrottler | None":
        rl = cfg["github"]["rate_limit"]
        if rl["mode"] not in MODES:
            raise ConfigError(f"github.rate_limit.mode must be one of {MODES}, got {rl['mode']!r}")
        if rl["mode"] == "off":
            return None
        mk = lambda b: TokenBucket(b["rate_per_second"], b["burst"])  # noqa: E731
        return cls(mk(rl["default"]), {rl["search_path_prefix"]: mk(rl["search"])}, active=rl["mode"] == "always",
                   max_concurrency=rl["max_concurrency"])


class EngageOnRateLimit:
    """Retry-decision wrapper: switches the throttler on when a rate limit is hit, then defers to `inner`."""

    def __init__(self, inner: Callable[[Any, int], Any], throttler: TokenBucketThrottler | None):
        self.inner, self.throttler = inner, throttler

    def __call__(self, exc: Any, retry_count: int) -> Any:
        if self.throttler is not None and isinstance(exc, RateLimitExceeded):
            self.throttler.engage(type(exc).__name__)
        return self.inner(exc, retry_count)
