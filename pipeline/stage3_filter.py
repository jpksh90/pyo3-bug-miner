"""Stage 3: deduplicate candidates into bugs and keep only boundary bugs whose fix changes binding code.

Input:  data/interim/candidates.jsonl, repos_excluded.jsonl
Output: data/interim/bugs_filtered.jsonl (kept bugs), data/interim/exclusions.jsonl,
        data/final/exclusions.csv (every exclusion, with its reason)

Deduplication: candidates are linked (union-find) when they reference each other
(issue <-> PR closing references / cross-references) or share a fix commit SHA; each connected
component is one bug.
"""
from __future__ import annotations

from typing import Any

from . import schema
from .aliases import AliasIndex, merge_via
from .aliases_ast import AstUnavailable, binding_attribute_markers
from .common import dir_for, fmt, get_logger, reason
from .common.jsonl import read_jsonl, write_jsonl
from .common.text import KeywordMatcher, write_csv

log = get_logger()

class UnionFind:
    def __init__(self) -> None:
        self.p: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def group_candidates(cands: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    by_id = {c["id"]: c for c in cands}
    uf = UnionFind()
    sha_owner: dict[str, str] = {}
    for c in cands:
        uf.find(c["id"])
        repo = c["repo"]
        for pn in c.get("linked_prs", []):
            other = schema.item_id(repo, schema.KIND_PR, pn)
            if other in by_id:
                uf.union(c["id"], other)
        for iss in c.get("linked_issues", []):
            other = schema.item_id(repo, schema.KIND_ISSUE, iss)
            if other in by_id:
                uf.union(c["id"], other)
        for sha in c.get("linked_shas", []):
            key = f"{repo}:{sha}"
            if key in sha_owner:
                uf.union(c["id"], sha_owner[key])
            else:
                sha_owner[key] = c["id"]
    groups: dict[str, list[dict[str, Any]]] = {}
    for c in cands:
        groups.setdefault(uf.find(c["id"]), []).append(c)
    return [sorted(g, key=lambda c: c["id"]) for _, g in sorted(groups.items())]


def merge_group(cfg: dict[str, Any], group: list[dict[str, Any]]) -> dict[str, Any]:
    s3 = cfg["stage3"]
    priority = {k: i for i, k in enumerate(s3["dedupe_priority"])}
    ordered = sorted(group, key=lambda c: (priority[c["kind"]], c["id"]))
    primary = ordered[0]
    files: dict[str, dict[str, Any]] = {}
    for c in ordered:
        for f in c.get("files", []):
            files.setdefault(f["filename"], f)
    created = [c["created_at"] for c in group if c.get("created_at")]
    texts = []
    for c in ordered:
        ref = c.get("number") or c["id"].split("-")[-1][: s3["short_id_length"]]
        header = fmt(s3["text_header_format"], kind=c["kind"].upper(), ref=ref, title=c.get("title") or "")
        t = f"{header}\n{c.get('body') or ''}".strip()
        texts.append(t)
    return {
        "bug_id": primary["id"],
        "repo": primary["repo"],
        "repo_commit_sha_at_mining": primary["repo_commit_sha_at_mining"],
        "member_ids": [c["id"] for c in ordered],
        "issue_urls": [c["url"] for c in ordered if c["kind"] == schema.KIND_ISSUE],
        "pr_urls": [c["url"] for c in ordered if c["kind"] == schema.KIND_PR],
        "commit_urls": [c["url"] for c in ordered if c["kind"] == schema.KIND_COMMIT],
        "url": primary["url"],
        "title": primary.get("title"),
        "text": "\n\n".join(texts),
        "labels": sorted({l for c in group for l in c.get("labels", [])}),
        "matched_keywords": sorted({k for c in group for k in c.get("matched_keywords", [])}),
        "matched_via_alias": merge_via(*[c.get("matched_via_alias") or {} for c in group]),
        "linked_shas": sorted({s for c in group for s in c.get("linked_shas", [])}),
        "commit_messages": [m for c in ordered for m in c.get("commit_messages", [])],
        "created_at": min(created) if created else None,
        "closed_at": max((c["closed_at"] for c in group if c.get("closed_at")), default=None),
        "merged_at": max((c["merged_at"] for c in group if c.get("merged_at")), default=None),
        "files": list(files.values()),
    }


def changed_lines(cfg: dict[str, Any], patch: str) -> str:
    s3 = cfg["stage3"]
    changed, headers = tuple(s3["diff_changed_prefixes"]), tuple(s3["diff_header_prefixes"])
    return "\n".join(l[1:] for l in patch.splitlines() if l.startswith(changed) and not l.startswith(headers))


_warned_ast = False


def _ast_markers(cfg: dict[str, Any], source: str) -> list[str]:
    """Binding markers from attribute nodes of the changed lines; skipped (once-warned) when tree-sitter is unavailable."""
    global _warned_ast
    if not cfg["stage3"]["ast_binding"]["enabled"]:
        return []
    try:
        return binding_attribute_markers(cfg, source)
    except AstUnavailable as exc:
        if not _warned_ast:
            log.warning("stage3: AST binding detection skipped (%s)", exc)
            _warned_ast = True
        return []


def evaluate_bug(cfg: dict[str, Any], bug: dict[str, Any], aliases: AliasIndex | None = None) -> tuple[str | None, dict[str, Any]]:
    """Return (exclusion reason | None, evidence). `aliases` expands marker/keyword matching to the repo's PyO3 aliases."""
    s3 = cfg["stage3"]
    aliases = aliases or AliasIndex(cfg)
    rust = [f for f in bug["files"] if f["language"] == schema.LANG_RUST]
    py = [f for f in bug["files"] if f["language"] == schema.LANG_PYTHON]
    ev: dict[str, Any] = {"n_rust_pyo3_files": len(rust), "n_python_files": len(py)}
    if s3["require_python_or_rust_pyo3_file"] and not bug["files"]:
        return reason(cfg, "stage3", "no_diff"), ev
    rust_changed = "\n".join(changed_lines(cfg, f.get("patch") or "") for f in rust)
    # markers contain punctuation, so use plain substring counting rather than word boundaries
    bhits = {m for m in s3["binding_rust_markers"] if m in rust_changed}
    bvia = aliases.marker_hits(rust_changed, s3["binding_rust_markers"], "diff")
    bhits |= set(bvia)
    via_ast = sorted(m for m in _ast_markers(cfg, rust_changed) if m in s3["binding_rust_markers"] and m not in bhits)
    bhits |= set(via_ast)
    bhits = sorted(bhits)
    ev["binding_markers"] = bhits
    ev["binding_markers_via_alias"] = bvia
    ev["binding_markers_via_ast"] = via_ast
    if not rust:
        return reason(cfg, "stage3", "no_rust"), ev
    if len(bhits) < s3["min_binding_hits"]:
        return reason(cfg, "stage3", "no_binding"), ev
    boundary = KeywordMatcher.from_cfg(cfg, s3["boundary_keywords_in_text_or_diff"])
    prose = bug["text"] + "\n" + "\n".join(bug["commit_messages"])
    diff = "\n".join(changed_lines(cfg, f.get("patch") or "") for f in bug["files"])
    kws = boundary.matches(prose + "\n" + diff)
    wanted = set(boundary.keywords)
    kvia = {k: v for k, v in merge_via(aliases.keyword_hits(prose, "text"), aliases.keyword_hits(diff, "diff")).items() if k in wanted}
    kws = [k for k in boundary.keywords if k in kws or k in kvia]
    ev["boundary_keywords"] = kws
    ev["boundary_keywords_via_alias"] = kvia
    if len(kws) < s3["min_boundary_hits"]:
        return reason(cfg, "stage3", "no_boundary"), ev
    return None, ev


def run(cfg: dict[str, Any], resume: bool = True) -> dict[str, int]:
    interim, final = dir_for(cfg, "interim"), dir_for(cfg, "final")
    cands = read_jsonl(interim / "candidates.jsonl")
    exclusions: list[dict[str, Any]] = []
    stars = {r["full_name"].lower(): r.get("stars")
             for p in ("repos.jsonl", "repos_excluded.jsonl") for r in read_jsonl(interim / p)}
    for r in read_jsonl(interim / "repos_excluded.jsonl"):
        exclusions.append({"level": schema.LEVEL_REPO, "stage": schema.STAGE_REPOS, "repo": r["full_name"],
                           "repo_stars": r.get("stars"), "candidate_id": "",
                           "kind": "repo", "url": fmt(cfg["stage1"]["repo_url_template"], repo=r["full_name"]), "title": "", "reason": r["reason"]})
    groups = group_candidates(cands)
    alias_maps = {r["repo"].lower(): r["aliases"] for r in read_jsonl(interim / "repo_aliases.jsonl")}
    indexes: dict[str, AliasIndex] = {}

    def index_for(repo: str) -> AliasIndex:
        if repo.lower() not in indexes:
            indexes[repo.lower()] = AliasIndex(cfg, alias_maps.get(repo.lower()))
        return indexes[repo.lower()]

    kept: list[dict[str, Any]] = []
    for g in groups:
        bug = merge_group(cfg, g)
        for c in g:
            if c["id"] != bug["bug_id"]:
                exclusions.append({"level": schema.LEVEL_CANDIDATE, "stage": schema.STAGE_DEDUPE, "repo": c["repo"], "repo_stars": stars.get(c["repo"].lower()), "candidate_id": c["id"],
                                   "kind": c["kind"], "url": c["url"], "title": c.get("title"),
                                   "reason": reason(cfg, "stage3", "duplicate", primary=bug["bug_id"])})
        why, ev = evaluate_bug(cfg, bug, index_for(bug["repo"]))
        bug["repo_stars"] = stars.get(bug["repo"].lower())
        bug["evidence"] = ev
        bug["matched_via_alias"] = merge_via(bug["matched_via_alias"], ev.get("boundary_keywords_via_alias"))
        if why:
            exclusions.append({"level": schema.LEVEL_BUG, "stage": schema.STAGE_FILTER, "repo": bug["repo"], "repo_stars": bug["repo_stars"], "candidate_id": bug["bug_id"],
                               "kind": schema.LEVEL_BUG, "url": bug["url"], "title": bug["title"], "reason": why})
        else:
            kept.append(bug)
    write_jsonl(interim / "bugs_filtered.jsonl", kept)
    write_jsonl(interim / "exclusions.jsonl", exclusions)
    write_csv(final / "exclusions.csv", exclusions, schema.EXCLUSION_FIELDS)
    counts = {"candidates": len(cands), "deduplicated_bugs": len(groups), "filtered_kept": len(kept),
              "filtered_excluded": len(groups) - len(kept)}
    log.info("stage3 done: %s", counts)
    return counts


if __name__ == "__main__":
    from .common.cli import stage_main

    raise SystemExit(stage_main(run))
