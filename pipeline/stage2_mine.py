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

from . import items_graphql, schema
from .aliases import AliasIndex, get_alias_map, merge_via
from .common.parallel import run_parallel
from .common import Checkpoint, RepoCache, GitHubClient, ApiError, dir_for, endpoint, fmt, get_logger, rx
from .common.gitrepo import GitError, LazyLocal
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
    """Mines one repository. Issues and PRs come from GraphQL; commits, diffs and PR heads from a local clone.

    The REST API is only a fallback for a commit or PR diff that cannot be fetched into the clone.
    """

    def __init__(self, cfg: dict[str, Any], gh: GitHubClient, repo: dict[str, Any], aliases: AliasIndex | None = None,
                 local: Any = None):
        self.cfg, self.gh, self.repo = cfg, gh, repo
        self.aliases = aliases or AliasIndex(cfg)
        self.name = repo["full_name"]
        self.local = local if local is not None else LazyLocal(cfg, self.name, repo.get("commit_sha"))
        self.matcher = KeywordMatcher.from_cfg(cfg, cfg["stage2"]["keywords"])
        self.fields = set(cfg["stage2"]["match_fields"])
        self._commit_cache: dict[str, dict[str, Any] | None] = {}
        self._pr: dict[int, dict[str, Any] | None] = {}  # PR number -> {mergedAt, mergeCommit, baseRefOid, headRefOid, ...}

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
        """Commit message/date/parents (REST-shaped), from the clone; the REST API only if git cannot supply it."""
        if sha not in self._commit_cache:
            lc = self.local.commit(sha)
            if lc is None:
                self.local.fetch_commits([sha])
                lc = self.local.commit(sha)
            if lc is not None:
                self._commit_cache[sha] = {"sha": sha, "commit": {"message": lc["message"], "author": {"date": lc["date"]}},
                                           "parents": [{"sha": p} for p in lc["parents"]]}
            else:
                r = self.gh.get(endpoint(self.cfg, "github", "commit", repo=self.name, sha=sha))
                self._commit_cache[sha] = r["data"] if r["status"] < 400 else None  # type: ignore[assignment]
        return self._commit_cache[sha]

    def commit_files(self, sha: str) -> list[dict[str, Any]]:
        if self.local.has(sha):
            return self.local.commit_files(sha)
        c = self.commit(sha)  # REST fallback response carries the files
        return (c or {}).get("files", []) or []

    def pr_meta(self, number: int) -> dict[str, Any] | None:
        return self._pr.get(number)

    def pr_files(self, number: int) -> list[dict[str, Any]]:
        meta = self.pr_meta(number) or {}
        files = None
        if meta.get("baseRefOid") and meta.get("headRefOid"):
            files = self.local.pr_files(meta["baseRefOid"], meta["headRefOid"])
        if files is None:  # head not fetchable (or no metadata): ask the API
            files = list(self.gh.paginate(endpoint(self.cfg, "github", "pull_files", repo=self.name, number=number)))
        return files

    def pr_commits(self, number: int) -> list[str]:
        meta = self.pr_meta(number) or {}
        base, head = meta.get("baseRefOid"), meta.get("headRefOid")
        if base and head and self.local.has(base) and self.local.has(head):
            return self.local.rev_list(head, base)
        return []

    def commit_url(self, sha: str) -> str:
        return fmt(self.cfg["stage2"]["commit_url_template"], repo=self.name, sha=sha)

    def base_record(self, kind: str, ident: str, url: str) -> dict[str, Any]:
        return {
            "id": schema.item_id(self.name, kind, ident), "repo": self.name, "kind": kind, "url": url,
            "repo_commit_sha_at_mining": self.repo["commit_sha"],
        }

    def timeline_links(self, events: list[dict[str, Any]]) -> tuple[list[str], list[int]]:
        """(commit shas that closed/referenced the issue, same-repository PR numbers that cross-reference it)."""
        shas: list[str] = []
        prs: list[int] = []
        for ev in events:
            kind = ev.get("__typename")
            if kind == "ClosedEvent":
                closer = ev.get("closer") or {}
                if closer.get("__typename") == "Commit" and closer.get("oid"):
                    shas.append(closer["oid"])
            elif kind == "ReferencedEvent":
                if (ev.get("commit") or {}).get("oid"):
                    shas.append(ev["commit"]["oid"])
            elif kind == "CrossReferencedEvent":
                src = ev.get("source") or {}
                repo_full = ((src.get("repository") or {}).get("nameWithOwner") or "").lower()
                if src.get("__typename") == "PullRequest" and repo_full == self.name.lower():
                    prs.append(src["number"])
        return shas, prs

    # -- issues & PRs -------------------------------------------------------
    def mine_items(self) -> list[dict[str, Any]]:
        s2 = self.cfg["stage2"]
        skip = {r.lower() for r in s2["skip_state_reasons"]}
        nodes = [("issue", n) for n in items_graphql.list_issues(self.cfg, self.gh, self.name)]
        nodes += [("pr", n) for n in items_graphql.list_prs(self.cfg, self.gh, self.name)]
        nodes.sort(key=lambda kn: (kn[1].get("createdAt") or "", kn[1]["number"]))  # the order the REST issue listing used
        matched: list[tuple[str, dict[str, Any], list[str], list[str], dict[str, list[str]]]] = []
        for kind, it in nodes:
            if kind == "issue" and (it.get("stateReason") or "").lower() in skip:
                continue
            hits, direct, via = self.match(it.get("title") or "", it.get("body") or "", it["labels"])
            if not hits:
                continue
            if s2["max_items_per_repo"] and len(matched) >= s2["max_items_per_repo"]:
                break
            matched.append((kind, it, hits, direct, via))
        if not matched:
            return []

        # one batched round per kind of detail, then one git fetch for everything that must be local
        timelines = items_graphql.issue_timelines(self.cfg, self.gh, self.name, [it["number"] for k, it, *_ in matched if k == "issue"])
        links = {n: self.timeline_links(ev) for n, ev in timelines.items()}
        for k, it, *_ in matched:
            if k == "pr":
                self._pr[it["number"]] = it
        xref = sorted({p for _, prs in links.values() for p in prs} - set(self._pr))
        for n, meta in items_graphql.pr_details(self.cfg, self.gh, self.name, xref).items():
            self._pr[n] = meta
        merged = {n for n, m in self._pr.items() if m and m.get("mergedAt")}
        pr_items = {it["number"] for k, it, *_ in matched if k == "pr"}
        self.local.fetch_pr_heads(sorted((pr_items | set(xref)) & merged))
        self.local.fetch_commits(sorted({s for shas, _ in links.values() for s in shas}))

        out: list[dict[str, Any]] = []
        for kind, it, hits, direct, via in matched:
            if kind == "pr":
                out.append(self.mine_pr(it, hits, direct, via))
            else:
                shas, prs = links.get(it["number"], ([], []))
                out.append(self.mine_issue(it, shas, [p for p in prs if p in merged], hits, direct, via))
        return out

    def mine_pr(self, it: dict[str, Any], hits: list[str], direct: list[str], via: dict[str, list[str]]) -> dict[str, Any]:
        num = it["number"]
        rec = self.base_record(schema.KIND_PR, str(num), it["url"])
        shas = self.pr_commits(num)
        merge_sha = (it.get("mergeCommit") or {}).get("oid")
        if merge_sha:
            shas.append(merge_sha)
        files = restrict_files(self.cfg, self.repo, self.pr_files(num), self.aliases)
        rec.update({
            "number": num, "title": it.get("title"), "body": it.get("body") or "", "labels": it["labels"],
            "created_at": it.get("createdAt"), "closed_at": it.get("closedAt"), "merged_at": it.get("mergedAt"),
            "matched_keywords": hits, "matched_keywords_direct": direct, "matched_via_alias": via,
            "linked_shas": sorted(set(shas)), "linked_prs": [], "linked_issues": closing_refs(self.cfg, (it.get("title") or "") + "\n" + (it.get("body") or "")),
            "merge_commit_sha": merge_sha, "files": files,
            "commit_messages": [], "commit_dates": [],
        })
        return rec

    def mine_issue(self, it: dict[str, Any], shas: list[str], prs: list[int], hits: list[str], direct: list[str],
                   via: dict[str, list[str]]) -> dict[str, Any]:
        num = it["number"]
        rec = self.base_record(schema.KIND_ISSUE, str(num), it["url"])
        shas = list(shas)
        files: list[dict[str, Any]] = []
        for pn in sorted(set(prs)):
            files += self.pr_files(pn)
            merge_sha = ((self.pr_meta(pn) or {}).get("mergeCommit") or {}).get("oid")
            if merge_sha:
                shas.append(merge_sha)
            shas += self.pr_commits(pn)
        if not files:
            for sha in sorted(set(shas)):
                files += self.commit_files(sha)
        rec.update({
            "number": num, "title": it.get("title"), "body": it.get("body") or "", "labels": it["labels"],
            "created_at": it.get("createdAt"), "closed_at": it.get("closedAt"), "merged_at": None,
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
        pages = s2["commit_scan_max_pages"]
        limit = pages * self.cfg["github"]["per_page"] if pages else None  # keeps "pages of per_page commits" semantics
        for c in self.local.log(self.repo["commit_sha"], limit):
            sha = c["sha"]
            if sha in already_linked or (s2["skip_merge_commits"] and len(c["parents"]) > 1):
                continue
            msg = c["message"]
            hits, direct, via = self.keyword_hits(msg)
            if not hits:
                continue
            files = restrict_files(self.cfg, self.repo, self.local.commit_files(sha), self.aliases)
            if not any(f["language"] == schema.LANG_RUST for f in files):
                continue  # must touch PyO3 files
            first = msg.split("\n", 1)
            rec = self.base_record(schema.KIND_COMMIT, sha, self.commit_url(sha))
            rec.update({
                "number": None, "title": first[0], "body": first[1].strip() if len(first) > 1 else "", "labels": [],
                "created_at": c["date"], "closed_at": None, "merged_at": None,
                "matched_keywords": hits, "matched_keywords_direct": direct, "matched_via_alias": via,
                "linked_shas": [sha], "linked_prs": [],
                "linked_issues": closing_refs(self.cfg, msg), "files": files,
                "commit_messages": [msg], "commit_dates": [c["date"]],
            })
            out.append(rec)
        return out

    def run(self) -> list[dict[str, Any]]:
        self.local.has(self.repo["commit_sha"])  # clone first (history is always scanned): a repo that cannot be cloned fails before spending API quota
        items = self.mine_items()
        linked = {s for r in items for s in r["linked_shas"]}
        commits = self.mine_commits(linked)
        # attach commit messages/timestamps for linked SHAs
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
    gh = gh or GitHubClient(cfg)
    repos = read_jsonl(interim / "repos.jsonl")
    out_path = interim / "candidates.jsonl"
    ck = Checkpoint(interim / "stage2.checkpoint.json", resume=resume)
    rcache = RepoCache(cfg, refresh=refresh, refresh_repos=refresh_repos)
    alias_path = interim / "repo_aliases.jsonl"
    if not resume:
        out_path.unlink(missing_ok=True)
        alias_path.unlink(missing_ok=True)
    todo = [r for r in repos if not ck.is_done(r["full_name"].lower())]
    order = {r["full_name"].lower(): i for i, r in enumerate(repos)}
    finished = 0

    def mine(repo: dict[str, Any]):
        """Worker (I/O only): returns (candidates, alias map, alias meta) or None on a transient failure."""
        local = LazyLocal(cfg, repo["full_name"], repo.get("commit_sha"))  # cloned only if something needs it
        try:
            amap, ameta = get_alias_map(cfg, local, rcache, repo)
            hit = rcache.get("stage2", repo["full_name"])
            if hit is not None:
                return hit["candidates"], amap, ameta
            recs = RepoMiner(cfg, gh, repo, AliasIndex(cfg, amap), local=local).run()
            rcache.put("stage2", repo["full_name"], {"candidates": recs, "repo_commit_sha": repo.get("commit_sha")})
            return recs, amap, ameta
        except ApiError as exc:
            log.error("stage2: %s failed (%s); will retry on resume", repo["full_name"], exc.status)
            return None
        except GitError as exc:
            log.error("stage2: %s failed (%s); will retry on resume", repo["full_name"], exc)
            return None
        finally:
            if cfg["git"]["delete_after_mining"] and local.touched:
                local.local().remove()

    def record(repo: dict[str, Any], res) -> None:
        """Caller thread: shared writes happen here, one repo at a time."""
        nonlocal finished
        if res is None:
            return
        recs, amap, ameta = res
        append_jsonl(out_path, recs)
        if amap or ameta.get("parse_error_files"):
            append_jsonl(alias_path, [{"repo": repo["full_name"], "aliases": amap, "meta": ameta}])
        ck.mark_done(repo["full_name"].lower())
        finished += 1
        log.info("stage2: [%d/%d] %s (%s stars) -> %d candidates", finished, len(todo), repo["full_name"], repo.get("stars", "?"), len(recs))

    run_parallel(todo, mine, cfg["parallel"]["workers"]["stage2"], record)
    seen, rows = set(), []
    for r in read_jsonl(out_path):
        if r["id"] not in seen:
            seen.add(r["id"])
            rows.append(r)
    rows.sort(key=lambda r: order.get(r["repo"].lower(), len(order)))  # repo order, independent of completion order
    write_jsonl(out_path, rows)
    rcache.write_stats("stage2", interim)
    rcache.write_stats("aliases", interim)
    aliased = sum(1 for r in rows if r.get("matched_via_alias"))
    return {"candidates": len(rows), "candidates_matched_via_alias": aliased, **rcache.stats("stage2")}


if __name__ == "__main__":
    from .common.cli import stage_main

    raise SystemExit(stage_main(run, cached=True))
