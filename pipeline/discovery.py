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
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from . import schema
from .common import ApiError, ConfigError, GitHubClient, HttpClient, endpoint, fmt, get_logger, rx

log = get_logger()

Found = dict[str, dict[str, Any]]


def repo_from_url(cfg: dict[str, Any], url: str | None) -> str | None:
    if not url:
        return None
    m = rx(cfg["stage1"]["discovery"]["github_url_regex"]).search(url.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _add(out: Found, full: str, src: dict[str, Any]) -> None:
    ent = out.setdefault(full, {"full_name": full, "sources": []})
    if src not in ent["sources"]:
        ent["sources"].append(src)


def enabled(cfg: dict[str, Any], name: str) -> bool:
    return bool(cfg["stage1"]["discovery"][name]["enabled"])


def _dcfg(cfg: dict[str, Any], name: str) -> dict[str, Any]:
    return cfg["stage1"]["discovery"][name]


# ---------------------------------------------------------------------------- crates.io
def discover_crates_io(cfg: dict[str, Any], crates: HttpClient) -> Found:
    c = cfg["crates_io"]
    found: dict[str, dict[str, Any]] = {}
    page = 1
    while True:
        res = crates.get(endpoint(cfg, "crates_io", "reverse_dependencies", crate=c["crate"]), {"page": page, "per_page": c["per_page"]})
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
        res = crates.get(endpoint(cfg, "crates_io", "crate", crate=name))
        full = repo_from_url(cfg, ((res["data"] or {}).get("crate") or {}).get("repository"))
        if full:
            _add(out, full, {"source": schema.SRC_CRATES_IO, "crate": name, "pyo3_req": info["pyo3_req"]})
    return out


# ---------------------------------------------------------------------------- code search
def discover_code_search(cfg: dict[str, Any], gh: GitHubClient) -> Found:
    d = _dcfg(cfg, "code_search")
    queries = list(d["cargo_queries"]) + list(d["pyproject_queries"])
    buckets = list(d["size_buckets"] or [None])  # size shards get past the 1000-result cap
    out: Found = {}
    for q in queries:
        for b in buckets:
            full_q = f"{q} {fmt(d['size_qualifier'], bucket=b)}" if b else q
            try:
                for item in gh.paginate(endpoint(cfg, "github", "search_code"), {"q": full_q}, max_pages=d["max_pages"], list_key="items"):
                    name = (item.get("repository") or {}).get("full_name")
                    if name:
                        _add(out, name, {"source": schema.SRC_CODE_SEARCH, "query": q})
            except ApiError as exc:
                if exc.status == 401:  # bad/expired token: every remaining query would fail the same way
                    raise ConfigError(f"GitHub rejected the token for code search (HTTP 401); check ${cfg['github']['token_env']}") from exc
                log.warning("code search failed for %r: %s", full_q, exc)
    return out


# ---------------------------------------------------------------------------- repository search
def _search_total(cfg: dict[str, Any], gh: GitHubClient, q: str) -> int | None:
    res = gh.get(endpoint(cfg, "github", "search_repositories"), {"q": q, "per_page": 1})
    if res["status"] >= 400 or not res["data"]:
        return None
    return int(res["data"].get("total_count", 0))


def _fetch_repos(cfg: dict[str, Any], gh: GitHubClient, q: str, out: Found, label: str) -> None:
    cap = cfg["github"]["search_result_cap"]
    sort = _dcfg(cfg, "repo_search")["sort"]
    for item in gh.paginate(endpoint(cfg, "github", "search_repositories"), {"q": q, "sort": sort},
                            max_pages=cap // gh.per_page, list_key="items"):
        if item.get("full_name"):
            _add(out, item["full_name"], {"source": schema.SRC_REPO_SEARCH, "query": label})


def _shard(cfg: dict[str, Any], gh: GitHubClient, base: str, label: str, s_lo: int, s_hi: int, d_lo: date, d_hi: date,
           out: Found) -> None:
    """Recursively split (stars, created) ranges until each shard stays within the search result cap."""
    quals = _dcfg(cfg, "repo_search")["qualifiers"]
    cap = cfg["github"]["search_result_cap"]
    q = " ".join([base, fmt(quals["stars_range"], lo=s_lo, hi=s_hi),
                  fmt(quals["created_range"], lo=d_lo.isoformat(), hi=d_hi.isoformat())])
    total = _search_total(cfg, gh, q)
    if not total:
        return
    if total <= cap:
        _fetch_repos(cfg, gh, q, out, label)
    elif s_lo < s_hi:
        mid = min(max(int(math.sqrt(max(s_lo, 1) * s_hi)), s_lo), s_hi - 1)
        _shard(cfg, gh, base, label, s_lo, mid, d_lo, d_hi, out)
        _shard(cfg, gh, base, label, mid + 1, s_hi, d_lo, d_hi, out)
    elif d_lo < d_hi:
        mid_d = d_lo + (d_hi - d_lo) // 2
        _shard(cfg, gh, base, label, s_lo, s_hi, d_lo, mid_d, out)
        _shard(cfg, gh, base, label, s_lo, s_hi, mid_d + timedelta(days=1), d_hi, out)
    else:
        log.warning("shard %r still has %d results (> cap %d); taking the first %d", q, total, cap, cap)
        _fetch_repos(cfg, gh, q, out, label)


def discover_repo_search(cfg: dict[str, Any], gh: GitHubClient, today: date | None = None) -> Found:
    d, s1 = _dcfg(cfg, "repo_search"), cfg["stage1"]
    out: Found = {}
    q = d["qualifiers"]
    quals = [fmt(q["pushed_after"], date=str(s1["last_commit_after"])[:10])]
    if s1["exclude_forks"]:
        quals.append(q["no_forks"])
    if s1["exclude_archived"]:
        quals.append(q["no_archived"])
    d_lo = date.fromisoformat(str(d["created_from"]))
    d_hi = today or date.today()
    for q in d["queries"]:
        try:
            _shard(cfg, gh, " ".join([q, *quals]), q, max(int(s1["min_stars"]), 0), int(d["max_stars"]), d_lo, d_hi, out)
        except ApiError as exc:
            log.warning("repository search failed for %r: %s", q, exc)
    return out


# ---------------------------------------------------------------------------- user-supplied list
def read_extra_repos(cfg: dict[str, Any], path: str | Path) -> list[str]:
    d = cfg["stage1"]["discovery"]
    names = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split(d["comment_prefix"], 1)[0].strip()
        if not line:
            continue
        name = repo_from_url(cfg, line) if d["github_host_marker"] in line else line
        if name and rx(d["full_name_regex"]).match(name):
            names.append(name)
        else:
            log.warning("extra_repos: ignoring unparsable line %r", line)
    return names


def discover_extra_repos(cfg: dict[str, Any]) -> Found:
    out: Found = {}
    for name in read_extra_repos(cfg, _dcfg(cfg, "extra_repos")["file"]):
        _add(out, name, {"source": schema.SRC_USER_LIST})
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
    if enabled(cfg, "code_search") and not getattr(gh, "has_token", True):
        env = cfg["github"]["token_env"]
        raise ConfigError(f"stage1: code search requires an authenticated GitHub token but ${env} is not set. "
                          f"Export {env}, or set stage1.discovery.code_search.enabled to false.")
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
