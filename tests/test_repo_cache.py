import json
from pathlib import Path

import pytest

from pipeline import provenance, stage1_repos, stage2_mine
from tests.transport import transport_for
from pipeline.common import DiskCache, GitHubClient, HttpClient, RepoCache
from pipeline.common.jsonl import read_jsonl
from tests.test_e2e_offline import FakeWorld, ensure_fastlib


class Recorder(FakeWorld):
    def __init__(self, shas):
        super().__init__(shas)
        self.urls = []

    def request(self, method, url, **kw):
        self.urls.append(url)
        return super().request(method, url, **kw)

    def repo_calls(self):  # per-repository traffic: GraphQL metadata and anything under /repos/
        return [u for u in self.urls if u.endswith("/graphql") or "/repos/" in u]


def stages12(cfg, resume=False, **kw):
    """Run stages 1+2 with a fresh raw HTTP cache so only the repo cache can avoid network calls."""
    raw = Path(cfg["paths"]["raw_dir"]) / f"r{len(list(Path(cfg['paths']['raw_dir']).glob('r*'))) if Path(cfg['paths']['raw_dir']).exists() else 0}"
    world = Recorder(ensure_fastlib(cfg))
    gh = GitHubClient(cfg, transport=transport_for(world))
    crates = HttpClient(cfg["crates_io"]["api_url"], cache=DiskCache(raw / "crates"), session=world)
    s1 = stage1_repos.run(cfg, resume, gh=gh, crates=crates, **kw)
    s2 = stage2_mine.run(cfg, resume, gh=gh, **kw)
    return s1, s2, world


def test_second_run_makes_zero_per_repo_calls(cfg):
    s1, s2, w1 = stages12(cfg)
    assert (s1["cache_hits"], s1["fresh_fetches"]) == (0, 3) and (s2["cache_hits"], s2["fresh_fetches"]) == (0, 1)
    assert w1.repo_calls()
    cands = read_jsonl(Path(cfg["paths"]["interim_dir"]) / "candidates.jsonl")
    s1b, s2b, w2 = stages12(cfg)
    assert (s1b["cache_hits"], s1b["fresh_fetches"]) == (3, 0) and (s2b["cache_hits"], s2b["fresh_fetches"]) == (1, 0)
    assert w2.repo_calls() == []
    assert (s1b["repos_included"], s1b["repos_excluded"], s2b["candidates"]) == (1, 2, 4)
    assert read_jsonl(Path(cfg["paths"]["interim_dir"]) / "candidates.jsonl") == cands
    excl = {r["full_name"]: r["reason"] for r in read_jsonl(Path(cfg["paths"]["interim_dir"]) / "repos_excluded.jsonl")}
    assert len(excl) == 2 and all(excl.values())  # exclusion reasons survive caching


def test_refresh_flags(cfg):
    stages12(cfg)
    s1, s2, w = stages12(cfg, refresh=True)
    assert s1["cache_hits"] == 0 and s1["fresh_fetches"] == 3 and s2["fresh_fetches"] == 1 and w.repo_calls()
    s1, s2, w = stages12(cfg, refresh_repos=("Alice/FastLib",))
    assert (s1["cache_hits"], s1["fresh_fetches"]) == (2, 1) and (s2["cache_hits"], s2["fresh_fetches"]) == (0, 1)
    assert all("alice/fastlib" in u.lower() or u.endswith("/graphql") for u in w.repo_calls())


def test_relevant_config_change_invalidates_but_discovery_change_does_not(cfg):
    stages12(cfg)
    cfg["stage1"]["discovery"]["code_search"]["max_pages"] += 1
    cfg["stage1"]["max_repos"] = 10
    s1, _, _ = stages12(cfg)
    assert s1["cache_hits"] == 3
    cfg["stage1"]["min_stars"] += 1
    s1, s2, _ = stages12(cfg)
    assert s1["cache_hits"] == 0 and s2["cache_hits"] == 1  # stage 2 depends on stage 2 config only
    cfg["stage2"]["keywords"] = cfg["stage2"]["keywords"] + ["newkeyword"]
    _, s2, w = stages12(cfg)
    assert s2["cache_hits"] == 0


def test_ttl_expiry_and_never_expire(cfg):
    stages12(cfg)
    path = Path(cfg["cache"]["path"])
    rows = read_jsonl(path)
    for r in rows:
        r["cached_at"] = "2000-01-01T00:00:00Z"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert RepoCache(cfg).get("stage1", "alice/fastlib") is not None  # ttl_days null: never expires
    cfg["cache"]["ttl_days"] = 30
    assert RepoCache(cfg).get("stage1", "alice/fastlib") is None
    cfg["cache"]["ttl_days"] = 100000
    assert RepoCache(cfg).get("stage1", "alice/fastlib") is not None


def test_disabled_cache_writes_nothing_and_refetches(cfg):
    cfg["cache"]["enabled"] = False
    stages12(cfg)
    assert not Path(cfg["cache"]["path"]).exists()
    s1, _, w = stages12(cfg)
    assert s1["cache_hits"] == 0 and w.repo_calls()


def test_transient_api_errors_are_not_cached(cfg, monkeypatch):
    from pipeline.common import ApiError

    def boom(*a, **k):
        raise ApiError(502, "x")

    monkeypatch.setattr(stage1_repos, "inspect_repo", boom)
    s1, _, _ = stages12(cfg)
    assert s1["repos_included"] == 0
    assert RepoCache(cfg).get("stage1", "alice/fastlib") is None


def test_provenance_records_hits_and_fresh(cfg):
    stages12(cfg)
    stages12(cfg)
    from pipeline.provenance import write

    prov = json.loads(write(cfg).read_text())
    assert prov["repo_cache"]["per_stage"]["stage1"]["cache_hits"] == 3
    assert prov["repo_cache"]["per_stage"]["stage2"]["fresh_fetches"] == 0
    assert prov["repo_cache"]["ttl_days"] is None


def test_invalid_cache_config_rejected(cfg):
    from pipeline.common.config import validate_config

    cfg["cache"]["ttl_days"] = "soon"
    cfg["cache"].pop("path")
    errs = validate_config(cfg)
    assert any(e.startswith("cache.ttl_days") for e in errs) and "missing required key cache.path" in errs
