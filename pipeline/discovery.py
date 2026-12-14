"""Stage 1 discovery sources. Each returns {full_name: {"full_name", "sources": [{"source": ..., ...}]}}.

Sources (individually toggled in config.yaml, stage1.discovery.*):
  crates_io    reverse dependencies of the pyo3 crate (published crates only)
  code_search  GitHub code search over Cargo.toml / pyproject.toml / setup.py (finds unpublished repos too)
  repo_search  GitHub repository search by topic/language, sharded by star range and creation date to get
               past the 1000-results-per-query cap
  extra_repos  a user-supplied file of owner/name lines
Candidates are only *leads*: stage 1 verifies each one against the repository's actual Cargo.toml files.
"""
from __future__ import annotations

import math
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .common import ApiError, GitHubClient, HttpClient, get_logger

log = get_logger()

GH_URL_RE = re.compile(r"github\.com[/:]([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+?)(?:\.git)?(?:[/#?].*)?$")
FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$")
SEARCH_CAP = 1000

Found = dict[str, dict[str, Any]]


def repo_from_url(url: str | None) -> str | None:
    if not url:
        return None
    m = GH_URL_RE.search(url.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _add(out: Found, full: str, src: dict[str, Any]) -> None:
    ent = out.setdefault(full, {"full_name": full, "sources": []})
    if src not in ent["sources"]:
        ent["sources"].append(src)


def enabled(cfg: dict[str, Any], name: str) -> bool:
    return bool(((cfg["stage1"].get("discovery") or {}).get(name) or {}).get("enabled", False))


def _dcfg(cfg: dict[str, Any], name: str) -> dict[str, Any]:
    return (cfg["stage1"].get("discovery") or {}).get(name) or {}


# ---------------------------------------------------------------------------- crates.io
def discover_crates_io(cfg: dict[str, Any], crates: HttpClient) -> Found:
    c = cfg["crates_io"]
    found: dict[str, dict[str, Any]] = {}
    page = 1
    while True:
        res = crates.get(f"crates/{c['crate']}/reverse_dependencies", {"page": page, "per_page": c["per_page"]})
        data = res["data"] or {}
        deps = data.get("dependencies", [])
        versions = {v["id"]: v for v in data.get("versions", [])}
        if not deps:
            break
        for d in deps:
            name = versions.get(d.get("version_id"), {}).get("crate")
            if name and name not in found:
                found[name] = {"crate": name, "pyo3_req": d.get("req")}
        if page * c["per_page"] >= (data.get("meta") or {}).get("total", 0):
            break
        page += 1
    out: Found = {}
    for name, info in found.items():
        res = crates.get(f"crates/{name}")
        full = repo_from_url(((res["data"] or {}).get("crate") or {}).get("repository"))
        if full:
            _add(out, full, {"source": "crates.io", "crate": name, "pyo3_req": info["pyo3_req"]})
    return out


# ---------------------------------------------------------------------------- code search
def discover_code_search(cfg: dict[str, Any], gh: GitHubClient) -> Found:
    d = _dcfg(cfg, "code_search")
    queries = list(d.get("cargo_queries", [])) + list(d.get("pyproject_queries", []))
    buckets = list(d.get("size_buckets") or [None])  # size shards get past the 1000-result cap
    out: Found = {}
    for q in queries:
        for b in buckets:
            full_q = f"{q} size:{b}" if b else q
            try:
                for item in gh.paginate("search/code", {"q": full_q}, max_pages=d.get("max_pages", 10), list_key="items"):
                    name = (item.get("repository") or {}).get("full_name")
                    if name:
                        _add(out, name, {"source": "code_search", "query": q})
            except ApiError as exc:
                log.warning("code search failed for %r: %s", full_q, exc)
    return out


# ---------------------------------------------------------------------------- repository search
def _search_total(gh: GitHubClient, q: str) -> int | None:
    res = gh.get("search/repositories", {"q": q, "per_page": 1})
    if res["status"] >= 400 or not res["data"]:
        return None
    return int(res["data"].get("total_count", 0))


def _fetch_repos(gh: GitHubClient, q: str, out: Found, label: str) -> None:
    for item in gh.paginate("search/repositories", {"q": q, "sort": "stars"}, max_pages=SEARCH_CAP // gh.per_page,
                            list_key="items"):
        if item.get("full_name"):
            _add(out, item["full_name"], {"source": "repo_search", "query": label})


def _shard(gh: GitHubClient, base: str, label: str, s_lo: int, s_hi: int, d_lo: date, d_hi: date, out: Found) -> None:
    """Recursively split (stars, created) ranges until each shard returns <= 1000 results."""
    q = f"{base} stars:{s_lo}..{s_hi} created:{d_lo.isoformat()}..{d_hi.isoformat()}"
    total = _search_total(gh, q)
    if not total:
        return
    if total <= SEARCH_CAP:
        _fetch_repos(gh, q, out, label)
    elif s_lo < s_hi:
        mid = min(max(int(math.sqrt(max(s_lo, 1) * s_hi)), s_lo), s_hi - 1)
        _shard(gh, base, label, s_lo, mid, d_lo, d_hi, out)
        _shard(gh, base, label, mid + 1, s_hi, d_lo, d_hi, out)
    elif d_lo < d_hi:
        mid_d = d_lo + (d_hi - d_lo) // 2
        _shard(gh, base, label, s_lo, s_hi, d_lo, mid_d, out)
        _shard(gh, base, label, s_lo, s_hi, mid_d + timedelta(days=1), d_hi, out)
    else:
        log.warning("shard %r still has %d results (>1000); taking the first 1000", q, total)
        _fetch_repos(gh, q, out, label)


def discover_repo_search(cfg: dict[str, Any], gh: GitHubClient, today: date | None = None) -> Found:
    d, s1 = _dcfg(cfg, "repo_search"), cfg["stage1"]
    out: Found = {}
    quals = [f"pushed:>{str(s1['last_commit_after'])[:10]}"]
    if s1.get("exclude_forks"):
        quals.append("fork:false")
    if s1.get("exclude_archived"):
        quals.append("archived:false")
    d_lo = date.fromisoformat(str(d.get("created_from", "2008-01-01")))
    d_hi = today or date.today()
    for q in d.get("queries", []):
        try:
            _shard(gh, " ".join([q, *quals]), q, max(int(s1["min_stars"]), 0), int(d.get("max_stars", 1_000_000)), d_lo, d_hi, out)
        except ApiError as exc:
            log.warning("repository search failed for %r: %s", q, exc)
    return out


# ---------------------------------------------------------------------------- user-supplied list
def read_extra_repos(path: str | Path) -> list[str]:
    names = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name = repo_from_url(line) if "github.com" in line else line
        if name and FULL_NAME_RE.match(name):
            names.append(name)
        else:
            log.warning("extra_repos: ignoring unparsable line %r", line)
    return names


def discover_extra_repos(cfg: dict[str, Any]) -> Found:
    out: Found = {}
    for name in read_extra_repos(_dcfg(cfg, "extra_repos")["file"]):
        _add(out, name, {"source": "user_list"})
    return out


# ---------------------------------------------------------------------------- merge
def merge_candidates(*sets: Found) -> list[dict[str, Any]]:
    merged: Found = {}
    for s in sets:
        for k, v in s.items():
            ent = merged.setdefault(k.lower(), {"full_name": v["full_name"], "sources": []})
            for src in v["sources"]:
                if src not in ent["sources"]:
                    ent["sources"].append(src)
    return [merged[k] for k in sorted(merged)]


def discover_all(cfg: dict[str, Any], gh: GitHubClient, crates: HttpClient) -> list[dict[str, Any]]:
    sets: list[Found] = []
    for name, fn in (("crates_io", lambda: discover_crates_io(cfg, crates)),
                     ("code_search", lambda: discover_code_search(cfg, gh)),
                     ("repo_search", lambda: discover_repo_search(cfg, gh)),
                     ("extra_repos", lambda: discover_extra_repos(cfg))):
        if enabled(cfg, name):
            found = fn()
            log.info("stage1: source %s found %d repositories", name, len(found))
            sets.append(found)
        else:
            log.info("stage1: source %s disabled", name)
    return merge_candidates(*sets)
