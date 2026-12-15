"""Offline end-to-end run with a mocked GitHub/crates.io transport and a fake LLM (no network, no tokens)."""
import csv
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from pipeline import provenance, stage1_repos, stage2_mine, stage3_filter, stage4_classify, stage5_validate
from tests.gitworld import Upstream
from tests.transport import transport_for
from pipeline.common import DiskCache, GitHubClient, HttpClient, read_jsonl
from tests.test_common import Resp

CARGO = '[package]\nname = "fastlib"\n[dependencies]\npyo3 = "0.22"\n'
LIB0 = "use pyo3::prelude::*;\n#[pymethods]\n    fn get(&self) -> u32 {\n    1\n}\n"
LIB1 = "use pyo3::prelude::*;\n#[pymethods]\n    fn get(slf: PyRef<'_, Self>) -> u32 {\n    1\n}\n"  # the PyRef fix
RUN0, RUN1 = "fn run(py: Python<'_>) {\n", "fn run(py: Python<'_>) { py.allow_threads(|| {}) \n"
_UPSTREAMS: dict[str, dict[str, str]] = {}


def ensure_fastlib(cfg):
    """Create (once per test) the real git history that stands in for github.com/alice/fastlib; returns its shas."""
    root = Path(cfg["paths"]["raw_dir"]).parent / "upstream"
    if str(root) not in _UPSTREAMS:
        up = Upstream(root)
        up.init("alice/fastlib")
        r = "alice/fastlib"
        sh = {"c0": up.commit(r, "initial", {"Cargo.toml": CARGO, "src/lib.rs": LIB0, "src/run.rs": RUN0,
                                              "python/fastlib/__init__.py": "x\n", "README.md": "hi\n"})}
        up.branch(r, "pr2", sh["c0"])
        sh["c2"] = up.commit(r, "fix borrow", {"src/lib.rs": LIB1, "python/fastlib/__init__.py": "y\n", "docs/x.md": "d\n"})
        up.ref(r, "refs/pull/2/head", sh["c2"])
        up.checkout(r, "main")
        sh["m2"] = up.commit(r, "Merge fix", {"src/lib.rs": LIB1, "python/fastlib/__init__.py": "y\n", "docs/x.md": "d\n"})
        sh["abc"] = up.commit(r, "Release GIL during long call", {"src/run.rs": RUN1})
        sh["def"] = up.commit(r, "update sync docs", {"README.md": "hi there\n"})
        _UPSTREAMS[str(root)] = sh
    cfg["git"]["clone_url_template"] = Upstream(root).url_template
    return _UPSTREAMS[str(root)]


def repo_node(name, sha, stars=50, fork=False, last="2025-03-01T00:00:00Z"):
    return {"nameWithOwner": name, "url": f"https://github.com/{name}", "stargazerCount": stars, "isFork": fork,
            "isArchived": False, "isPrivate": False,
            "defaultBranchRef": {"name": "main", "target": {"oid": sha, "committedDate": last}},
            "languages": {"edges": [{"size": 10, "node": {"name": "Rust"}}, {"size": 5, "node": {"name": "Python"}}]}}


def issue_node(number, title, body="", labels=(), created="2024-02-01T00:00:00Z", state_reason="COMPLETED", extra=None):
    return {"id": f"I_{number}", "number": number, "title": title, "body": body, "url": f"https://github.com/alice/fastlib/issues/{number}",
            "createdAt": created, "closedAt": "2024-02-03T00:00:00Z", "stateReason": state_reason,
            "labels": {"nodes": [{"name": l} for l in labels]}, **(extra or {})}


ISSUES = [
    issue_node(1, "PyRef borrow panics", "BorrowMutError raised"),
    issue_node(3, "Update readme", "typo", created="2024-02-04T00:00:00Z"),
    issue_node(4, "unsafe wording in docs", labels=["docs"], created="2024-03-01T00:00:00Z"),
    issue_node(5, "pickle support", state_reason="NOT_PLANNED", created="2024-03-05T00:00:00Z"),
]
TIMELINES = {1: [{"__typename": "CrossReferencedEvent",
                  "source": {"__typename": "PullRequest", "number": 2, "repository": {"nameWithOwner": "alice/fastlib"}}}]}


class FakeWorld:
    """Fake GitHub: search + GraphQL + crates.io. Commits, diffs and files come from the real local git repository."""

    def __init__(self, shas):
        self.calls = 0
        self.paths = []
        self.shas = shas
        self.nodes = {"alice/fastlib": repo_node("alice/fastlib", shas["def"]), "bob/oldlib": repo_node("bob/oldlib", shas["def"], stars=3),
                      "carol/forked": repo_node("carol/forked", shas["def"], fork=True)}
        self.prs = [{"id": "PR_2", "number": 2, "title": "Fix BorrowMutError in PyRefMut", "body": "Fixes #1",
                     "url": "https://github.com/alice/fastlib/pull/2", "createdAt": "2024-02-02T00:00:00Z",
                     "closedAt": "2024-02-03T00:00:00Z", "labels": {"nodes": []}, "mergedAt": "2024-02-03T00:00:00Z",
                     "baseRefOid": shas["c0"], "headRefOid": shas["c2"], "mergeCommit": {"oid": shas["m2"]}}]

    def graphql(self, query, v):
        if "orderBy" in query:  # stage 2 listing (one page)
            conn = "issues" if "issues(" in query else "pullRequests"
            nodes = ISSUES if conn == "issues" else self.prs
            return {"data": {"repository": {conn: {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}}
        if "timelineItems" in query:  # stage 2 timelines, aliased i<N>
            nums = [int(n) for n in re.findall(r"\bi(\d+): issue", query)]
            return {"data": {"repository": {f"i{n}": {"id": f"I_{n}", "number": n, "timelineItems": {
                "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": TIMELINES.get(n, [])}} for n in nums}}}
        if "pullRequest(number" in query:  # stage 2 PR details, aliased p<N>
            nums = [int(n) for n in re.findall(r"\bp(\d+): pullRequest", query)]
            by = {p["number"]: p for p in self.prs}
            return {"data": {"repository": {f"p{n}": by.get(n) for n in nums}}}
        data = {}  # stage 1 metadata
        for k in v:
            if k.startswith("o"):
                i = k[1:]
                data[f"r{i}"] = self.nodes.get(f"{v['o'+i]}/{v['n'+i]}")
        return {"data": data}

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls += 1
        self.paths.append(url.split("/", 3)[-1])
        params = params or {}
        if url == "https://crates.io/api/v1/crates/pyo3/reverse_dependencies":
            return Resp(200, {"dependencies": [{"version_id": 1, "req": "^0.22"}, {"version_id": 2, "req": "^0.21"}],
                              "versions": [{"id": 1, "crate": "fastlib"}, {"id": 2, "crate": "oldlib"}], "meta": {"total": 2}})
        if url == "https://crates.io/api/v1/crates/fastlib":
            return Resp(200, {"crate": {"repository": "https://github.com/alice/fastlib"}})
        if url == "https://crates.io/api/v1/crates/oldlib":
            return Resp(200, {"crate": {"repository": "https://github.com/bob/oldlib"}})
        if url.endswith("/search/code"):
            return Resp(200, {"items": [{"repository": {"full_name": "carol/forked"}}, {"repository": {"full_name": "alice/fastlib"}}]})
        if url.endswith("/graphql"):
            return Resp(200, self.graphql(json["query"], json["variables"]))
        m = re.search(r"repos/alice/fastlib/(.*)$", url)
        if not m:
            return Resp(404, {"message": "nf"})
        path = m.group(1)
        if path.startswith("git/trees/"):
            return Resp(200, {"tree": [{"type": "blob", "path": p} for p in ("Cargo.toml", "src/lib.rs", "python/fastlib/__init__.py")]})
        if path == "contents/Cargo.toml":
            return Resp(200, None, text=CARGO)
        return Resp(404, {"message": path})  # everything else must come from git, not the REST API


class FakeLLM:
    def __init__(self):
        self.n = 0

    def __call__(self, messages):
        self.n += 1
        user = messages[1]["content"]
        if "allow_threads" in user:  # the commit bug: model invents a category every time
            return json.dumps({"category": "brand_new", "sub_category": None, "confidence": "high", "justification": "x.",
                               "proposed_category": {"name": "brand_new", "description": "d"}}), "gpt-test-1"
        return json.dumps({"category": "category_a", "sub_category": "sub_a1", "confidence": "medium",
                           "justification": 'The fix switches to "PyRef<\'_, Self>".', "other_reason": ""}), "gpt-test-1"


def run_all(cfg, resume=False, llm=None):
    world = FakeWorld(ensure_fastlib(cfg))
    gh = GitHubClient(cfg, transport=transport_for(world))
    crates = HttpClient(cfg["crates_io"]["api_url"], cache=DiskCache(Path(cfg["paths"]["raw_dir"]) / "crates"), session=world)
    out = {"s1": stage1_repos.run(cfg, resume, gh=gh, crates=crates), "s2": stage2_mine.run(cfg, resume, gh=gh),
           "s3": stage3_filter.run(cfg, resume), "s4": stage4_classify.run(cfg, resume, llm=llm or FakeLLM()),
           "s5": stage5_validate.run(cfg, resume)}
    return out, world


def read(p):
    with open(p, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def test_offline_pipeline_end_to_end(cfg):
    counts, world = run_all(cfg)
    assert counts["s1"] == {"repos_found": 3, "repos_included": 1, "repos_included_unpublished": 0,
                                "repos_excluded": 2, "cache_hits": 0, "fresh_fetches": 3}
    repo = read_jsonl(Path(cfg["paths"]["interim_dir"]) / "repos.jsonl")[0]
    assert repo["discovery_sources"] == ["code_search", "crates.io"]
    assert repo["stars"] == 50
    assert {r["full_name"]: r["stars"] for r in read_jsonl(Path(cfg["paths"]["interim_dir"]) / "repos_excluded.jsonl")} == {"bob/oldlib": 3, "carol/forked": 50}
    assert repo["published_on_crates_io"] is True and repo["crate_names"] == ["fastlib"]
    assert counts["s2"]["candidates"] == 4  # issue 1, PR 2, issue 4, keyword commit abc
    assert counts["s3"] == {"candidates": 4, "deduplicated_bugs": 3, "filtered_kept": 2, "filtered_excluded": 1}
    assert counts["s4"] == {"classified": 2, "unclassified_other": 1}
    assert counts["s5"] == {"validation_sample": 2}

    final = Path(cfg["paths"]["final_dir"])
    reasons = {r["candidate_id"] or r["repo"]: r["reason"] for r in read(final / "exclusions.csv")}
    assert "fork" in reasons["carol/forked"] and "stars" in reasons["bob/oldlib"]
    assert "no fix diff" in reasons["alice/fastlib#issue-4"]
    stars = {r["candidate_id"] or r["repo"]: r["repo_stars"] for r in read(final / "exclusions.csv")}
    assert stars["bob/oldlib"] == "3" and stars["alice/fastlib#issue-4"] == "50"  # repo-, candidate- and bug-level rows
    assert "merged into alice/fastlib#pr-2" in reasons["alice/fastlib#issue-1"]

    bugs = {b["bug_id"]: b for b in read(final / "bugs.csv")}
    pr = bugs["alice/fastlib#pr-2"]
    assert pr["category"] == "category_a" and pr["sub_category"] == "sub_a1" and pr["confidence"] == "medium"
    assert pr["repo_stars"] == "50" and "issues/1" in pr["issue_urls"] and pr["repo_commit_sha_at_mining"] == ensure_fastlib(cfg)["def"]
    com = bugs[f"alice/fastlib#commit-{ensure_fastlib(cfg)['abc']}"]
    assert com["category"] == "unclassified/other" and com["classifier_model_served"] == "gpt-test-1"
    assert [r["proposed_category"] for r in read(final / "proposed_categories.csv")] == ["brand_new"]

    sample = read(final / "validation_sample.csv")
    assert set(sample[0]) >= {"labeller1_category", "labeller2_category"} and "category" not in sample[0]
    assert all(not r["labeller1_category"] for r in sample)

    prov_path = provenance.write(cfg, {"stages_run": "all"})
    prov = json.loads(prov_path.read_text())
    assert prov["researcher"] == "jpksh90" and prov["seed"] == 42
    assert prov["counts"]["stage4_classified"] == 2 and prov["repos"][0]["commit_sha"] == ensure_fastlib(cfg)["def"]
    assert prov["classifier"]["models_served"] == ["gpt-test-1"] and prov["classifier"]["prompt_sha256"]
    assert set(prov["pipeline_code"]) == {"commit", "branch", "dirty"}


def test_resume_skips_completed_work(cfg):
    run_all(cfg)
    llm = FakeLLM()
    counts, world = run_all(cfg, resume=True, llm=llm)
    assert llm.n == 0  # nothing reclassified
    assert counts["s4"]["classified"] == 2 and counts["s2"]["candidates"] == 4
    # per-repo work comes from checkpoints / the repo cache; only discovery searches are re-issued (no GitHub response cache)
    assert world.paths and all(p.startswith(("search/code", "search/repositories")) for p in world.paths)


def test_stage4_resumes_mid_run(cfg):
    run_all(cfg)
    interim = Path(cfg["paths"]["interim_dir"])
    # simulate crash after the first batch: keep only first classified row and checkpoint
    rows = [json.loads(l) for l in (interim / "classified.jsonl").read_text().splitlines()]
    (interim / "classified.jsonl").write_text(json.dumps(rows[0]) + "\n")
    ck = json.loads((interim / "stage4.checkpoint.json").read_text())
    ck["done"] = [rows[0]["bug_id"]]
    (interim / "stage4.checkpoint.json").write_text(json.dumps(ck))
    llm = FakeLLM()
    out = stage4_classify.run(cfg, resume=True, llm=llm)
    assert llm.n >= 1 and out["classified"] == 2


def test_stage4_refuses_resume_after_scheme_change(cfg, tmp_path):
    run_all(cfg)
    alt = tmp_path / "cats.yaml"
    alt.write_text("categories:\n  - name: other_scheme\n    description: d\n")
    cfg["paths"]["categories_file"] = str(alt)
    with pytest.raises(RuntimeError):
        stage4_classify.run(cfg, resume=True, llm=FakeLLM())


def test_run_py_cli_help():
    root = Path(__file__).resolve().parent.parent
    r = subprocess.run([sys.executable, "run.py", "--help"], cwd=root, capture_output=True, text=True)
    assert r.returncode == 0 and "--resume" in r.stdout
