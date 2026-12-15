import re

import pytest

from pipeline import items_graphql as ig
from pipeline import stage2_mine
from pipeline.common import ApiError
from pipeline.common.gitrepo import GitError, LazyLocal, LocalRepo
from pipeline.common.jsonl import read_jsonl, write_jsonl
from tests.gitworld import Upstream

PAGE_END = {"hasNextPage": False, "endCursor": None}


class PagedGH:
    """GraphQL stub that serves `issues` in pages of 2 using the cursor the client sends back."""

    def __init__(self, n):
        self.nodes = [{"id": f"I{i}", "number": i, "title": f"t{i}", "body": "", "url": "u", "createdAt": "x", "closedAt": "y",
                       "labels": {"nodes": [{"name": "bug"}]}} for i in range(1, n + 1)]
        self.queries = []

    def graphql(self, query, variables=None):
        self.queries.append((query, variables))
        start = int((variables or {}).get("after") or 0)
        chunk = self.nodes[start : start + 2]
        more = start + 2 < len(self.nodes)
        return {"data": {"repository": {"issues": {"pageInfo": {"hasNextPage": more, "endCursor": str(start + 2)}, "nodes": chunk}}}}


def test_listing_follows_cursors_and_flattens_labels(cfg):
    gh = PagedGH(5)
    items = list(ig.list_issues(cfg, gh, "o/r"))
    assert [i["number"] for i in items] == [1, 2, 3, 4, 5] and items[0]["labels"] == ["bug"]
    assert len(gh.queries) == 3
    q = gh.queries[0][0]
    assert "states: [CLOSED]" in q and "orderBy: {field: CREATED_AT, direction: ASC}" in q and "stateReason" in q


def test_timeline_batches_and_follows_long_timelines(cfg):
    cfg["stage2"]["graphql"]["batch_size"] = 2
    ev = lambda sha: {"__typename": "ReferencedEvent", "commit": {"oid": sha}}
    seen = []

    class GH:
        def graphql(self, query, variables=None):
            seen.append(query)
            if "node(id" in query:  # the follow-up page of issue 1's timeline
                return {"data": {"node": {"timelineItems": {"pageInfo": PAGE_END, "nodes": [ev("b")]}}}}
            nums = [int(n) for n in re.findall(r"\bi(\d+): issue", query)]
            return {"data": {"repository": {f"i{n}": {"id": f"I{n}", "number": n, "timelineItems": {
                "pageInfo": {"hasNextPage": n == 1, "endCursor": "c"}, "nodes": [ev(f"s{n}")]}} for n in nums}}}

    out = ig.issue_timelines(cfg, GH(), "o/r", [3, 1, 2])
    assert [e["commit"]["oid"] for e in out[1]] == ["s1", "b"] and out[2][0]["commit"]["oid"] == "s2" and set(out) == {1, 2, 3}
    assert sum("node(id" not in q for q in seen) == 2  # 3 issues, batch size 2


def test_pr_details_missing_pr_is_none(cfg):
    class GH:
        def graphql(self, query, variables=None):
            return {"data": {"repository": {"p1": {"number": 1, "mergedAt": "t"}, "p2": None}}}

    assert ig.pr_details(cfg, GH(), "o/r", [1, 2]) == {1: {"number": 1, "mergedAt": "t"}, 2: None}


# ---- RepoMiner fallbacks and failure handling
@pytest.fixture
def upstream(cfg, tmp_path):
    up = Upstream(tmp_path / "up")
    cfg["git"]["clone_url_template"] = up.url_template
    up.init("a/b")
    sha = up.commit("a/b", "init", {"src/lib.rs": "use pyo3::prelude::*;\n#[pymethods]\nfn a() {}\n"})
    return up, {"full_name": "a/b", "commit_sha": sha, "default_branch": "main", "pyo3_manifests": []}


def test_pr_files_fall_back_to_rest_when_head_cannot_be_fetched(cfg, upstream):
    up, repo = upstream
    calls = []

    class GH:
        def paginate(self, path, params=None, **kw):
            calls.append(path)
            return iter([{"filename": "src/lib.rs", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+PyRef"}])

    miner = stage2_mine.RepoMiner(cfg, GH(), repo)
    miner._pr[7] = {"baseRefOid": repo["commit_sha"], "headRefOid": "f" * 40}  # head that no remote can serve
    files = miner.pr_files(7)
    assert calls == ["repos/a/b/pulls/7/files"] and files[0]["filename"] == "src/lib.rs"


def test_commit_falls_back_to_rest_only_when_git_lacks_it(cfg, upstream):
    up, repo = upstream
    calls = []

    class GH:
        def get(self, path, params=None, **kw):
            calls.append(path)
            return {"status": 200, "data": {"sha": "f" * 40, "commit": {"message": "m", "author": {"date": "d"}}, "files": [{"filename": "x.rs"}]}}

    miner = stage2_mine.RepoMiner(cfg, GH(), repo)
    assert miner.commit(repo["commit_sha"])["commit"]["message"] == "init" and calls == []  # served by the clone
    assert miner.commit("f" * 40)["commit"]["message"] == "m" and len(calls) == 1             # unknown to git -> REST
    assert miner.commit_files("f" * 40) == [{"filename": "x.rs"}]


def test_failed_clone_leaves_repo_pending_for_resume(cfg, tmp_path):
    cfg["git"]["clone_url_template"] = f"file://{tmp_path}/missing/{{repo}}"
    from pipeline.common import dir_for

    interim = dir_for(cfg, "interim")
    write_jsonl(interim / "repos.jsonl", [{"full_name": "a/b", "commit_sha": "0" * 40, "default_branch": "main", "pyo3_manifests": []}])

    class GH:
        def graphql(self, query, variables=None):
            raise AssertionError("must not be reached")

    out = stage2_mine.run(cfg, resume=False, gh=GH())
    assert out["candidates"] == 0
    assert not (interim / "stage2.checkpoint.json").exists() or "a/b" not in (interim / "stage2.checkpoint.json").read_text()


def test_delete_after_mining_removes_the_clone(cfg, upstream):
    up, repo = upstream
    cfg["git"]["delete_after_mining"] = True
    from pipeline.common import dir_for

    write_jsonl(dir_for(cfg, "interim") / "repos.jsonl", [repo])

    class GH:
        def graphql(self, query, variables=None):
            if "orderBy" in query:
                conn = "issues" if "issues(" in query else "pullRequests"
                return {"data": {"repository": {conn: {"pageInfo": PAGE_END, "nodes": []}}}}
            return {"data": {"repository": {}}}

    stage2_mine.run(cfg, resume=False, gh=GH())
    assert not LocalRepo(cfg, "a/b").path.exists()


def test_lazy_local_does_not_clone_until_used(cfg, upstream):
    up, repo = upstream
    lazy = LazyLocal(cfg, "a/b", repo["commit_sha"])
    assert not lazy.touched and not LocalRepo(cfg, "a/b").path.exists()
    assert lazy.has(repo["commit_sha"]) and lazy.touched
