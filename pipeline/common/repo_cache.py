"""Persistent per-repository cache: a repo already evaluated (stage 1) or mined (stage 2) is not fetched again.

Append-only JSONL, last entry per (stage, repo) wins. Each entry stores a hash of the config values that affect
that stage's decision; an entry is ignored when the hash differs, when it is older than cache.ttl_days, or when the
repo is named in --refresh-repo / --refresh is given.
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from .jsonl import append_jsonl, read_jsonl
from .text import utcnow_iso

STAGE_CONFIG_KEYS: dict[str, list[str]] = {  # config paths whose values influence each stage's per-repo result
    "stage1": ["stage1", "matching", "github.endpoints", "github.raw_accept_header"],
    "aliases": ["aliases", "matching", "github.endpoints", "git.diff", "github.raw_accept_header", "stage1.rust_extensions"],
    "stage2": ["stage2", "aliases", "matching", "github.endpoints", "git.diff", "git.status_names", "stage1.python_extensions", "stage1.rust_extensions"],
}
STAGE_CONFIG_EXCLUDE: dict[str, list[str]] = {"stage1": ["stage1.discovery.code_search", "stage1.discovery.repo_search",
                                                         "stage1.discovery.crates_io", "stage1.discovery.extra_repos",
                                                         "stage1.max_repos"]}


def _get(cfg: dict[str, Any], dotted: str) -> Any:
    cur: Any = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def config_hash(cfg: dict[str, Any], stage: str) -> str:
    import copy

    sub: dict[str, Any] = {}
    for path in STAGE_CONFIG_KEYS[stage]:
        sub[path] = copy.deepcopy(_get(cfg, path))
    for path in STAGE_CONFIG_EXCLUDE.get(stage, []):
        head, _, tail = path.rpartition(".")
        parent = sub.get(head.split(".")[0])
        cur = parent
        for part in head.split(".")[1:]:
            cur = cur.get(part) if isinstance(cur, dict) else None
        if isinstance(cur, dict):
            cur.pop(tail, None)
    blob = json.dumps(sub, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


class RepoCache:
    def __init__(self, cfg: dict[str, Any], refresh: bool = False, refresh_repos: Iterable[str] = ()):
        c = cfg["cache"]
        self.cfg = cfg
        self.enabled = bool(c["enabled"])
        self.path = Path(c["path"])
        self.ttl_days = c["ttl_days"]
        self.refresh = refresh
        self.refresh_repos = {r.lower() for r in refresh_repos}
        self._lock = threading.RLock()  # stage 2 workers read and write the cache concurrently
        self.hits: dict[str, int] = {}
        self.fresh: dict[str, int] = {}
        self._hash = {s: config_hash(cfg, s) for s in STAGE_CONFIG_KEYS}
        self._entries: dict[tuple[str, str], dict[str, Any]] = {}
        if self.enabled:
            for e in read_jsonl(self.path):
                self._entries[(e["stage"], e["repo"])] = e

    def _valid(self, stage: str, repo: str, e: dict[str, Any]) -> bool:
        if self.refresh or repo in self.refresh_repos or e.get("config_hash") != self._hash[stage]:
            return False
        if self.ttl_days is not None:
            age = datetime.now(timezone.utc) - datetime.strptime(e["cached_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            if age > timedelta(days=self.ttl_days):
                return False
        return True

    def get(self, stage: str, full_name: str) -> dict[str, Any] | None:
        repo = full_name.lower()
        with self._lock:
            e = self._entries.get((stage, repo)) if self.enabled else None
            if e is not None and self._valid(stage, repo, e):
                self.hits[stage] = self.hits.get(stage, 0) + 1
                return e["data"]
        return None

    def put(self, stage: str, full_name: str, data: dict[str, Any]) -> None:
        with self._lock:
            self.fresh[stage] = self.fresh.get(stage, 0) + 1
            if not self.enabled:
                return
            e = {"stage": stage, "repo": full_name.lower(), "config_hash": self._hash[stage], "cached_at": utcnow_iso(), "data": data}
            append_jsonl(self.path, [e])
            self._entries[(stage, e["repo"])] = e

    def stats(self, stage: str) -> dict[str, int]:
        return {"cache_hits": self.hits.get(stage, 0), "fresh_fetches": self.fresh.get(stage, 0)}

    def write_stats(self, stage: str, interim: Path) -> None:
        p = interim / "cache_stats.json"
        cur = json.loads(p.read_text()) if p.exists() else {}
        cur[stage] = {**self.stats(stage), "enabled": self.enabled}
        p.write_text(json.dumps(cur, indent=2, sort_keys=True))
