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

from .common import dir_for, get_logger
from .common.jsonl import read_jsonl, write_jsonl
from .common.text import KeywordMatcher, write_csv

log = get_logger()

EXCLUSION_FIELDS = ["level", "stage", "repo", "candidate_id", "kind", "url", "title", "reason"]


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
            other = f"{repo}#pr-{pn}"
            if other in by_id:
                uf.union(c["id"], other)
        for iss in c.get("linked_issues", []):
            other = f"{repo}#issue-{iss}"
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


_PRIORITY = {"pr": 0, "issue": 1, "commit": 2}


def merge_group(group: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(group, key=lambda c: (_PRIORITY[c["kind"]], c["id"]))
    primary = ordered[0]
    files: dict[str, dict[str, Any]] = {}
    for c in ordered:
        for f in c.get("files", []):
            files.setdefault(f["filename"], f)
    created = [c["created_at"] for c in group if c.get("created_at")]
    texts = []
    for c in ordered:
        t = f"[{c['kind'].upper()} {c.get('number') or c['id'].split('-')[-1][:8]}] {c.get('title') or ''}\n{c.get('body') or ''}".strip()
        texts.append(t)
    return {
        "bug_id": primary["id"],
        "repo": primary["repo"],
        "repo_commit_sha_at_mining": primary["repo_commit_sha_at_mining"],
        "member_ids": [c["id"] for c in ordered],
        "issue_urls": [c["url"] for c in ordered if c["kind"] == "issue"],
        "pr_urls": [c["url"] for c in ordered if c["kind"] == "pr"],
        "commit_urls": [c["url"] for c in ordered if c["kind"] == "commit"],
        "url": primary["url"],
        "title": primary.get("title"),
        "text": "\n\n".join(texts),
        "labels": sorted({l for c in group for l in c.get("labels", [])}),
        "matched_keywords": sorted({k for c in group for k in c.get("matched_keywords", [])}),
        "linked_shas": sorted({s for c in group for s in c.get("linked_shas", [])}),
        "commit_messages": [m for c in ordered for m in c.get("commit_messages", [])],
        "created_at": min(created) if created else None,
        "closed_at": max((c["closed_at"] for c in group if c.get("closed_at")), default=None),
        "merged_at": max((c["merged_at"] for c in group if c.get("merged_at")), default=None),
        "files": list(files.values()),
    }


def changed_lines(patch: str) -> str:
    return "\n".join(l[1:] for l in patch.splitlines() if l[:1] in "+-" and not l.startswith(("+++", "---")))


def evaluate_bug(cfg: dict[str, Any], bug: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    """Return (exclusion reason | None, evidence)."""
    s3 = cfg["stage3"]
    rust = [f for f in bug["files"] if f["language"] == "rust"]
    py = [f for f in bug["files"] if f["language"] == "python"]
    ev: dict[str, Any] = {"n_rust_pyo3_files": len(rust), "n_python_files": len(py)}
    if s3["require_python_or_rust_pyo3_file"] and not bug["files"]:
        return "no fix diff touching PyO3 Rust files or bound Python files", ev
    rust_changed = "\n".join(changed_lines(f.get("patch") or "") for f in rust)
    # markers contain punctuation, so use plain substring counting rather than word boundaries
    bhits = sorted({m for m in s3["binding_rust_markers"] if m in rust_changed})
    ev["binding_markers"] = bhits
    if not rust:
        return "fix does not change Rust code that uses PyO3", ev
    if len(bhits) < s3["min_binding_hits"]:
        return "fix does not modify binding code (no PyO3 macros/types or FFI-facing constructs in changed lines)", ev
    boundary = KeywordMatcher(s3["boundary_keywords_in_text_or_diff"])
    haystack = bug["text"] + "\n" + "\n".join(bug["commit_messages"]) + "\n" + "\n".join(
        changed_lines(f.get("patch") or "") for f in bug["files"]
    )
    kws = boundary.matches(haystack)
    ev["boundary_keywords"] = kws
    if len(kws) < s3["min_boundary_hits"]:
        return "no evidence that the bug involves the Python-Rust boundary", ev
    return None, ev


def run(cfg: dict[str, Any], resume: bool = True) -> dict[str, int]:
    interim, final = dir_for(cfg, "interim"), dir_for(cfg, "final")
    cands = read_jsonl(interim / "candidates.jsonl")
    exclusions: list[dict[str, Any]] = []
    for r in read_jsonl(interim / "repos_excluded.jsonl"):
        exclusions.append({"level": "repository", "stage": "stage1", "repo": r["full_name"], "candidate_id": "",
                           "kind": "repo", "url": f"https://github.com/{r['full_name']}", "title": "", "reason": r["reason"]})
    groups = group_candidates(cands)
    kept: list[dict[str, Any]] = []
    for g in groups:
        bug = merge_group(g)
        for c in g:
            if c["id"] != bug["bug_id"]:
                exclusions.append({"level": "candidate", "stage": "stage3_dedupe", "repo": c["repo"], "candidate_id": c["id"],
                                   "kind": c["kind"], "url": c["url"], "title": c.get("title"),
                                   "reason": f"duplicate report of the same fix; merged into {bug['bug_id']}"})
        reason, ev = evaluate_bug(cfg, bug)
        bug["evidence"] = ev
        if reason:
            exclusions.append({"level": "bug", "stage": "stage3_filter", "repo": bug["repo"], "candidate_id": bug["bug_id"],
                               "kind": "bug", "url": bug["url"], "title": bug["title"], "reason": reason})
        else:
            kept.append(bug)
    write_jsonl(interim / "bugs_filtered.jsonl", kept)
    write_jsonl(interim / "exclusions.jsonl", exclusions)
    write_csv(final / "exclusions.csv", exclusions, EXCLUSION_FIELDS)
    counts = {"candidates": len(cands), "deduplicated_bugs": len(groups), "filtered_kept": len(kept),
              "filtered_excluded": len(groups) - len(kept)}
    log.info("stage3 done: %s", counts)
    return counts


if __name__ == "__main__":
    from .common.cli import stage_main

    raise SystemExit(stage_main(run))
