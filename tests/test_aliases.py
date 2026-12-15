"""Alias-aware matching: aliases of PyO3 types are resolved from repo sources and expand keyword/marker matching."""
import copy
import re

import pytest
import yaml

from pipeline import aliases as al
from pipeline import stage2_mine, stage3_filter
from pipeline.common import ConfigError, load_config
from pipeline.common.config import validate_config
from pipeline.common.jsonl import read_jsonl, write_jsonl

LIB_RS = """
use pyo3::prelude::*;
use pyo3::{Bound as B, Python as Py3};
use pyo3::Py as P;
// type Ghost = Py<PyDict>;
type Handle = Py<PyDict>;
type Wrapped = Handle;
type Result<T> = PyResult<T>;
type A = B2; type B2 = A;
type Plain = Vec<u8>;
struct Guard<'py>(pub PyRefMut<'py, Counter>);
impl Deref for X { type Target = PyAny; }
"""


def defs(cfg, src=LIB_RS):
    return [(a, r, "src/lib.rs") for a, r in al.extract_definitions(cfg, src)]


def test_extract_and_resolve_aliases(cfg):
    m = al.resolve(cfg, defs(cfg))
    assert m["Handle"]["keywords"] == ["Py<T>"] and m["Handle"]["depth"] == 1
    assert m["Wrapped"]["depth"] == 2 and m["Wrapped"]["via"] == ["Handle"]       # transitive
    assert m["B"]["keywords"] == ["Bound"] and m["Py3"]["keywords"] == ["Python<'py>"]  # use ... as inside braces
    assert m["P"]["keywords"] == ["Py<T>"]
    assert m["Result"]["markers"] == ["PyResult"]
    assert set(m["Guard"]["keywords"]) == {"PyRefMut", "borrow"}                   # newtype
    assert not {"Ghost", "A", "B2", "Plain", "Target"} & set(m)                      # comment, cycle, non-pyo3, ignore_names


def test_max_depth_limits_chains(cfg):
    cfg["aliases"]["max_depth"] = 1
    m = al.resolve(cfg, defs(cfg))
    assert "Handle" in m and "Wrapped" not in m


def test_index_text_vs_diff_and_builtin(cfg):
    idx = al.AliasIndex(cfg, al.resolve(cfg, defs(cfg)))
    assert idx.keyword_hits("crash when dropping Handle", "text") == {"Py<T>": ["Handle"]}
    assert idx.keyword_hits("PyObject leaked", "text") == {"Py<T>": ["PyObject"]}     # built-in equivalence
    assert idx.keyword_hits("Result of the call", "text") == {}                      # too generic for prose...
    assert idx.marker_hits("fn f() -> Result<u8>", ["PyResult"], "diff") == {"PyResult": ["Result"]}  # ...but fine in diffs
    assert idx.keyword_hits("HandleX and xHandle", "text") == {}                      # word boundaries


def test_disabled_index_finds_nothing(cfg):
    cfg["aliases"]["enabled"] = False
    idx = al.AliasIndex(cfg, al.resolve(cfg, defs(cfg)))
    assert idx.keyword_hits("PyObject Handle") == {} and idx.marker_hits("Handle", ["Py<"]) == {}


# ---- stage 3
def rustfile(patch):
    return {"filename": "src/lib.rs", "language": "rust", "patch": patch}


def test_stage3_alias_only_binding_and_boundary(cfg):
    idx = al.AliasIndex(cfg, al.resolve(cfg, defs(cfg)))
    cfg["stage3"]["boundary_keywords_in_text_or_diff"] = ["Py<T>"]
    b = {"files": [rustfile("+fn f(h: Handle) -> Result<()> { h.use_it() }")], "text": "cosmetic", "commit_messages": []}
    why, ev = stage3_filter.evaluate_bug(cfg, b)
    assert why is not None                                   # literal matching misses it
    why, ev = stage3_filter.evaluate_bug(cfg, b, idx)
    assert why is None, why
    assert ev["binding_markers_via_alias"]["PyResult"] == ["Result"]


def test_stage3_boundary_keyword_via_alias(cfg):
    idx = al.AliasIndex(cfg, al.resolve(cfg, defs(cfg)))
    cfg["stage3"]["boundary_keywords_in_text_or_diff"] = ["PyRefMut"]
    b = {"files": [rustfile("+#[pymethods]\n+fn f(g: Guard) {}")], "text": "x", "commit_messages": []}
    assert stage3_filter.evaluate_bug(cfg, b)[0] is not None
    why, ev = stage3_filter.evaluate_bug(cfg, b, idx)
    assert why is None and ev["boundary_keywords_via_alias"] == {"PyRefMut": ["Guard"]}


# ---- stage 2 end to end: a real local git repository for sources/history, a GraphQL-only stub for issues
class StubGH:
    """Serves one closed issue over GraphQL. Any REST call is a bug: sources and history must come from git."""

    def graphql(self, query, variables=None):
        page = {"hasNextPage": False, "endCursor": None}
        if "orderBy" in query:
            conn = "issues" if "issues(" in query else "pullRequests"
            return {"data": {"repository": {conn: {"pageInfo": page, "nodes": [ISSUE] if conn == "issues" else []}}}}
        if "timelineItems" in query:
            nums = [int(n) for n in re.findall(r"\bi(\d+): issue", query)]
            return {"data": {"repository": {f"i{n}": {"id": f"I_{n}", "number": n, "timelineItems": {"pageInfo": page, "nodes": []}} for n in nums}}}
        return {"data": {"repository": {}}}

    def get(self, path, params=None, **kw):
        raise AssertionError(f"unexpected REST call: {path}")

    paginate = get


ISSUE = {"id": "I_1", "number": 1, "title": "Dropping a Handle crashes", "body": "no literal keyword here", "url": "u1",
         "createdAt": "2024-01-01T00:00:00Z", "closedAt": "2024-01-02T00:00:00Z", "stateReason": "COMPLETED",
         "labels": {"nodes": []}}
LIB = "use pyo3::prelude::*;\ntype Handle = Py<PyDict>;\n"


@pytest.fixture
def world(cfg, tmp_path):
    """(upstream git world, repos.jsonl record for a/b)"""
    from tests.gitworld import Upstream

    up = Upstream(tmp_path / "upstream")
    cfg["git"]["clone_url_template"] = up.url_template
    up.init("a/b")
    sha = up.commit("a/b", "init", {"src/lib.rs": LIB, "target/x.rs": "type Bad = Py<PyAny>;\n"})
    return up, {"full_name": "a/b", "commit_sha": sha, "default_branch": "main", "pyo3_manifests": ["Cargo.toml"]}


@pytest.fixture
def interim_repo(cfg, world):
    from pipeline.common import dir_for

    interim = dir_for(cfg, "interim")
    write_jsonl(interim / "repos.jsonl", [world[1]])
    return interim


@pytest.fixture
def tree_calls(monkeypatch):
    from pipeline.common.gitrepo import LocalRepo

    calls = []
    orig = LocalRepo.tree
    monkeypatch.setattr(LocalRepo, "tree", lambda self, ref: calls.append(ref) or orig(self, ref))
    return calls


def run2(cfg, gh):
    return stage2_mine.run(cfg, resume=False, gh=gh)


def test_stage2_detects_alias_only_issue(cfg, interim_repo):
    assert run2(cfg, StubGH())["candidates"] == 1
    c = read_jsonl(interim_repo / "candidates.jsonl")[0]
    assert c["matched_keywords"] == ["Py<T>"] and c["matched_keywords_direct"] == []
    assert c["matched_via_alias"] == {"Py<T>": ["Handle"]}
    aliases = read_jsonl(interim_repo / "repo_aliases.jsonl")[0]["aliases"]
    assert aliases["Handle"]["depth"] == 1 and "Bad" not in aliases                 # exclude_path_regexes skips target/


def test_disabling_feature_restores_literal_behaviour(cfg, interim_repo, tree_calls):
    cfg["aliases"]["enabled"] = False
    assert run2(cfg, StubGH())["candidates"] == 0
    assert tree_calls == []                                                          # no source scan at all


def test_config_change_changes_results(cfg, interim_repo):
    cfg["aliases"]["canonical"] = [e for e in cfg["aliases"]["canonical"] if e["names"] != ["Py"]]
    assert run2(cfg, StubGH())["candidates"] == 0


def test_alias_map_cached_per_sha_and_reused(cfg, interim_repo, world, tree_calls):
    run2(cfg, StubGH())
    assert len(tree_calls) == 1
    run2(cfg, StubGH())
    assert len(tree_calls) == 1                                                      # cache hit: no rescan
    up, repo = world
    repo["commit_sha"] = up.commit("a/b", "more", {"src/more.rs": "fn f() {}\n"})   # new commit -> rescan
    write_jsonl(interim_repo / "repos.jsonl", [repo])
    run2(cfg, StubGH())
    assert len(tree_calls) == 2


def test_stage2_makes_no_rest_calls_for_commit_history(cfg, interim_repo, world):
    up, repo = world
    repo["commit_sha"] = up.commit("a/b", "Fix PyRef panic", {"src/lib.rs": LIB + "fn f(x: PyRef<'_, T>) {}\n"})
    write_jsonl(interim_repo / "repos.jsonl", [repo])
    run2(cfg, StubGH())                                                              # StubGH.get raises on any REST call
    kinds = {c["kind"] for c in read_jsonl(interim_repo / "candidates.jsonl")}
    assert "commit" in kinds


# ---- config validation
def test_config_validation_of_alias_keys(cfg):
    bad = copy.deepcopy(cfg)
    bad["aliases"]["definitions"][0]["regex"] = "(unclosed"
    bad["aliases"]["definitions"][1]["regex"] = r"\w+"
    bad["aliases"]["ref"] = "tag"
    bad["aliases"]["canonical"][0]["builtin"] = "yes"
    del bad["aliases"]["max_depth"]
    errs = "\n".join(validate_config(bad))
    for frag in ("definitions[0].regex", "named groups", "aliases.ref", "canonical[0]", "aliases.max_depth"):
        assert frag in errs


def test_doctor_checks_aliases(cfg):
    from pipeline import doctor

    assert doctor.check_aliases(cfg)[0][0] == doctor.PASS
    cfg["aliases"]["canonical"].append({"names": ["Zed"], "keywords": ["nokw"], "markers": [], "builtin": False})
    assert any(r[0] == doctor.WARN and "nokw" in r[2] for r in doctor.check_aliases(cfg))
    cfg["aliases"]["enabled"] = False
    assert doctor.check_aliases(cfg)[0][0] == doctor.WARN
