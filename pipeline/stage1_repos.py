"""Stage 1: discover GitHub repositories that depend on the `pyo3` crate and apply inclusion criteria.

Discovery sources (union):
  * crates.io reverse-dependencies API for the crate (-> repository URL of each dependent crate)
  * GitHub code search for Cargo.toml files mentioning the crate
Every candidate is then verified from the repository itself (Cargo.toml dependency declaration,
Rust + Python files present) and checked against the criteria in config.yaml.

Outputs (data/interim): repos_candidates.jsonl, repos.jsonl (included), repos_excluded.jsonl
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

from .common import Checkpoint, DiskCache, GitHubClient, HttpClient, ApiError, dir_for, get_logger
from .common.jsonl import append_jsonl, read_jsonl, write_jsonl
from .common.text import utcnow_iso

log = get_logger()

GH_URL_RE = re.compile(r"github\.com[/:]([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+?)(?:\.git)?(?:[/#?].*)?$")

META_FIELDS = """
  nameWithOwner url stargazerCount isFork isArchived isPrivate
  defaultBranchRef { name target { ... on Commit { oid committedDate } } }
  languages(first: 30) { edges { size node { name } } }
"""


def repo_from_url(url: str | None) -> str | None:
    if not url:
        return None
    m = GH_URL_RE.search(url.strip())
    if not m:
        return None
    return f"{m.group(1)}/{m.group(2)}"


# ---------------------------------------------------------------------------- discovery
def discover_crates_io(cfg: dict[str, Any], crates: HttpClient) -> dict[str, dict[str, Any]]:
    c = cfg["crates_io"]
    found: dict[str, dict[str, Any]] = {}
    page = 1
    while True:
        res = crates.get(
            f"crates/{c['crate']}/reverse_dependencies", {"page": page, "per_page": c["per_page"]}
        )
        data = res["data"] or {}
        deps = data.get("dependencies", [])
        versions = {v["id"]: v for v in data.get("versions", [])}
        if not deps:
            break
        for d in deps:
            v = versions.get(d.get("version_id"), {})
            name = v.get("crate")
            if not name or name in found:
                continue
            found[name] = {"crate": name, "pyo3_req": d.get("req")}
        total = (data.get("meta") or {}).get("total", 0)
        if page * c["per_page"] >= total:
            break
        page += 1
    out: dict[str, dict[str, Any]] = {}
    for name, info in found.items():
        res = crates.get(f"crates/{name}")
        repo_url = ((res["data"] or {}).get("crate") or {}).get("repository")
        full = repo_from_url(repo_url)
        if not full:
            continue
        ent = out.setdefault(full, {"full_name": full, "sources": []})
        ent["sources"].append({"source": "crates.io", "crate": name, "pyo3_req": info["pyo3_req"]})
    return out


def discover_code_search(cfg: dict[str, Any], gh: GitHubClient) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    s1 = cfg["stage1"]
    for q in s1["code_search_queries"]:
        try:
            for item in gh.paginate("search/code", {"q": q}, max_pages=s1["max_search_pages"], list_key="items"):
                full = (item.get("repository") or {}).get("full_name")
                if full:
                    ent = out.setdefault(full, {"full_name": full, "sources": []})
                    src = {"source": "code_search", "query": q}
                    if src not in ent["sources"]:
                        ent["sources"].append(src)
        except ApiError as exc:
            log.warning("code search failed for %r: %s", q, exc)
    return out


def merge_candidates(*sets: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for s in sets:
        for k, v in s.items():
            ent = merged.setdefault(k.lower(), {"full_name": v["full_name"], "sources": []})
            for src in v["sources"]:
                if src not in ent["sources"]:
                    ent["sources"].append(src)
    return [merged[k] for k in sorted(merged)]


# ---------------------------------------------------------------------------- metadata
def fetch_metadata(gh: GitHubClient, names: list[str]) -> dict[str, dict[str, Any] | None]:
    """Batched GraphQL lookup; returns {lowercase full name: node or None}."""
    parts, variables, decl = [], {}, []
    for i, n in enumerate(names):
        owner, name = n.split("/", 1)
        decl += [f"$o{i}: String!", f"$n{i}: String!"]
        variables[f"o{i}"], variables[f"n{i}"] = owner, name
        parts.append(f"r{i}: repository(owner: $o{i}, name: $n{i}) {{ {META_FIELDS} }}")
    query = f"query({', '.join(decl)}) {{ {' '.join(parts)} }}"
    res = gh.graphql(query, variables)
    data = res.get("data") or {}
    return {n.lower(): data.get(f"r{i}") for i, n in enumerate(names)}


def evaluate_metadata(cfg: dict[str, Any], node: dict[str, Any] | None) -> str | None:
    """Return an exclusion reason or None if the repository passes the metadata criteria."""
    s1 = cfg["stage1"]
    if not node:
        return "repository not found or inaccessible"
    if node.get("isPrivate"):
        return "private repository"
    if s1["exclude_forks"] and node.get("isFork"):
        return "fork"
    if s1["exclude_archived"] and node.get("isArchived"):
        return "archived"
    if node.get("stargazerCount", 0) < s1["min_stars"]:
        return f"fewer than {s1['min_stars']} stars"
    target = ((node.get("defaultBranchRef") or {}).get("target")) or {}
    last = target.get("committedDate")
    if not last:
        return "no commits on default branch"
    if last[:10] <= str(s1["last_commit_after"])[:10]:
        return f"last commit {last[:10]} not after {s1['last_commit_after']}"
    return None


# ---------------------------------------------------------------------------- repo content checks
def _dep_versions(toml: dict[str, Any], crate: str) -> list[str]:
    found: list[str] = []

    def from_table(tbl: Any) -> None:
        if not isinstance(tbl, dict):
            return
        for key in (crate,):
            if key in tbl:
                v = tbl[key]
                if isinstance(v, str):
                    found.append(v)
                elif isinstance(v, dict):
                    found.append(str(v.get("version") or ("workspace" if v.get("workspace") else v.get("git") or "unspecified")))

    sections = ["dependencies", "dev-dependencies", "build-dependencies"]
    for s in sections:
        from_table(toml.get(s))
    from_table((toml.get("workspace") or {}).get("dependencies"))
    for t in (toml.get("target") or {}).values():
        if isinstance(t, dict):
            for s in sections:
                from_table(t.get(s))
    return found


def parse_cargo_pyo3(text: str, crate: str) -> list[str]:
    try:
        toml = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    return _dep_versions(toml, crate)


def inspect_repo(cfg: dict[str, Any], gh: GitHubClient, node: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Verify PyO3 dependency + Rust/Python content. Returns (record, exclusion_reason)."""
    s1 = cfg["stage1"]
    full = node["nameWithOwner"]
    target = node["defaultBranchRef"]["target"]
    sha = target["oid"]
    tree = gh.get(f"repos/{full}/git/trees/{sha}", {"recursive": "1"})
    if tree["status"] >= 400 or not tree["data"]:
        return None, "could not read repository tree"
    paths = [e["path"] for e in tree["data"].get("tree", []) if e.get("type") == "blob"]
    rust = [p for p in paths if p.endswith(tuple(s1["rust_extensions"]))]
    py = [p for p in paths if p.endswith(tuple(s1["python_extensions"]))]
    if s1["require_rust"] and not rust:
        return None, "no Rust source files"
    if s1["require_python"] and not py:
        return None, "no Python source files"
    manifests = [p for p in paths if p == "Cargo.toml" or p.endswith("/Cargo.toml")]
    versions: list[str] = []
    using: list[str] = []
    for m in manifests:
        raw = gh.get(f"repos/{full}/contents/{m}", {"ref": sha}, accept="application/vnd.github.raw+json", as_text=True)
        if raw["status"] >= 400 or not raw["data"]:
            continue
        v = parse_cargo_pyo3(raw["data"], s1["dependency_crate"])
        if v:
            using.append(m)
            versions.extend(v)
    if not using:
        return None, f"no Cargo.toml declares a {s1['dependency_crate']} dependency"
    langs = {e["node"]["name"]: e["size"] for e in (node.get("languages") or {}).get("edges", [])}
    rec = {
        "full_name": full,
        "url": node["url"],
        "stars": node["stargazerCount"],
        "pyo3_versions": sorted(set(versions)),
        "pyo3_manifests": using,
        "default_branch": node["defaultBranchRef"]["name"],
        "commit_sha": sha,
        "last_commit_date": target.get("committedDate"),
        "languages": langs,
        "n_rust_files": len(rust),
        "n_python_files": len(py),
        "tree_truncated": bool(tree["data"].get("truncated")),
    }
    return rec, None


# ---------------------------------------------------------------------------- stage entry
def run(cfg: dict[str, Any], resume: bool = True, gh: GitHubClient | None = None, crates: HttpClient | None = None) -> dict[str, int]:
    interim = dir_for(cfg, "interim")
    raw = dir_for(cfg, "raw")
    cache = DiskCache(raw / "github")
    gh = gh or GitHubClient(cfg, cache=cache)
    if crates is None:
        c = cfg["crates_io"]
        crates = HttpClient(
            c["api_url"], cache=DiskCache(raw / "crates_io"),
            headers={"User-Agent": cfg["github"].get("user_agent", "pyo3-bug-miner"), "Accept": "application/json"},
            min_interval=c["min_interval_seconds"],
        )
    cand_path, inc_path, exc_path = interim / "repos_candidates.jsonl", interim / "repos.jsonl", interim / "repos_excluded.jsonl"
    ck = Checkpoint(interim / "stage1.checkpoint.json", resume=resume)
    if not resume:
        for p in (cand_path, inc_path, exc_path):
            p.unlink(missing_ok=True)

    log.info("stage1: discovering candidates")
    candidates = merge_candidates(discover_crates_io(cfg, crates), discover_code_search(cfg, gh))
    write_jsonl(cand_path, candidates)
    max_repos = cfg["stage1"].get("max_repos")
    if max_repos:
        candidates = candidates[: int(max_repos)]
    log.info("stage1: %d candidate repositories", len(candidates))

    mined = utcnow_iso()
    todo = [c for c in candidates if not ck.is_done(c["full_name"].lower())]
    bs = cfg["github"]["graphql_batch_size"]
    by_name = {c["full_name"].lower(): c for c in candidates}
    for i in range(0, len(todo), bs):
        batch = todo[i : i + bs]
        meta = fetch_metadata(gh, [c["full_name"] for c in batch])
        for c in batch:
            node = meta.get(c["full_name"].lower())
            reason = evaluate_metadata(cfg, node)
            rec = None
            if reason is None:
                try:
                    rec, reason = inspect_repo(cfg, gh, node)  # type: ignore[arg-type]
                except ApiError as exc:
                    reason = f"API error while inspecting repository: {exc.status}"
            if rec:
                rec["date_mined"] = mined
                rec["discovery_sources"] = by_name[c["full_name"].lower()]["sources"]
                append_jsonl(inc_path, [rec])
            else:
                append_jsonl(exc_path, [{"full_name": c["full_name"], "reason": reason}])
            ck.mark_done(c["full_name"].lower())
        log.info("stage1: %d/%d repositories evaluated", min(i + bs, len(todo)), len(todo))

    # dedupe (a crash between append and checkpoint could duplicate a row)
    for p in (inc_path, exc_path):
        seen, rows = set(), []
        for r in read_jsonl(p):
            if r["full_name"].lower() not in seen:
                seen.add(r["full_name"].lower())
                rows.append(r)
        write_jsonl(p, sorted(rows, key=lambda r: r["full_name"].lower()))
    counts = {
        "repos_found": len(candidates),
        "repos_included": len(read_jsonl(inc_path)),
        "repos_excluded": len(read_jsonl(exc_path)),
    }
    log.info("stage1 done: %s", counts)
    return counts


if __name__ == "__main__":
    from .common.cli import stage_main

    raise SystemExit(stage_main(run))
