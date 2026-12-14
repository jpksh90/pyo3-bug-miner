"""HTTP/GitHub clients: token from env (never logged), primary+secondary rate-limit backoff, raw-response disk cache."""
from __future__ import annotations

import os
import re
import time
from typing import Any, Callable, Iterable

import requests

from .cache import DiskCache, cache_key
from .config import endpoint
from .log import get_logger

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


class GitHubClient(HttpClient):
    def __init__(self, cfg: dict[str, Any], cache: DiskCache | None = None, **kw: Any):
        g = cfg["github"]
        token = os.environ.get(g["token_env"], "")
        headers = {
            "Accept": g["accept_header"],
            "X-GitHub-Api-Version": g["api_version"],
            "User-Agent": g["user_agent"],
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        else:
            log.warning("%s is not set; unauthenticated GitHub access is heavily rate limited", g["token_env"])
        self.has_token = bool(token)
        kw.setdefault("max_retries", g["max_retries"])
        kw.setdefault("backoff_base", g["backoff_base_seconds"])
        kw.setdefault("backoff_max", g["backoff_max_seconds"])
        kw.setdefault("timeout", g["timeout_seconds"])
        kw.setdefault("negative_statuses", g["negative_cache_statuses"])
        kw.setdefault("retry_after_header", g["retry_after_header"])
        super().__init__(g["api_url"], cache=cache, headers=headers, **kw)
        self.graphql_url = g["graphql_url"]
        self.per_page = g["per_page"]
        self.min_remaining = g["min_remaining_before_sleep"]
        self.cfg = cfg
        self._rate_limit_statuses = set(g["rate_limit_statuses"])
        self._secondary_markers = [m.lower() for m in g["secondary_limit_markers"]]
        self._remaining: int | None = None
        self._reset: float | None = None

    def _after_response(self, resp: Any) -> None:
        # Primary limit: pause proactively so we never burn into a 403.
        try:
            rem = resp.headers.get("X-RateLimit-Remaining")
            rst = resp.headers.get("X-RateLimit-Reset")
            self._remaining = int(rem) if rem is not None else None
            self._reset = float(rst) if rst is not None else None
        except (TypeError, ValueError):
            self._remaining = self._reset = None
        if self._remaining is not None and self._remaining <= self.min_remaining and self._reset:
            wait = self._reset - self._clock() + 1
            if wait > 0 and resp.status_code < 400:
                wait = min(self.backoff_max, wait)
                log.warning("primary rate limit nearly exhausted; sleeping %.0fs", wait)
                self.stats["sleeps"] += 1
                self._sleep(wait)

    def _wait_seconds(self, resp: Any, attempt: int) -> float | None:
        status = resp.status_code
        if status in self._rate_limit_statuses:
            body = ""
            try:
                body = resp.text.lower()
            except Exception:
                pass
            rem = resp.headers.get("X-RateLimit-Remaining")
            if rem == "0" and resp.headers.get("X-RateLimit-Reset"):
                return min(self.backoff_max, max(1.0, float(resp.headers["X-RateLimit-Reset"]) - self._clock() + 1))
            if resp.headers.get(self.retry_after_header) or any(m in body for m in self._secondary_markers) or status == 429:
                return self._retry_after(resp, attempt)
            return None  # genuine 403 (permissions) -> surface as error
        return super()._wait_seconds(resp, attempt)

    # ------------------------------------------------------------------
    def endpoint(self, name: str, **kw: Any) -> str:
        return endpoint(self.cfg, "github", name, **kw)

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
        res = self.request("POST", self.graphql_url, json_body={"query": query, "variables": variables or {}})
        data = res["data"] or {}
        if data.get("errors") and not data.get("data"):
            raise ApiError(res["status"], self.graphql_url, str(data["errors"]))
        return data
