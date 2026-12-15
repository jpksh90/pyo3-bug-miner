import httpx
import pytest

from pipeline.common import ConfigError, GitHubClient
from pipeline.common.token_bucket import TokenBucket, TokenBucketThrottler


class FakeTime:
    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def bucket(rate, burst, t):
    return TokenBucket(rate, burst, clock=t.clock, sleep=t.sleep)


def test_burst_is_free_then_requests_are_paced():
    t = FakeTime()
    b = bucket(2.0, 3, t)
    assert [b.acquire() for _ in range(3)] == [0.0, 0.0, 0.0]
    assert b.acquire() == pytest.approx(0.5)  # 2 tokens/s -> one token every 0.5s
    assert b.acquire() == pytest.approx(0.5)


def test_idle_time_refills_up_to_capacity_only():
    t = FakeTime()
    b = bucket(1.0, 2, t)
    b.acquire(); b.acquire()
    t.now += 100  # long idle: refill is capped at burst
    assert b.acquire() == 0.0 and b.acquire() == 0.0
    assert b.acquire() == pytest.approx(1.0)


def test_invalid_parameters_rejected():
    with pytest.raises(ValueError):
        TokenBucket(0, 1)
    with pytest.raises(ValueError):
        TokenBucket(1, 0)


def test_throttler_routes_search_to_its_own_bucket():
    t = FakeTime()
    search, core = bucket(0.5, 1, t), bucket(10, 10, t)
    th = TokenBucketThrottler(core, {"/search": search})
    assert th.bucket_for("/search/code") is search
    assert th.bucket_for("/repos/a/b") is core
    assert th.bucket_for("/graphql") is core


def test_from_cfg_modes(cfg):
    assert TokenBucketThrottler.from_cfg(cfg) is None  # "off" in the test fixture
    cfg["github"]["rate_limit"]["mode"] = "on_rate_limit"
    th = TokenBucketThrottler.from_cfg(cfg)
    assert th is not None and not th.active
    cfg["github"]["rate_limit"]["mode"] = "always"
    th = TokenBucketThrottler.from_cfg(cfg)
    assert th.active
    cfg["github"]["rate_limit"]["mode"] = "bogus"
    with pytest.raises(ConfigError):
        TokenBucketThrottler.from_cfg(cfg)
    cfg["github"]["rate_limit"]["mode"] = "always"
    assert th.bucket_for("/search/code").rate == cfg["github"]["rate_limit"]["search"]["rate_per_second"]
    assert th.bucket_for("/repos/x").capacity == cfg["github"]["rate_limit"]["default"]["burst"]


def test_client_requests_pass_through_the_buckets(cfg, monkeypatch):
    t = FakeTime()
    cfg["github"]["rate_limit"].update(mode="always", search={"rate_per_second": 0.5, "burst": 1})
    monkeypatch.setattr("pipeline.common.token_bucket.time.sleep", t.sleep)
    monkeypatch.setattr("pipeline.common.token_bucket.time.monotonic", t.clock)
    gh = GitHubClient(cfg, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})), token="x")
    for b in (gh._gh.config.throttler.default, *gh._gh.config.throttler.by_prefix.values()):
        b._clock, b._sleep, b._last = t.clock, t.sleep, t.now
    gh.get("search/code", {"q": "a"})
    gh.get("search/code", {"q": "b"})  # burst of 1 -> must wait 2s (0.5 req/s)
    assert t.sleeps == [pytest.approx(2.0)]
    gh.get("repos/a/b")
    assert len(t.sleeps) == 1  # core bucket has plenty of burst


def test_inactive_throttler_never_waits():
    t = FakeTime()
    th = TokenBucketThrottler(bucket(0.1, 1, t), active=False)
    req = httpx.Request("GET", "https://api.github.com/repos/a/b")
    for _ in range(5):
        with th.acquire(req):
            pass
    assert t.sleeps == []


def test_engage_drains_buckets_and_starts_pacing():
    t = FakeTime()
    th = TokenBucketThrottler(bucket(1.0, 5, t), active=False)
    req = httpx.Request("GET", "https://api.github.com/repos/a/b")
    th.engage("test")
    with th.acquire(req):
        pass
    assert t.sleeps == [pytest.approx(1.0)]  # drained: no fresh burst after the limit was hit
    th.engage("again")  # idempotent
    assert th.default._tokens == 0.0


def test_rate_limit_response_switches_pacing_on(cfg, monkeypatch):
    slept = []
    monkeypatch.setattr("githubkit.core.time.sleep", slept.append)
    cfg["github"]["rate_limit"]["mode"] = "on_rate_limit"
    calls = []

    def handler(req):
        calls.append(req)
        if len(calls) == 1:
            return httpx.Response(403, json={"message": "API rate limit exceeded for user ID 1."},
                                  headers={"x-ratelimit-remaining": "0", "retry-after": "2"})
        return httpx.Response(200, json={"ok": 1})

    gh = GitHubClient(cfg, transport=httpx.MockTransport(handler), token="x")
    th = gh._gh.config.throttler
    assert not th.active
    assert gh.get("repos/a/b")["data"] == {"ok": 1}  # SDK retried after the rate-limit response
    assert len(calls) == 2 and th.active
    assert slept == [2.0]  # the SDK honoured the server's wait before retrying
