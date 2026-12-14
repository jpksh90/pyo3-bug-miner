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


# ---- stage 2 end to end with a stub client
class StubGH:
    def __init__(self):
        self.paths = []

    def get(self, path, params=None, **kw):
        self.paths.append(path)
        ok = lambda d: {"status": 200, "data": d, "link": None}
        if "git/trees/" in path:
            return ok({"tree": [{"type": "blob", "path": "src/lib.rs", "size": 100}, {"type": "blob", "path": "target/x.rs", "size": 1}]})
        if path.endswith("contents/src/lib.rs"):
            return ok("use pyo3::prelude::*;\ntype Handle = Py<PyDict>;\n")
        if re.search(r"/commits/\w+$", path):
            return {"status": 404, "data": None, "link": None}
        if path.endswith("/issues"):
            return ok(ISSUES)
        if path.endswith("/timeline"):
            return ok([])
        if path.endswith("/commits"):
            return ok([])
        return {"status": 404, "data": None, "link": None}

    def paginate(self, path, params=None, max_pages=None, list_key=None):
        r = self.get(path, params)
        yield from (r["data"] if r["status"] < 400 else [])


ISSUES = [{"number": 1, "title": "Dropping a Handle crashes", "body": "no literal keyword here", "labels": [], "state": "closed",
           "html_url": "u1", "created_at": "2024-01-01T00:00:00Z", "closed_at": "2024-01-02T00:00:00Z"}]
REPO = {"full_name": "a/b", "commit_sha": "sha1", "default_branch": "main", "pyo3_manifests": ["Cargo.toml"]}


@pytest.fixture
def interim_repo(cfg):
    from pipeline.common import dir_for

    interim = dir_for(cfg, "interim")
    write_jsonl(interim / "repos.jsonl", [REPO])
    return interim


def run2(cfg, gh):
    return stage2_mine.run(cfg, resume=False, gh=gh)


def test_stage2_detects_alias_only_issue(cfg, interim_repo):
    gh = StubGH()
    assert run2(cfg, gh)["candidates"] == 1
    c = read_jsonl(interim_repo / "candidates.jsonl")[0]
    assert c["matched_keywords"] == ["Py<T>"] and c["matched_keywords_direct"] == []
    assert c["matched_via_alias"] == {"Py<T>": ["Handle"]}
    assert not any("target/x.rs" in p for p in gh.paths)                          # exclude_path_regexes
    assert read_jsonl(interim_repo / "repo_aliases.jsonl")[0]["aliases"]["Handle"]["depth"] == 1


def test_disabling_feature_restores_literal_behaviour(cfg, interim_repo):
    cfg["aliases"]["enabled"] = False
    gh = StubGH()
    assert run2(cfg, gh)["candidates"] == 0
    assert not any("git/trees" in p or "contents" in p for p in gh.paths)             # no extra API calls


def test_config_change_changes_results(cfg, interim_repo):
    cfg["aliases"]["canonical"] = [e for e in cfg["aliases"]["canonical"] if e["names"] != ["Py"]]
    assert run2(cfg, StubGH())["candidates"] == 0


def test_alias_map_cached_per_sha_and_reused(cfg, interim_repo):
    run2(cfg, StubGH())
    gh = StubGH()
    run2(cfg, gh)
    assert not any("git/trees" in p or "contents" in p for p in gh.paths)             # cache hit: zero scan calls
    write_jsonl(interim_repo / "repos.jsonl", [{**REPO, "commit_sha": "sha2"}])        # new commit -> rescan
    gh = StubGH()
    run2(cfg, gh)
    assert any("git/trees" in p for p in gh.paths)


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
