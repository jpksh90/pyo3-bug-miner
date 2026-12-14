import json

import requests

from pipeline.common import Checkpoint, DiskCache, GitHubClient
from pipeline.common.cache import cache_key
from pipeline.common.github import parse_next_link
from pipeline.common.jsonl import append_jsonl, read_jsonl
from pipeline.common.log import RedactingFilter
from pipeline.common.text import KeywordMatcher


class Resp:
    def __init__(self, status=200, data=None, headers=None, text=None):
        self.status_code = status
        self._data = data
        self.headers = headers or {}
        self.text = text if text is not None else json.dumps(data)

    def json(self):
        return self._data


class SeqSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls.append((method, url, params, headers))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def make(cfg, session, tmp_path, clock=lambda: 1000.0):
    sleeps = []
    gh = GitHubClient(cfg, cache=DiskCache(tmp_path / "c"), session=session, sleep=sleeps.append, clock=clock)
    return gh, sleeps


def test_cache_key_depends_on_url_and_params():
    assert cache_key("GET", "u", {"a": 1}) == cache_key("GET", "u", {"a": 1})
    assert cache_key("GET", "u", {"a": 1}) != cache_key("GET", "u", {"a": 2})
    assert cache_key("GET", "u", {"a": 1}) != cache_key("GET", "v", {"a": 1})


def test_cache_hit_avoids_second_request(cfg, tmp_path):
    s = SeqSession([Resp(200, {"x": 1})])
    gh, _ = make(cfg, s, tmp_path)
    assert gh.get("repos/a/b")["data"] == {"x": 1}
    assert gh.get("repos/a/b")["data"] == {"x": 1}
    assert len(s.calls) == 1 and gh.stats["cache_hits"] == 1


def test_secondary_rate_limit_retry_after(cfg, tmp_path):
    s = SeqSession([Resp(403, {"message": "You have exceeded a secondary rate limit"}, {"Retry-After": "3"}), Resp(200, {"ok": True})])
    gh, sleeps = make(cfg, s, tmp_path)
    assert gh.get("x")["data"] == {"ok": True}
    assert sleeps == [4.0]


def test_primary_rate_limit_waits_until_reset(cfg, tmp_path):
    hdr = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1010"}
    s = SeqSession([Resp(403, {"message": "API rate limit exceeded"}, hdr), Resp(200, {"ok": 1})])
    gh, sleeps = make(cfg, s, tmp_path)
    assert gh.get("x")["status"] == 200
    assert sleeps == [11.0]


def test_proactive_pause_when_quota_low(cfg, tmp_path):
    s = SeqSession([Resp(200, {"a": 1}, {"X-RateLimit-Remaining": "2", "X-RateLimit-Reset": "1005"})])
    gh, sleeps = make(cfg, s, tmp_path)
    gh.get("x")
    assert sleeps == [6.0]


def test_server_error_exponential_backoff_and_network_error(cfg, tmp_path):
    s = SeqSession([Resp(502, {}), requests.ConnectionError("boom"), Resp(200, {"ok": 1})])
    gh, sleeps = make(cfg, s, tmp_path)
    assert gh.get("x")["status"] == 200
    assert sleeps == [2.0, 4.0]


def test_token_sent_but_never_cached_or_logged(cfg, tmp_path, monkeypatch):
    token = "ghp_" + "A1b2C3d4" * 5
    monkeypatch.setenv("GITHUB_TOKEN", token)
    s = SeqSession([Resp(200, {"ok": 1})])
    gh, _ = make(cfg, s, tmp_path)
    gh.get("x")
    assert s.calls[0][3]["Authorization"] == f"Bearer {token}"
    assert all(token not in p.read_text() for p in (tmp_path / "c").rglob("*.json"))

    import logging
    rec = logging.LogRecord("t", logging.INFO, "", 0, f"header Authorization: Bearer {token} and {token}", (), None)
    RedactingFilter().filter(rec)
    assert token not in rec.getMessage()


def test_parse_next_link():
    h = '<https://api/x?page=2>; rel="next", <https://api/x?page=9>; rel="last"'
    assert parse_next_link(h) == "https://api/x?page=2"
    assert parse_next_link('<https://api/x?page=9>; rel="last"') is None


def test_paginate_follows_links(cfg, tmp_path):
    s = SeqSession([Resp(200, [1, 2], {"Link": '<https://api.github.com/p2>; rel="next"'}), Resp(200, [3])])
    gh, _ = make(cfg, s, tmp_path)
    assert list(gh.paginate("p1")) == [1, 2, 3]


def test_checkpoint_resume_and_reset(tmp_path):
    p = tmp_path / "ck.json"
    ck = Checkpoint(p)
    ck.mark_done("a")
    assert Checkpoint(p, resume=True).is_done("a")
    assert not Checkpoint(p, resume=False).is_done("a")


def test_jsonl_ignores_truncated_line(tmp_path):
    p = tmp_path / "x.jsonl"
    append_jsonl(p, [{"a": 1}])
    with p.open("a") as fh:
        fh.write('{"a": ')
    assert read_jsonl(p) == [{"a": 1}]


def test_keyword_matching_boundaries(cfg):
    m = KeywordMatcher.from_cfg(cfg, ["send", "Python<'py>", "Py<T>", "GIL", "unsafe"])
    assert m.matches("It must be Send") == ["send"]
    assert m.matches("sender and resend") == []
    assert m.matches("fn f(py: Python<'py>)") == ["Python<'py>"]
    assert m.matches("holding the gil") == ["GIL"]
    assert m.matches("Py<T> leaks") == ["Py<T>"]
