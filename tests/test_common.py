import json

import httpx
import pytest

from pipeline.common import ApiError, Checkpoint, GitHubClient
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


def _gh(cfg, handler, token="ghp_" + "A1b2C3d4" * 5):
    return GitHubClient(cfg, transport=httpx.MockTransport(handler), token=token)


def test_cache_key_depends_on_url_and_params():
    assert cache_key("GET", "u", {"a": 1}) == cache_key("GET", "u", {"a": 1})
    assert cache_key("GET", "u", {"a": 1}) != cache_key("GET", "u", {"a": 2})
    assert cache_key("GET", "u", {"a": 1}) != cache_key("GET", "v", {"a": 1})


def test_get_sends_token_and_never_logs_it(cfg):
    token = "ghp_" + "A1b2C3d4" * 5
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"ok": 1})

    gh = _gh(cfg, handler, token)
    assert gh.get("repos/a/b")["data"] == {"ok": 1}
    assert seen[0].headers["authorization"].endswith(token)

    import logging
    rec = logging.LogRecord("t", logging.INFO, "", 0, f"header Authorization: Bearer {token} and {token}", (), None)
    RedactingFilter().filter(rec)
    assert token not in rec.getMessage()


def test_no_token_means_no_auth_header(cfg, no_token):
    seen = []
    gh = GitHubClient(cfg, transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json={})))
    gh.get("x")
    assert not gh.has_token and "authorization" not in seen[0].headers


def test_deterministic_client_error_returns_no_data_other_errors_raise(cfg):
    gh = _gh(cfg, lambda r: httpx.Response(404, json={"message": "nf"}))
    assert gh.get("x") == {"status": 404, "data": None, "link": None}
    gh = _gh(cfg, lambda r: httpx.Response(401, json={"message": "Requires authentication"}))
    with pytest.raises(ApiError) as ei:
        gh.get("x")
    assert ei.value.status == 401


def test_raw_text_accept_header(cfg):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, text="[package]")

    gh = _gh(cfg, handler)
    res = gh.get("repos/a/b/contents/Cargo.toml", accept="application/vnd.github.raw+json", as_text=True)
    assert res["data"] == "[package]" and seen[0].headers["accept"] == "application/vnd.github.raw+json"


def test_graphql_partial_errors_are_not_fatal(cfg):
    body = {"data": {"r0": None}, "errors": [{"type": "NOT_FOUND"}]}
    gh = _gh(cfg, lambda r: httpx.Response(200, json=body))
    assert gh.graphql("query {}")["data"] == {"r0": None}
    gh = _gh(cfg, lambda r: httpx.Response(200, json={"errors": [{"message": "bad"}]}))
    with pytest.raises(ApiError):
        gh.graphql("query {}")


def test_parse_next_link():
    h = '<https://api/x?page=2>; rel="next", <https://api/x?page=9>; rel="last"'
    assert parse_next_link(h) == "https://api/x?page=2"
    assert parse_next_link('<https://api/x?page=9>; rel="last"') is None


def test_paginate_follows_links(cfg):
    pages = {
        "/p1": httpx.Response(200, json=[1, 2], headers={"Link": '<https://api.github.com/p2>; rel="next"'}),
        "/p2": httpx.Response(200, json=[3]),
    }
    gh = _gh(cfg, lambda r: pages[r.url.path])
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


def test_stage1_fails_fast_without_token_for_code_search(cfg, no_token):
    from pipeline import discovery
    from pipeline.common import ConfigError, GitHubClient

    gh = GitHubClient(cfg)
    with pytest.raises(ConfigError, match="GITHUB_TOKEN"):
        discovery.discover_all(cfg, gh, None)


def test_http_cache_revalidates_with_etag_and_serves_304_from_disk(cfg):
    seen = []

    def handler(req):
        seen.append(dict(req.headers))  # copy: hishel mutates the request object after a 304
        if req.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304, headers={"etag": '"v1"'})
        return httpx.Response(200, json={"n": 1}, headers={"etag": '"v1"'})

    assert _gh(cfg, handler).get("repos/a/b")["data"] == {"n": 1}
    assert "if-none-match" not in seen[0]
    # a brand-new client (a later run) reuses the on-disk cache: conditional request, body served from the cache
    second = _gh(cfg, handler).get("repos/a/b")
    assert second["status"] == 200 and second["data"] == {"n": 1}
    assert seen[1]["if-none-match"] == '"v1"'


def test_http_cache_can_be_disabled(cfg):
    cfg["github"]["http_cache"]["enabled"] = False
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={}, headers={"etag": '"v1"'})

    gh = _gh(cfg, handler)
    gh.get("x"); gh.get("x")
    assert all("if-none-match" not in r.headers for r in seen)
