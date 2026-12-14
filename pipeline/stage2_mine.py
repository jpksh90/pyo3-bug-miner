"""Stage 2: mine candidate bug reports and fixes from each included repository.

Per repository we collect
  * closed issues and merged pull requests whose title / body / labels match the boundary keywords
  * the fix commits linked to them (PR commits, closing commits, cross-referenced merged PRs)
  * default-branch commits whose message matches a keyword and that touch PyO3 files
and, for each candidate, the diff restricted to Rust files that use PyO3 and the Python files
changed alongside them.

Input:  data/interim/repos.jsonl      Output: data/interim/candidates.jsonl
Checkpoint: after every repository.
"""
from __future__ import annotations

from typing import Any

from . import schema
from .aliases import AliasIndex, get_alias_map, merge_via
from .common import Checkpoint, DiskCache, RepoCache, GitHubClient, ApiError, dir_for, endpoint, get_logger, rx
from .common.jsonl import append_jsonl, read_jsonl, write_jsonl
from .common.text import KeywordMatcher

log = get_logger()

def closing_refs(cfg: dict[str, Any], text: str | None) -> list[int]:
    return sorted({int(n) for n in rx(cfg["stage2"]["closing_keyword_regex"]).findall(text or "")})


def pyo3_dirs(repo: dict[str, Any]) -> list[str]:
    """Directories of non-root manifests that declare pyo3 directly."""
    out = []
    for m in repo.get("pyo3_manifests", []):
        d = m.rsplit("/", 1)[0] if "/" in m else ""
        if d:
            out.append(d + "/")
    return out


def pyo3_markers(cfg: dict[str, Any], patch: str, aliases: AliasIndex | None = None) -> tuple[list[str], dict[str, list[str]]]:
    """(markers found literally in the patch, {marker: aliases that stand for it})."""
    markers = cfg["stage2"]["pyo3_file_markers"]
    direct = [m for m in markers if m in patch]
    return direct, (aliases.marker_hits(patch, markers, "diff") if aliases else {})


def classify_file(cfg: dict[str, Any], repo: dict[str, Any], f: dict[str, Any], aliases: AliasIndex | None = None) -> str | None:
    """Return the language label (Rust file using PyO3, or Python file), or None when the file is irrelevant."""
    s1 = cfg["stage1"]
    name = f.get("filename", "")
    if name.endswith(tuple(s1["python_extensions"])):
        return schema.LANG_PYTHON
    if name.endswith(tuple(s1["rust_extensions"])):
        direct, via = pyo3_markers(cfg, f.get("patch") or "", aliases)
        if direct or via or any(name.startswith(d) for d in pyo3_dirs(repo)):
            return schema.LANG_RUST
    return None


def restrict_files(cfg: dict[str, Any], repo: dict[str, Any], files: list[dict[str, Any]],
                   aliases: AliasIndex | None = None) -> list[dict[str, Any]]:
    s2 = cfg["stage2"]
    out, seen = [], set()
    for f in files:
        kind = classify_file(cfg, repo, f, aliases)
        if not kind or f["filename"] in seen:
            continue
        seen.add(f["filename"])
        patch = f.get("patch") or ""
        rec = {
            "filename": f["filename"], "language": kind, "status": f.get("status"),
            "additions": f.get("additions"), "deletions": f.get("deletions"),
            "patch": patch[: s2["max_diff_chars_per_file"]], "patch_truncated": len(patch) > s2["max_diff_chars_per_file"],
        }
        if kind == schema.LANG_RUST and aliases and aliases.enabled:
            rec["marker_via_alias"] = pyo3_markers(cfg, patch, aliases)[1]
        out.append(rec)
        if len(out) >= s2["max_files_per_candidate"]:
            break
    # Rust PyO3 files are the anchor; Python files are kept as the code that calls the extension
    return out


class RepoMiner:
    def __init__(self, cfg: dict[str, Any], gh: GitHubClient, repo: dict[str, Any], aliases: AliasIndex | None = None):
        self.cfg, self.gh, self.repo = cfg, gh, repo
        self.aliases = aliases or AliasIndex(cfg)
        self.name = repo["full_name"]
        self.matcher = KeywordMatcher.from_cfg(cfg, cfg["stage2"]["keywords"])
        self.fields = set(cfg["stage2"]["match_fields"])
        self._commit_cache: dict[str, dict[str, Any]] = {}
        self._pr_cache: dict[int, dict[str, Any] | None] = {}

    # -- helpers -----------------------------------------------------------
    def match(self, title: str, body: str, labels: list[str]) -> tuple[list[str], list[str], dict[str, list[str]]]:
        """(all matched keywords, those matched literally, {keyword: aliases it was also matched through})."""
        parts = []
        if "title" in self.fields:
            parts.append(title)
        if "body" in self.fields:
            parts.append(body)
        if "labels" in self.fields:
            parts.append(" ".join(labels))
        return self.keyword_hits("\n".join(parts))

    def keyword_hits(self, text: str) -> tuple[list[str], list[str], dict[str, list[str]]]:
        direct = self.matcher.matches(text)
        via = {k: v for k, v in self.aliases.keyword_hits(text, "text").items() if k in self.matcher.keywords}
        return [k for k in self.matcher.keywords if k in direct or k in via], direct, via

    def commit(self, sha: str) -> dict[str, Any] | None:
        if sha not in self._commit_cache:
            r = self.gh.get(endpoint(self.cfg, "github", "commit", repo=self.name, sha=sha))
            self._commit_cache[sha] = r["data"] if r["status"] < 400 else None  # type: ignore[assignment]
        return self._commit_cache[sha]

    def pr(self, number: int) -> dict[str, Any] | None:
        if number not in self._pr_cache:
            r = self.gh.get(endpoint(self.cfg, "github", "pull", repo=self.name, number=number))
            self._pr_cache[number] = r["data"] if r["status"] < 400 else None
        return self._pr_cache[number]

    def pr_files(self, number: int) -> list[dict[str, Any]]:
        return list(self.gh.paginate(endpoint(self.cfg, "github", "pull_files", repo=self.name, number=number)))

    def pr_commits(self, number: int) -> list[dict[str, Any]]:
        return list(self.gh.paginate(endpoint(self.cfg, "github", "pull_commits", repo=self.name, number=number)))

    def commit_files(self, sha: str) -> list[dict[str, Any]]:
        c = self.commit(sha)
        return (c or {}).get("files", []) or []

    def base_record(self, kind: str, ident: str, url: str) -> dict[str, Any]:
        return {
            "id": schema.item_id(self.name, kind, ident), "repo": self.name, "kind": kind, "url": url,
            "repo_commit_sha_at_mining": self.repo["commit_sha"],
        }

    # -- issues & PRs -------------------------------------------------------
    def mine_items(self) -> list[dict[str, Any]]:
        s2 = self.cfg["stage2"]
        out: list[dict[str, Any]] = []
        n = 0
        for it in self.gh.paginate(endpoint(self.cfg, "github", "issues", repo=self.name), dict(s2["issue_query_params"])):
            labels = [l["name"] if isinstance(l, dict) else str(l) for l in it.get("labels", [])]
            title, body = it.get("title") or "", it.get("body") or ""
            is_pr = "pull_request" in it
            if is_pr:
                if not (it.get("pull_request") or {}).get("merged_at"):
                    continue
            elif it.get("state_reason") in s2["skip_state_reasons"]:
                continue
            hits, direct, via = self.match(title, body, labels)
            if not hits:
                continue
            n += 1
            if s2["max_items_per_repo"] and n > s2["max_items_per_repo"]:
                break
            rec = self.mine_pr(it, labels, hits, direct, via) if is_pr else self.mine_issue(it, labels, hits, direct, via)
            out.append(rec)
        return out

    def mine_pr(self, it: dict[str, Any], labels: list[str], hits: list[str], direct: list[str], via: dict[str, list[str]]) -> dict[str, Any]:
        num = it["number"]
        rec = self.base_record(schema.KIND_PR, str(num), it["html_url"])
        shas = [c["sha"] for c in self.pr_commits(num)]
        pr = self.pr(num) or {}
        if pr.get("merge_commit_sha"):
            shas.append(pr["merge_commit_sha"])
        files = restrict_files(self.cfg, self.repo, self.pr_files(num), self.aliases)
        rec.update({
            "number": num, "title": it.get("title"), "body": it.get("body") or "", "labels": labels,
            "created_at": it.get("created_at"), "closed_at": it.get("closed_at"),
            "merged_at": (it.get("pull_request") or {}).get("merged_at"),
            "matched_keywords": hits, "matched_keywords_direct": direct, "matched_via_alias": via,
            "linked_shas": sorted(set(shas)), "linked_prs": [], "linked_issues": closing_refs(self.cfg, (it.get("title") or "") + "\n" + (it.get("body") or "")),
            "merge_commit_sha": pr.get("merge_commit_sha"), "files": files,
            "commit_messages": [], "commit_dates": [],
        })
        return rec

    def mine_issue(self, it: dict[str, Any], labels: list[str], hits: list[str], direct: list[str], via: dict[str, list[str]]) -> dict[str, Any]:
        num = it["number"]
        rec = self.base_record(schema.KIND_ISSUE, str(num), it["html_url"])
        shas: list[str] = []
        prs: list[int] = []
        tl = self.cfg["stage2"]["timeline"]
        for ev in self.gh.paginate(endpoint(self.cfg, "github", "issue_timeline", repo=self.name, number=num)):
            e = ev.get("event")
            if e in tl["commit_events"] and ev.get("commit_id"):
                shas.append(ev["commit_id"])
            elif e == tl["crossref_event"]:
                src = (ev.get("source") or {}).get("issue") or {}
                repo_full = ((src.get("repository") or {}).get("full_name") or "").lower()
                if "pull_request" in src and repo_full == self.name.lower():
                    p = self.pr(src["number"])
                    if p and p.get("merged_at"):
                        prs.append(src["number"])
        files: list[dict[str, Any]] = []
        for pn in sorted(set(prs)):
            files += self.pr_files(pn)
            p = self.pr(pn) or {}
            if p.get("merge_commit_sha"):
                shas.append(p["merge_commit_sha"])
            shas += [c["sha"] for c in self.pr_commits(pn)]
        if not files:
            for sha in sorted(set(shas)):
                files += self.commit_files(sha)
        rec.update({
            "number": num, "title": it.get("title"), "body": it.get("body") or "", "labels": labels,
            "created_at": it.get("created_at"), "closed_at": it.get("closed_at"), "merged_at": None,
            "matched_keywords": hits, "matched_keywords_direct": direct, "matched_via_alias": via,
            "linked_shas": sorted(set(shas)), "linked_prs": sorted(set(prs)),
            "linked_issues": [], "files": restrict_files(self.cfg, self.repo, files, self.aliases),
            "commit_messages": [], "commit_dates": [],
        })
        return rec

    # -- commits ---------------------------------------------------------------
    def mine_commits(self, already_linked: set[str]) -> list[dict[str, Any]]:
        s2 = self.cfg["stage2"]
        out: list[dict[str, Any]] = []
        params = {"sha": self.repo.get("default_branch")}
        for c in self.gh.paginate(endpoint(self.cfg, "github", "commits", repo=self.name), params, max_pages=s2["commit_scan_max_pages"]):
            sha = c["sha"]
            if sha in already_linked or (s2["skip_merge_commits"] and len(c.get("parents", [])) > 1):
                continue
            msg = (c.get("commit") or {}).get("message") or ""
            hits, direct, via = self.keyword_hits(msg)
            if not hits:
                continue
            files = restrict_files(self.cfg, self.repo, self.commit_files(sha), self.aliases)
            if not any(f["language"] == schema.LANG_RUST for f in files):
                continue  # must touch PyO3 files
            first = msg.split("\n", 1)
            rec = self.base_record(schema.KIND_COMMIT, sha, c.get("html_url", ""))
            rec.update({
                "number": None, "title": first[0], "body": first[1].strip() if len(first) > 1 else "", "labels": [],
                "created_at": ((c.get("commit") or {}).get("author") or {}).get("date"), "closed_at": None, "merged_at": None,
                "matched_keywords": hits, "matched_keywords_direct": direct, "matched_via_alias": via,
                "linked_shas": [sha], "linked_prs": [],
                "linked_issues": closing_refs(self.cfg, msg), "files": files,
                "commit_messages": [msg], "commit_dates": [((c.get("commit") or {}).get("author") or {}).get("date")],
            })
            out.append(rec)
        return out

    def run(self) -> list[dict[str, Any]]:
        items = self.mine_items()
        linked = {s for r in items for s in r["linked_shas"]}
        commits = self.mine_commits(linked)
        # attach commit messages/timestamps for linked SHAs (cached lookups)
        for r in items:
            for sha in r["linked_shas"][: self.cfg["stage2"]["max_commit_messages_per_item"]]:
                c = self.commit(sha)
                if c:
                    r["commit_messages"].append(((c.get("commit") or {}).get("message")) or "")
                    r["commit_dates"].append((((c.get("commit") or {}).get("author")) or {}).get("date"))
        return items + commits


def run(cfg: dict[str, Any], resume: bool = True, gh: GitHubClient | None = None,
        refresh: bool = False, refresh_repos: tuple[str, ...] = ()) -> dict[str, int]:
    interim = dir_for(cfg, "interim")
    gh = gh or GitHubClient(cfg, cache=DiskCache(dir_for(cfg, "raw") / "github"))
    repos = read_jsonl(interim / "repos.jsonl")
    out_path = interim / "candidates.jsonl"
    ck = Checkpoint(interim / "stage2.checkpoint.json", resume=resume)
    rcache = RepoCache(cfg, refresh=refresh, refresh_repos=refresh_repos)
    alias_path = interim / "repo_aliases.jsonl"
    if not resume:
        out_path.unlink(missing_ok=True)
        alias_path.unlink(missing_ok=True)
    for i, repo in enumerate(repos, 1):
        key = repo["full_name"].lower()
        if ck.is_done(key):
            continue
        try:
            amap, ameta = get_alias_map(cfg, gh, rcache, repo)
            hit = rcache.get("stage2", repo["full_name"])
            if hit is not None:
                recs = hit["candidates"]
            else:
                recs = RepoMiner(cfg, gh, repo, AliasIndex(cfg, amap)).run()
                rcache.put("stage2", repo["full_name"], {"candidates": recs, "repo_commit_sha": repo.get("commit_sha")})
        except ApiError as exc:
            log.error("stage2: %s failed (%s); will retry on resume", repo["full_name"], exc.status)
            continue
        append_jsonl(out_path, recs)
        if amap or ameta.get("parse_error_files"):
            append_jsonl(alias_path, [{"repo": repo["full_name"], "aliases": amap, "meta": ameta}])
        ck.mark_done(key)
        log.info("stage2: [%d/%d] %s -> %d candidates", i, len(repos), repo["full_name"], len(recs))
    seen, rows = set(), []
    for r in read_jsonl(out_path):
        if r["id"] not in seen:
            seen.add(r["id"])
            rows.append(r)
    write_jsonl(out_path, rows)
    rcache.write_stats("stage2", interim)
    rcache.write_stats("aliases", interim)
    aliased = sum(1 for r in rows if r.get("matched_via_alias"))
    return {"candidates": len(rows), "candidates_matched_via_alias": aliased, **rcache.stats("stage2")}


if __name__ == "__main__":
    from .common.cli import stage_main

    raise SystemExit(stage_main(run, cached=True))
