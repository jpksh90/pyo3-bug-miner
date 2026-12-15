"""HTTP clients: crates.io via requests (disk-cached); GitHub via the githubkit SDK."""
from __future__ import annotations

import os
import re
import time
from typing import Any, Callable, Iterable

import requests
from githubkit import GitHub
from githubkit.exception import GitHubException, RequestFailed
from githubkit.retry import RetryChainDecision, RetryRateLimit, RetryServerError

from .cache import DiskCache, cache_key
from .config import endpoint
from .http_cache import DiskCacheStrategy
from .log import get_logger
from .token_bucket import EngageOnRateLimit, TokenBucketThrottler

log = get_logger()

class ApiError(RuntimeError):
    def __init__(self, status: int, url: str, message: str = ""):
        super().__init__(f"HTTP {status} for {url}: {message[:200]}")
        self.status = status
        self.url = url


def parse_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        m = re.match(r'\s*<([^>]+)>\s*;\s*rel="next"', part)
        if m:
            return m.group(1)
    return None


class HttpClient:
    """Cached, retrying JSON client. `session` and `sleep` are injectable for tests."""

    def __init__(
        self,
        base_url: str,
        cache: DiskCache | None = None,
        headers: dict[str, str] | None = None,
        max_retries: int = 6,
        backoff_base: float = 2.0,
        backoff_max: float = 900.0,
        timeout: float = 60.0,
        min_interval: float = 0.0,
        negative_statuses: Iterable[int] = (),
        retry_after_header: str = "Retry-After",
        session: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ):
        self.base_url = base_url.rstrip("/")
        self.cache = cache
        self.headers = headers or {}
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.timeout = timeout
        self.min_interval = min_interval
        self.negative_statuses = set(negative_statuses)
        self.retry_after_header = retry_after_header
        self.session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._last_request = 0.0
        self.stats = {"requests": 0, "cache_hits": 0, "sleeps": 0}

    # -- hooks for subclasses -------------------------------------------------
    def _after_response(self, resp: Any) -> None:
        pass

    def _wait_seconds(self, resp: Any, attempt: int) -> float | None:
        """Return seconds to wait before retrying, or None if the response is final."""
        status = resp.status_code
        if status >= 500:
            return min(self.backoff_max, self.backoff_base * 2**attempt)
        if status == 429:
            return self._retry_after(resp, attempt)
        return None

    def _retry_after(self, resp: Any, attempt: int) -> float:
        ra = resp.headers.get(self.retry_after_header)
        if ra and ra.strip().isdigit():
            return min(self.backoff_max, float(ra) + 1)
        return min(self.backoff_max, self.backoff_base * 2**attempt)

    # -------------------------------------------------------------------------
    def _url(self, path: str) -> str:
        return path if path.startswith("http") else f"{self.base_url}/{path.lstrip('/')}"

    def _throttle(self) -> None:
        if self.min_interval:
            wait = self.min_interval - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        accept: str | None = None,
        as_text: bool = False,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """Returns {"status", "data", "link"}; `data` is parsed JSON, or text when as_text."""
        url = self._url(path)
        key = cache_key(method, url, params, {"b": json_body, "a": accept, "t": as_text})
        if use_cache and self.cache:
            hit = self.cache.get(key)
            if hit is not None:
                self.stats["cache_hits"] += 1
                return hit
        headers = dict(self.headers)
        if accept:
            headers["Accept"] = accept
        last: Any = None
        for attempt in range(self.max_retries + 1):
            self._throttle()
            self.stats["requests"] += 1
            try:
                resp = self.session.request(
                    method, url, params=params, json=json_body, headers=headers, timeout=self.timeout
                )
            except requests.RequestException as exc:
                wait = min(self.backoff_max, self.backoff_base * 2**attempt)
                log.warning("network error (%s); retry in %.0fs", type(exc).__name__, wait)
                self._sleep(wait)
                continue
            last = resp
            self._after_response(resp)
            wait = self._wait_seconds(resp, attempt)
            if wait is not None:
                log.warning("HTTP %s on %s; sleeping %.0fs (attempt %d)", resp.status_code, url, wait, attempt + 1)
                self.stats["sleeps"] += 1
                self._sleep(wait)
                continue
            break
        if last is None:
            raise ApiError(0, url, "no response after retries")
        status = last.status_code
        if status >= 400 and status not in self.negative_statuses:
            raise ApiError(status, url, getattr(last, "text", ""))
        if as_text:
            data: Any = last.text
        else:
            try:
                data = last.json() if status < 400 else None
            except ValueError:
                data = None
        result = {"status": status, "data": data, "link": last.headers.get("Link")}
        if use_cache and self.cache:
            self.cache.put(key, result)
        return result

    def get(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
        return self.request("GET", path, params=params, **kw)


class GitHubClient:
    """GitHub access through the githubkit SDK (auth, retry on rate limits and 5xx, timeouts).

    Keeps a small dict-returning surface (`get`, `paginate`, `graphql`) so the pipeline stages work on plain JSON.
    Responses are cached on disk (ETag revalidation): an unchanged resource costs a free `304`, not quota.
    """

    def __init__(self, cfg: dict[str, Any], transport: Any = None, token: str | None = None):
        g = cfg["github"]
        token = os.environ.get(g["token_env"], "") if token is None else token
        if not token:
            log.warning("%s is not set; unauthenticated GitHub access is heavily rate limited", g["token_env"])
        self.has_token = bool(token)
        retries = g["max_retries"]
        throttler = TokenBucketThrottler.from_cfg(cfg)
        self._gh = GitHub(
            token or None, base_url=g["api_url"], user_agent=g["user_agent"], timeout=g["timeout_seconds"],
            transport=transport, throttler=throttler,
            **self._cache_options(g),
            auto_retry=EngageOnRateLimit(RetryChainDecision(RetryRateLimit(retries), RetryServerError(retries)), throttler),
        )
        self.cfg = cfg
        self.base_headers = {"Accept": g["accept_header"], "X-GitHub-Api-Version": g["api_version"]}
        self.graphql_url = g["graphql_url"]
        self.per_page = g["per_page"]
        self._negative = set(g["negative_cache_statuses"])
        self.stats = {"requests": 0}

    @staticmethod
    def _cache_options(g: dict[str, Any]) -> dict[str, Any]:
        hc = g["http_cache"]
        if not hc["enabled"]:
            return {"http_cache": False}
        return {"http_cache": True, "cache_strategy": DiskCacheStrategy(hc["path"], hc["max_size_mb"] * 1024 * 1024)}

    def request(self, method: str, path: str, params: dict[str, Any] | None = None, json_body: Any = None,
                accept: str | None = None, as_text: bool = False) -> dict[str, Any]:
        """Returns {"status", "data", "link"}. Deterministic client errors (404, 410, ...) return data=None;
        anything else that fails after the SDK's retries raises ApiError."""
        headers = dict(self.base_headers)
        if accept:
            headers["Accept"] = accept
        self.stats["requests"] += 1
        try:
            resp = self._gh.request(method, path, params=params, json=json_body, headers=headers)
        except RequestFailed as exc:
            status = exc.response.status_code
            if status in self._negative:
                return {"status": status, "data": None, "link": None}
            raise ApiError(status, str(exc.request.url), exc.response.text) from exc
        except GitHubException as exc:
            raise ApiError(0, path, f"{type(exc).__name__}: {exc}") from exc
        raw = resp.raw_response
        try:
            data = raw.text if as_text else raw.json()
        except ValueError:
            data = None
        return {"status": raw.status_code, "data": data, "link": raw.headers.get("Link")}

    def get(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
        return self.request("GET", path, params=params, **kw)

    def paginate(self, path: str, params: dict[str, Any] | None = None, max_pages: int | None = None,
                 list_key: str | None = None):
        """Yield items from a paginated REST list endpoint, following Link headers."""
        params = dict(params or {})
        params.setdefault("per_page", self.per_page)
        url: str | None = path
        pages = 0
        first = True
        while url:
            res = self.get(url, params if first else None)
            first = False
            if res["status"] >= 400:
                return
            data = res["data"]
            items = data.get(list_key, []) if (list_key and isinstance(data, dict)) else data
            for it in items or []:
                yield it
            pages += 1
            if max_pages and pages >= max_pages:
                return
            url = parse_next_link(res["link"])

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Returns the full response body. Partial results (e.g. one NOT_FOUND repo in a batch) are not errors."""
        res = self.request("POST", self.graphql_url, json_body={"query": query, "variables": variables or {}})
        data = res["data"] or {}
        if data.get("errors") and not data.get("data"):
            raise ApiError(res["status"], self.graphql_url, str(data["errors"]))
        return data
