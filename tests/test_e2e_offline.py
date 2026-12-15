"""Offline end-to-end run with a mocked GitHub/crates.io transport and a fake LLM (no network, no tokens)."""
import csv
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from pipeline import provenance, stage1_repos, stage2_mine, stage3_filter, stage4_classify, stage5_validate
from tests.transport import transport_for
from pipeline.common import DiskCache, GitHubClient, HttpClient, read_jsonl
from tests.test_common import Resp

RUST_PATCH = "@@ -1,3 +1,4 @@\n #[pymethods]\n-    fn get(&self) -> u32 {\n+    fn get(slf: PyRef<'_, Self>) -> u32 {"
THREAD_PATCH = "@@ -1 +1 @@\n-fn run(py: Python<'_>) {\n+fn run(py: Python<'_>) { py.allow_threads(|| {}) "
PY_PATCH = "@@ -1 +1 @@\n-x\n+y"
CARGO = '[package]\nname = "fastlib"\n[dependencies]\npyo3 = "0.22"\n'


def repo_node(name, stars=50, fork=False, last="2025-03-01T00:00:00Z"):
    return {"nameWithOwner": name, "url": f"https://github.com/{name}", "stargazerCount": stars, "isFork": fork,
            "isArchived": False, "isPrivate": False,
            "defaultBranchRef": {"name": "main", "target": {"oid": "sha-" + name.split("/")[1], "committedDate": last}},
            "languages": {"edges": [{"size": 10, "node": {"name": "Rust"}}, {"size": 5, "node": {"name": "Python"}}]}}


NODES = {"alice/fastlib": repo_node("alice/fastlib"), "bob/oldlib": repo_node("bob/oldlib", stars=3),
         "carol/forked": repo_node("carol/forked", fork=True)}


def commit_obj(sha, msg, files):
    return {"sha": sha, "html_url": f"https://github.com/alice/fastlib/commit/{sha}",
            "commit": {"message": msg, "author": {"date": "2024-06-01T00:00:00Z"}}, "files": files, "parents": [{}]}


COMMITS = {
    "c2": commit_obj("c2", "fix borrow", []), "m2": commit_obj("m2", "Merge fix", []),
    "abc": commit_obj("abc", "Release GIL during long call", [{"filename": "src/lib.rs", "patch": THREAD_PATCH, "status": "modified"}]),
    "def": commit_obj("def", "update sync docs", [{"filename": "README.md", "patch": "+docs", "status": "modified"}]),
}
ISSUES = [
    {"number": 1, "title": "PyRef borrow panics", "body": "BorrowMutError raised", "labels": [], "state": "closed",
     "html_url": "https://github.com/alice/fastlib/issues/1", "created_at": "2024-02-01T00:00:00Z", "closed_at": "2024-02-03T00:00:00Z"},
    {"number": 2, "title": "Fix BorrowMutError in PyRefMut", "body": "Fixes #1", "labels": [], "state": "closed",
     "html_url": "https://github.com/alice/fastlib/pull/2", "created_at": "2024-02-02T00:00:00Z", "closed_at": "2024-02-03T00:00:00Z",
     "pull_request": {"merged_at": "2024-02-03T00:00:00Z"}},
    {"number": 3, "title": "Update readme", "body": "typo", "labels": [], "state": "closed", "html_url": "x"},
    {"number": 4, "title": "unsafe wording in docs", "body": "", "labels": [{"name": "docs"}], "state": "closed",
     "html_url": "https://github.com/alice/fastlib/issues/4", "created_at": "2024-03-01T00:00:00Z", "closed_at": "2024-03-02T00:00:00Z"},
    {"number": 5, "title": "pickle support", "body": "", "labels": [], "state": "closed", "state_reason": "not_planned", "html_url": "y"},
]


class FakeWorld:
    def __init__(self):
        self.calls = 0
        self.paths = []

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
            v = json_vars = json["variables"]
            data = {}
            for k in v:
                if k.startswith("o"):
                    i = k[1:]
                    data[f"r{i}"] = NODES.get(f"{v['o'+i]}/{v['n'+i]}")
            return Resp(200, {"data": data})
        m = re.search(r"repos/alice/fastlib/(.*)$", url)
        if not m:
            return Resp(404, {"message": "nf"})
        path = m.group(1)
        if path.startswith("git/trees/"):
            return Resp(200, {"tree": [{"type": "blob", "path": p} for p in ("Cargo.toml", "src/lib.rs", "python/fastlib/__init__.py")]})
        if path == "contents/Cargo.toml":
            return Resp(200, None, text=CARGO)
        if path == "issues":
            return Resp(200, ISSUES)
        if path == "issues/1/timeline":
            return Resp(200, [{"event": "cross-referenced", "source": {"issue": {"number": 2, "pull_request": {}, "repository": {"full_name": "alice/fastlib"}}}}])
        if path.startswith("issues/") and path.endswith("/timeline"):
            return Resp(200, [])
        if path == "pulls/2":
            return Resp(200, {"merged_at": "2024-02-03T00:00:00Z", "merge_commit_sha": "m2"})
        if path == "pulls/2/commits":
            return Resp(200, [{"sha": "c2"}])
        if path == "pulls/2/files":
            return Resp(200, [{"filename": "src/lib.rs", "patch": RUST_PATCH, "status": "modified"},
                              {"filename": "python/fastlib/__init__.py", "patch": PY_PATCH, "status": "modified"},
                              {"filename": "docs/x.md", "patch": "+d"}])
        if path == "commits":
            return Resp(200, [{"sha": s, "parents": [{}], "html_url": COMMITS[s]["html_url"], "commit": COMMITS[s]["commit"]}
                              for s in ("m2", "abc", "def")])
        if path.startswith("commits/"):
            sha = path.split("/")[1]
            return Resp(200, COMMITS[sha]) if sha in COMMITS else Resp(404, {})
        return Resp(404, {"message": path})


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
    world = FakeWorld()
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
    assert pr["repo_stars"] == "50" and "issues/1" in pr["issue_urls"] and pr["repo_commit_sha_at_mining"] == "sha-fastlib"
    com = bugs["alice/fastlib#commit-abc"]
    assert com["category"] == "unclassified/other" and com["classifier_model_served"] == "gpt-test-1"
    assert [r["proposed_category"] for r in read(final / "proposed_categories.csv")] == ["brand_new"]

    sample = read(final / "validation_sample.csv")
    assert set(sample[0]) >= {"labeller1_category", "labeller2_category"} and "category" not in sample[0]
    assert all(not r["labeller1_category"] for r in sample)

    prov_path = provenance.write(cfg, {"stages_run": "all"})
    prov = json.loads(prov_path.read_text())
    assert prov["researcher"] == "jpksh90" and prov["seed"] == 42
    assert prov["counts"]["stage4_classified"] == 2 and prov["repos"][0]["commit_sha"] == "sha-fastlib"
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
