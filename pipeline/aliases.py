"""Alias-aware PyO3 matching.

Two engines (`aliases.engine`): `tree_sitter` (AST, scoped; see aliases_ast.py) and `regex` (definition patterns), with the
regex engine as the logged fallback for unparsable files or a missing grammar.

PyO3 types often hide behind local names (`type Handle = Py<PyDict>;`, `use pyo3::Bound as B;`, newtypes). This module
scans a repository's Rust sources for such definitions, resolves them (transitively, up to aliases.max_depth, cycles never
resolve) to the canonical PyO3 names configured in `aliases.canonical`, and exposes an `AliasIndex` that expands keyword
and file-marker matching to the alias names. Every pattern and limit comes from the `aliases` section of config.yaml.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from .aliases_ast import AstAliasGraph, AstUnavailable
from .common import GitHubClient, endpoint, fmt, get_logger, rx

log = get_logger()


def _name_regex(cfg: dict[str, Any], names: Iterable[str]) -> re.Pattern[str] | None:
    names = sorted(set(names), key=lambda n: (-len(n), n))
    if not names:
        return None
    a = cfg["aliases"]
    pat = fmt(a["name_regex_template"], word=cfg["matching"]["word_char_class"], name="|".join(re.escape(n) for n in names))
    return rx(pat, 0 if a["case_sensitive"] else re.IGNORECASE)


def _canonical(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for e in cfg["aliases"]["canonical"]:
        for n in e["names"]:
            out[n] = {"keywords": list(e["keywords"]), "markers": list(e["markers"]), "builtin": e["builtin"]}
    return out


def strip_comments(cfg: dict[str, Any], source: str) -> str:
    for pat in cfg["aliases"]["comment_regexes"]:
        source = rx(pat, re.DOTALL).sub(" ", source)
    return source


def extract_definitions(cfg: dict[str, Any], source: str) -> list[tuple[str, str]]:
    """(alias, right-hand side) pairs for every configured definition pattern found in one Rust source."""
    a = cfg["aliases"]
    ignore = set(a["ignore_names"])
    source = strip_comments(cfg, source)
    out: list[tuple[str, str]] = []
    for d in a["definitions"]:
        pat = rx(d["regex"], re.MULTILINE)
        scopes = [m.group(0) for m in rx(d["scope_regex"], re.MULTILINE).finditer(source)] if d.get("scope_regex") else [source]
        for scope in scopes:
            for m in pat.finditer(scope):
                alias = m.group("alias")
                if alias not in ignore:
                    out.append((alias, m.group("rhs")))
    return out


def resolve(cfg: dict[str, Any], defs: list[tuple[str, str, str]]) -> dict[str, dict[str, Any]]:
    """Resolve (alias, rhs, defined_in) definitions to canonical keywords/markers.

    Returns {alias: {keywords, markers, depth, via, defined_in}}; `via` is the chain of names from the alias to a canonical name.
    """
    canon = _canonical(cfg)
    resolved: dict[str, dict[str, Any]] = {}
    pending = [d for d in defs if d[0] not in canon]
    for depth in range(1, cfg["aliases"]["max_depth"] + 1):
        known = {**{n: {"depth": 0} for n in canon}, **resolved}
        pat = _name_regex(cfg, known)
        if pat is None:
            break
        new: dict[str, dict[str, Any]] = {}
        for alias, rhs, path in pending:
            refs = sorted(set(pat.findall(rhs)))
            refs = [r for r in refs if r != alias]
            if not refs:
                continue
            kws: set[str] = set()
            mks: set[str] = set()
            for r in refs:
                src = canon.get(r) or resolved[r]
                kws.update(src["keywords"])
                mks.update(src["markers"])
            entry = new.setdefault(alias, {"keywords": set(), "markers": set(), "depth": depth, "via": refs, "defined_in": path})
            entry["keywords"] |= kws
            entry["markers"] |= mks
        if not new:
            break
        for alias, e in new.items():
            resolved[alias] = {**e, "keywords": sorted(e["keywords"]), "markers": sorted(e["markers"])}
        pending = [d for d in pending if d[0] not in resolved]
    return resolved


class AliasIndex:
    """Per-repository alias lookup used by stages 2 and 3 (an index with the feature disabled finds nothing)."""

    def __init__(self, cfg: dict[str, Any], alias_map: dict[str, dict[str, Any]] | None = None):
        a = cfg["aliases"]
        self.enabled = bool(a["enabled"])
        self.map: dict[str, dict[str, Any]] = {}
        self._pat: dict[str, re.Pattern[str] | None] = {"text": None, "diff": None}
        if not self.enabled:
            return
        for n, e in _canonical(cfg).items():
            if e["builtin"]:
                self.map[n] = {"keywords": e["keywords"], "markers": e["markers"], "depth": 0, "via": [n]}
        self.map.update(alias_map or {})
        ignore_text = set(a["text_ignore_names"])
        self._pat["text"] = _name_regex(cfg, [n for n in self.map if len(n) >= a["min_alias_length"] and n not in ignore_text]) \
            if a["apply_to"]["text"] else None
        self._pat["diff"] = _name_regex(cfg, self.map) if a["apply_to"]["diff"] else None

    def _found(self, text: str | None, kind: str) -> list[str]:
        pat = self._pat[kind]
        return sorted(set(pat.findall(text))) if pat and text else []

    def keyword_hits(self, text: str | None, kind: str = "text") -> dict[str, list[str]]:
        """{keyword: [alias names that stand for it and occur in text]}; kind is `text` or `diff`."""
        out: dict[str, list[str]] = {}
        for name in self._found(text, kind):
            for k in self.map[name]["keywords"]:
                out.setdefault(k, []).append(name)
        return out

    def marker_hits(self, text: str | None, markers: Iterable[str], kind: str = "diff") -> dict[str, list[str]]:
        """{marker: [alias names]} for configured markers that an alias occurring in text stands for."""
        wanted = set(markers)
        out: dict[str, list[str]] = {}
        for name in self._found(text, kind):
            for m in self.map[name]["markers"]:
                if m in wanted:
                    out.setdefault(m, []).append(name)
        return out


def merge_via(*items: dict[str, list[str]]) -> dict[str, list[str]]:
    out: dict[str, set[str]] = {}
    for d in items:
        for k, v in (d or {}).items():
            out.setdefault(k, set()).update(v)
    return {k: sorted(v) for k, v in sorted(out.items())}


def build_alias_map(cfg: dict[str, Any], sources: list[tuple[str, str]]) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Alias map and meta (engine used, file counts) for [(path, source)] Rust files, per `aliases.engine`.

    tree_sitter: AST graph; with `fallback_to_regex`, files that fail to parse cleanly (or all files when tree-sitter is
    unavailable) are also scanned with the regex engine, with a logged warning. AST results win on name conflicts.
    """
    a = cfg["aliases"]
    meta: dict[str, Any] = {"engine": a["engine"], "files_scanned": len(sources), "parse_error_files": 0, "regex_fallback_files": 0}
    graph = None
    if a["engine"] == "tree_sitter":
        try:
            graph = AstAliasGraph(cfg)
        except AstUnavailable as exc:
            if not a["fallback_to_regex"]:
                raise
            log.warning("tree-sitter unavailable (%s); falling back to the regex alias engine", exc)
            meta["engine"] = "regex"
    regex_files: list[tuple[str, str]] = []
    if graph is None:
        regex_files = sources
    else:
        for path, src in sources:
            try:
                clean = graph.add_file(path, src)
            except Exception as exc:  # defensive: a parser crash must not lose the repo
                log.warning("tree-sitter failed on %s (%s)", path, exc)
                clean = False
            if not clean:
                meta["parse_error_files"] += 1
                if a["fallback_to_regex"]:
                    log.warning("syntax errors in %s; also scanning it with the regex engine", path)
                    regex_files.append((path, src))
    amap: dict[str, dict[str, Any]] = {}
    if regex_files:
        meta["regex_fallback_files"] = len(regex_files)
        defs = [(al, rhs, path) for path, src in regex_files for al, rhs in extract_definitions(cfg, src)]
        amap = {n: {**e, "engine": "regex"} for n, e in resolve(cfg, defs).items()}
        if graph is not None:
            meta["engine"] = "tree_sitter+regex"
    if graph is not None:
        amap.update(graph.export())
    return amap, meta


def scan_repo(cfg: dict[str, Any], gh: GitHubClient, repo: dict[str, Any]) -> tuple[str, dict[str, dict[str, Any]], dict[str, Any]]:
    """Fetch the repo's Rust sources at aliases.ref and return (ref, alias map, meta). Raises ApiError on transient failures."""
    a = cfg["aliases"]
    name = repo["full_name"]
    ref = repo["commit_sha"] if a["ref"] == "commit_sha" else repo["default_branch"]
    tree = gh.get(endpoint(cfg, "github", "git_tree", repo=name, sha=ref), {"recursive": "1"})
    if tree["status"] >= 400 or not tree["data"]:
        return ref, {}, {"engine": a["engine"], "files_scanned": 0, "parse_error_files": 0, "regex_fallback_files": 0}
    exts = tuple(cfg["stage1"]["rust_extensions"])
    skip = [rx(p) for p in a["exclude_path_regexes"]]
    pyo3_dirs = [m.rsplit("/", 1)[0] + "/" for m in repo.get("pyo3_manifests", []) if "/" in m]
    files = [e for e in tree["data"].get("tree", [])
             if e.get("type") == "blob" and e["path"].endswith(exts) and (e.get("size") or 0) <= a["max_file_bytes"]
             and not any(p.search(e["path"]) for p in skip)]
    files.sort(key=lambda e: (not any(e["path"].startswith(d) for d in pyo3_dirs), e["path"]))
    sources: list[tuple[str, str]] = []
    for e in files[: a["max_rust_files"]]:
        raw = gh.get(endpoint(cfg, "github", "contents", repo=name, path=e["path"]), {"ref": ref},
                     accept=cfg["github"]["raw_accept_header"], as_text=True)
        if raw["status"] >= 400 or not raw["data"]:
            continue
        sources.append((e["path"], raw["data"]))
    amap, meta = build_alias_map(cfg, sources)
    return ref, amap, meta


def get_alias_map(cfg: dict[str, Any], gh: GitHubClient, rcache: Any,
                  repo: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """(alias map, meta) for a repo, served from the repo cache when the entry is for the same commit SHA."""
    if not cfg["aliases"]["enabled"]:
        return {}, {"engine": "disabled"}
    ref = repo["commit_sha"] if cfg["aliases"]["ref"] == "commit_sha" else repo["default_branch"]
    hit = rcache.get("aliases", repo["full_name"])
    if hit is not None and hit.get("ref") == ref:
        return hit["aliases"], hit.get("meta") or {"engine": "unknown"}
    ref, amap, meta = scan_repo(cfg, gh, repo)
    rcache.put("aliases", repo["full_name"], {"ref": ref, "aliases": amap, "meta": meta})
    return amap, meta
