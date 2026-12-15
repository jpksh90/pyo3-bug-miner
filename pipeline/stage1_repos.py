"""Stage 1: discover GitHub repositories that depend on the `pyo3` crate and apply inclusion criteria.

Discovery sources (union, each toggled in config.yaml; see pipeline/discovery.py): crates.io reverse
dependencies, GitHub code search (Cargo.toml / pyproject.toml), sharded GitHub repository search by
topic/language, and a user-supplied list. Sources other than crates.io also find unpublished repositories.
Every candidate is then verified from the repository itself (Cargo.toml dependency declaration,
Rust + Python files present) and checked against the criteria in config.yaml.

Outputs (data/interim): repos_candidates.jsonl, repos.jsonl (included), repos_excluded.jsonl
"""
from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from .common.parallel import run_parallel
from .common import Checkpoint, DiskCache, RepoCache, GitHubClient, HttpClient, ApiError, dir_for, endpoint, get_logger, reason
from .common.jsonl import append_jsonl, read_jsonl, write_jsonl
from .common.text import utcnow_iso
from . import schema
from .discovery import discover_all, merge_candidates, repo_from_url  # noqa: F401  (re-exported)

log = get_logger()

# ---------------------------------------------------------------------------- metadata
def fetch_metadata(cfg: dict[str, Any], gh: GitHubClient, names: list[str]) -> dict[str, dict[str, Any] | None]:
    """Batched GraphQL lookup; returns {lowercase full name: node or None}."""
    fields = cfg["stage1"]["graphql_repo_fields"]
    parts, variables, decl = [], {}, []
    for i, n in enumerate(names):
        owner, name = n.split("/", 1)
        decl += [f"$o{i}: String!", f"$n{i}: String!"]
        variables[f"o{i}"], variables[f"n{i}"] = owner, name
        parts.append(f"r{i}: repository(owner: $o{i}, name: $n{i}) {{ {fields} }}")
    query = f"query({', '.join(decl)}) {{ {' '.join(parts)} }}"
    res = gh.graphql(query, variables)
    data = res.get("data") or {}
    return {n.lower(): data.get(f"r{i}") for i, n in enumerate(names)}


def evaluate_metadata(cfg: dict[str, Any], node: dict[str, Any] | None) -> str | None:
    """Return an exclusion reason or None if the repository passes the metadata criteria."""
    s1 = cfg["stage1"]
    if not node:
        return reason(cfg, "stage1", "not_found")
    if node.get("isPrivate"):
        return reason(cfg, "stage1", "private")
    if s1["exclude_forks"] and node.get("isFork"):
        return reason(cfg, "stage1", "fork")
    if s1["exclude_archived"] and node.get("isArchived"):
        return reason(cfg, "stage1", "archived")
    if node.get("stargazerCount", 0) < s1["min_stars"]:
        return reason(cfg, "stage1", "min_stars", min_stars=s1["min_stars"])
    target = ((node.get("defaultBranchRef") or {}).get("target")) or {}
    last = target.get("committedDate")
    if not last:
        return reason(cfg, "stage1", "no_commits")
    if last[:10] <= str(s1["last_commit_after"])[:10]:
        return reason(cfg, "stage1", "stale", last=last[:10], cutoff=s1["last_commit_after"])
    return None


# ---------------------------------------------------------------------------- repo content checks
def _dep_versions(cfg: dict[str, Any], toml: dict[str, Any], crate: str) -> list[str]:
    cargo = cfg["stage1"]["cargo"]
    labels = cargo["version_labels"]
    found: list[str] = []

    def from_table(tbl: Any) -> None:
        if not isinstance(tbl, dict):
            return
        if crate in tbl:
            v = tbl[crate]
            if isinstance(v, str):
                found.append(v)
            elif isinstance(v, dict):
                found.append(str(v.get("version") or (labels["workspace"] if v.get("workspace") else v.get("git") or labels["unspecified"])))

    sections = cargo["dependency_sections"]
    for s in sections:
        from_table(toml.get(s))
    from_table((toml.get(cargo["workspace_table"]) or {}).get(cargo["workspace_dependency_section"]))
    for t in (toml.get(cargo["target_table"]) or {}).values():
        if isinstance(t, dict):
            for s in sections:
                from_table(t.get(s))
    return found


def parse_cargo_pyo3(cfg: dict[str, Any], text: str, crate: str) -> list[str]:
    try:
        toml = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    return _dep_versions(cfg, toml, crate)


def parse_cargo_package(text: str) -> str | None:
    try:
        return (tomllib.loads(text).get("package") or {}).get("name")
    except tomllib.TOMLDecodeError:
        return None


def inspect_repo(cfg: dict[str, Any], gh: GitHubClient, node: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Verify PyO3 dependency + Rust/Python content. Returns (record, exclusion_reason)."""
    s1 = cfg["stage1"]
    full = node["nameWithOwner"]
    target = node["defaultBranchRef"]["target"]
    sha = target["oid"]
    tree = gh.get(endpoint(cfg, "github", "git_tree", repo=full, sha=sha), {"recursive": "1"})
    if tree["status"] >= 400 or not tree["data"]:
        return None, reason(cfg, "stage1", "tree_unreadable")
    paths = [e["path"] for e in tree["data"].get("tree", []) if e.get("type") == "blob"]
    rust = [p for p in paths if p.endswith(tuple(s1["rust_extensions"]))]
    py = [p for p in paths if p.endswith(tuple(s1["python_extensions"]))]
    if s1["require_rust"] and not rust:
        return None, reason(cfg, "stage1", "no_rust")
    if s1["require_python"] and not py:
        return None, reason(cfg, "stage1", "no_python")
    mf = s1["cargo"]["manifest_filename"]
    manifests = [p for p in paths if p == mf or p.endswith("/" + mf)]
    versions: list[str] = []
    using: list[str] = []
    crate_names: list[str] = []
    for m in manifests:
        raw = gh.get(endpoint(cfg, "github", "contents", repo=full, path=m), {"ref": sha},
                     accept=cfg["github"]["raw_accept_header"], as_text=True)
        if raw["status"] >= 400 or not raw["data"]:
            continue
        v = parse_cargo_pyo3(cfg, raw["data"], s1["dependency_crate"])
        if v:
            using.append(m)
            versions.extend(v)
            pkg = parse_cargo_package(raw["data"])
            if pkg:
                crate_names.append(pkg)
    if not using:
        return None, reason(cfg, "stage1", "no_dependency", manifest=mf, crate=s1["dependency_crate"])
    langs = {e["node"]["name"]: e["size"] for e in (node.get("languages") or {}).get("edges", [])}
    rec = {
        "full_name": full,
        "url": node["url"],
        "stars": node["stargazerCount"],
        "pyo3_versions": sorted(set(versions)),
        "pyo3_manifests": using,
        "crate_names": sorted(set(crate_names)),
        "default_branch": node["defaultBranchRef"]["name"],
        "commit_sha": sha,
        "last_commit_date": target.get("committedDate"),
        "languages": langs,
        "n_rust_files": len(rust),
        "n_python_files": len(py),
        "tree_truncated": bool(tree["data"].get("truncated")),
    }
    return rec, None


def check_published(cfg: dict[str, Any], crates: HttpClient, rec: dict[str, Any], known: set[str]) -> None:
    """Set rec['published_on_crates_io'] (True/False/None=unknown) from the crates.io registry.

    A crate counts as published for this repository if crates.io has a crate of that name whose
    `repository` field points at the same GitHub repository."""
    published: list[str] = []
    unknown = False
    for name in rec["crate_names"]:
        if name in known:
            published.append(name)
            continue
        try:
            res = crates.get(endpoint(cfg, "crates_io", "crate", crate=name))
        except ApiError:
            unknown = True
            continue
        if res["status"] == 200:
            repo = repo_from_url(cfg, ((res["data"] or {}).get("crate") or {}).get("repository"))
            if repo and repo.lower() == rec["full_name"].lower():
                published.append(name)
    rec["crates_io_crates"] = published
    rec["published_on_crates_io"] = True if published else (None if unknown else False)


# ---------------------------------------------------------------------------- stage entry
def run(cfg: dict[str, Any], resume: bool = True, gh: GitHubClient | None = None, crates: HttpClient | None = None,
        refresh: bool = False, refresh_repos: tuple[str, ...] = ()) -> dict[str, int]:
    interim = dir_for(cfg, "interim")
    raw = dir_for(cfg, "raw")
    gh = gh or GitHubClient(cfg)
    if crates is None:
        c = cfg["crates_io"]
        crates = HttpClient(
            c["api_url"], cache=DiskCache(raw / "crates_io"),
            headers={"User-Agent": cfg["github"]["user_agent"], "Accept": cfg["github"]["accept_header"]},
            min_interval=c["min_interval_seconds"], negative_statuses=cfg["github"]["negative_cache_statuses"],
        )
    cand_path, inc_path, exc_path = interim / "repos_candidates.jsonl", interim / "repos.jsonl", interim / "repos_excluded.jsonl"
    ck = Checkpoint(interim / "stage1.checkpoint.json", resume=resume)
    rcache = RepoCache(cfg, refresh=refresh, refresh_repos=refresh_repos)
    if not resume:
        for p in (cand_path, inc_path, exc_path):
            p.unlink(missing_ok=True)

    log.info("stage1: discovering candidates")
    candidates = discover_all(cfg, gh, crates)
    write_jsonl(cand_path, candidates)
    max_repos = cfg["stage1"]["max_repos"]
    if max_repos:
        candidates = candidates[: int(max_repos)]
    log.info("stage1: %d candidate repositories", len(candidates))

    mined = utcnow_iso()
    by_name = {c["full_name"].lower(): c for c in candidates}
    todo = []
    for c in candidates:
        if ck.is_done(c["full_name"].lower()):
            continue
        hit = rcache.get("stage1", c["full_name"])
        if hit is None:
            todo.append(c)
            continue
        key = c["full_name"].lower()
        if hit.get("record"):  # reuse the cached evaluation; only the discovery provenance is refreshed
            rec = dict(hit["record"])
            srcs = by_name[key]["sources"]
            rec["discovery_sources"] = sorted({x["source"] for x in srcs})
            rec["discovery_details"] = srcs
            append_jsonl(inc_path, [rec])
        else:
            append_jsonl(exc_path, [{"full_name": c["full_name"], "stars": hit.get("stars"), "reason": hit["reason"]}])
        ck.mark_done(key)
    if len(todo) < len(candidates):
        log.info("stage1: %d repositories reused from cache, %d to fetch", rcache.hits.get("stage1", 0), len(todo))
    bs = cfg["github"]["graphql_batch_size"]
    known_crates = {s["crate"] for c in candidates for s in c["sources"] if s["source"] == schema.SRC_CRATES_IO}
    do_published = cfg["stage1"]["discovery"]["check_published"]
    def evaluate(job: tuple[dict[str, Any], dict[str, Any] | None]) -> tuple[dict[str, Any] | None, str | None, bool]:
        """Worker (I/O only): returns (record, exclusion reason, transient)."""
        _, node = job
        why = evaluate_metadata(cfg, node)
        if why is not None:
            return None, why, False
        try:
            rec, why = inspect_repo(cfg, gh, node)  # type: ignore[arg-type]
            return rec, why, False
        except ApiError as exc:
            return None, reason(cfg, "stage1", "api_error", status=exc.status), True  # never cached: retried next run

    def record(job: tuple[dict[str, Any], dict[str, Any] | None], res: tuple[dict[str, Any] | None, str | None, bool]) -> None:
        """Caller thread: all shared writes (outputs, caches, checkpoint) happen here, one repo at a time."""
        c, node = job
        rec, why, transient = res
        if rec:
            rec["date_mined"] = mined
            srcs = by_name[c["full_name"].lower()]["sources"]
            rec["discovery_sources"] = sorted({x["source"] for x in srcs})
            rec["discovery_details"] = srcs
            if do_published:
                check_published(cfg, crates, rec, known_crates)
            else:
                rec["crates_io_crates"], rec["published_on_crates_io"] = [], None
            append_jsonl(inc_path, [rec])
            rcache.put("stage1", c["full_name"], {"record": rec, "reason": None})
        else:
            stars = (node or {}).get("stargazerCount")
            append_jsonl(exc_path, [{"full_name": c["full_name"], "stars": stars, "reason": why}])
            if not transient:
                rcache.put("stage1", c["full_name"], {"record": None, "reason": why, "stars": stars})
        log.info("stage1: %s (%s stars) %s", c["full_name"], (node or {}).get("stargazerCount", "?"),
                 "included" if rec else f"excluded: {why}")
        ck.mark_done(c["full_name"].lower())

    workers = cfg["parallel"]["workers"]["stage1"]
    for i in range(0, len(todo), bs):
        batch = todo[i : i + bs]
        meta = fetch_metadata(cfg, gh, [c["full_name"] for c in batch])
        run_parallel([(c, meta.get(c["full_name"].lower())) for c in batch], evaluate, workers, record)
        log.info("stage1: %d/%d repositories evaluated", min(i + bs, len(todo)), len(todo))

    # dedupe (a crash between append and checkpoint could duplicate a row)
    for p in (inc_path, exc_path):
        seen, rows = set(), []
        for r in read_jsonl(p):
            if r["full_name"].lower() not in seen:
                seen.add(r["full_name"].lower())
                rows.append(r)
        write_jsonl(p, sorted(rows, key=lambda r: r["full_name"].lower()))
    included = read_jsonl(inc_path)
    counts = {
        "repos_found": len(candidates),
        "repos_included": len(included),
        "repos_included_unpublished": sum(1 for r in included if r.get("published_on_crates_io") is False),
        "repos_excluded": len(read_jsonl(exc_path)),
        **rcache.stats("stage1"),
    }
    rcache.write_stats("stage1", interim)
    log.info("stage1 done: %s", counts)
    return counts


if __name__ == "__main__":
    from .common.cli import stage_main

    raise SystemExit(stage_main(run, cached=True))
