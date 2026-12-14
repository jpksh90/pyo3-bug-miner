import pytest

from agreement import cohen_kappa, compare, confusion_matrix, per_category_confusion
from pipeline import stage1_repos, stage3_filter, stage4_classify, stage5_validate
from pipeline.common import load_categories


# ---- stage 1
def test_repo_from_url(cfg):
    assert stage1_repos.repo_from_url(cfg, "https://github.com/a/b.git") == "a/b"
    assert stage1_repos.repo_from_url(cfg, "https://github.com/a/b/tree/main/crate") == "a/b"
    assert stage1_repos.repo_from_url(cfg, "https://gitlab.com/a/b") is None


def test_parse_cargo_pyo3_variants(cfg):
    toml = """
[dependencies]
pyo3 = { version = "0.22", features = ["abi3"] }
[dev-dependencies]
pyo3 = "0.21"
[workspace.dependencies]
pyo3 = { workspace = true }
"""
    assert stage1_repos.parse_cargo_pyo3(cfg, toml, "pyo3") == ["0.22", "0.21", "workspace"]
    assert stage1_repos.parse_cargo_pyo3(cfg, "[dependencies]\npyo3-ffi='1'", "pyo3") == []
    assert stage1_repos.parse_cargo_pyo3(cfg, "not toml [[", "pyo3") == []


@pytest.mark.parametrize("patch,reason", [
    ({"isFork": True}, "fork"),
    ({"isArchived": True}, "archived"),
    ({"stargazerCount": 9}, "fewer than 10 stars"),
    ({"defaultBranchRef": {"name": "m", "target": {"oid": "x", "committedDate": "2024-01-01T00:00:00Z"}}}, "not after"),
    ({}, None),
])
def test_metadata_criteria(cfg, patch, reason):
    node = {"nameWithOwner": "a/b", "isFork": False, "isArchived": False, "isPrivate": False, "stargazerCount": 10,
            "defaultBranchRef": {"name": "main", "target": {"oid": "x", "committedDate": "2024-01-02T00:00:00Z"}}}
    node.update(patch)
    r = stage1_repos.evaluate_metadata(cfg, node)
    assert (r is None) if reason is None else (reason in r)


# ---- stage 3
def cand(id_, kind, **kw):
    base = {"id": id_, "repo": "a/b", "kind": kind, "url": f"u/{id_}", "title": "t", "body": "", "labels": [],
            "linked_prs": [], "linked_issues": [], "linked_shas": [], "files": [], "matched_keywords": [],
            "commit_messages": [], "created_at": "2024-02-01", "closed_at": None, "merged_at": None,
            "repo_commit_sha_at_mining": "s", "number": 1}
    base.update(kw)
    return base


def test_dedupe_by_reference_and_shared_sha(cfg):
    cs = [cand("a/b#issue-1", "issue", linked_prs=[2]), cand("a/b#pr-2", "pr"),
          cand("a/b#commit-x", "commit", linked_shas=["x"]), cand("a/b#pr-3", "pr", linked_shas=["x"]),
          cand("a/b#issue-9", "issue")]
    groups = stage3_filter.group_candidates(cs)
    assert sorted(len(g) for g in groups) == [1, 2, 2]
    merged = stage3_filter.merge_group(cfg, [c for g in groups for c in g if c["id"] == "a/b#issue-1" or c["id"] == "a/b#pr-2"])
    assert merged["bug_id"] == "a/b#pr-2"  # PR is the primary record


def rustfile(patch):
    return {"filename": "src/lib.rs", "language": "rust", "patch": patch}


def test_filter_reasons(cfg):
    def bug(files, text="plain"):
        return {"files": files, "text": text, "commit_messages": []}

    assert "no fix diff" in stage3_filter.evaluate_bug(cfg, bug([]))[0]
    assert "does not change Rust" in stage3_filter.evaluate_bug(cfg, bug([{"filename": "a.py", "language": "python", "patch": "+x"}]))[0]
    assert "binding code" in stage3_filter.evaluate_bug(cfg, bug([rustfile("+let x = 1;")], "panic"))[0]
    assert "boundary" in stage3_filter.evaluate_bug(cfg, bug([rustfile("+#[pymethods]\n+fn f(){}")], "cosmetic"))[0]
    assert stage3_filter.evaluate_bug(cfg, bug([rustfile("+#[pymethods]\n+fn f(){}")], "panic when called"))[0] is None
    # context lines (no +/-) must not count as binding changes
    assert stage3_filter.evaluate_bug(cfg, bug([rustfile(" #[pymethods]\n+let y=1;")], "panic"))[0] is not None


# ---- stage 4
GOOD = {"category": "category_a", "sub_category": "sub_a1", "confidence": "high",
        "justification": 'The patch adds "allow_threads". It fixes a deadlock.', "other_reason": ""}


def test_validation_accepts_scheme_and_rejects_invented(cfg):
    cats = load_categories(cfg)
    ok, errs = stage4_classify.validate_classification(dict(GOOD), cats, cfg)
    assert ok and not errs
    for bad in (
        {**GOOD, "category": "made_up"},
        {**GOOD, "sub_category": "sub_b1"},
        {**GOOD, "sub_category": None},  # category_a requires a sub-category
        {**GOOD, "confidence": "certain"},
        {**GOOD, "justification": "One. Two. Three. Four."},
        {**GOOD, "category": "unclassified/other", "sub_category": None, "other_reason": ""},
    ):
        assert stage4_classify.validate_classification(bad, cats, cfg)[0] is None
    other, _ = stage4_classify.validate_classification(
        {**GOOD, "category": "unclassified/other", "sub_category": None, "other_reason": "none fit"}, cats, cfg)
    assert other["category"] == "unclassified/other"
    # category without sub-categories needs none
    assert stage4_classify.validate_classification({**GOOD, "category": "category_c", "sub_category": None}, cats, cfg)[0]


def test_extract_json_from_fenced_text(cfg):
    assert stage4_classify.extract_json(cfg, 'Sure:\n```json\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(ValueError):
        stage4_classify.extract_json(cfg, "no json")


def test_classify_retries_then_falls_back_and_records_proposal(cfg):
    cats = load_categories(cfg)
    bug = {"bug_id": "b", "url": "u", "repo": "a/b", "text": "t", "files": [], "labels": []}
    replies = iter(['{"category": "invented", "sub_category": null, "confidence": "low", "justification": "x."}'] * 3)
    row, props = stage4_classify.classify_one(cfg, cats, "sys", bug, lambda m: (next(replies), "gpt-test"))
    assert row["category"] == "unclassified/other" and "invalid model output" in row["other_reason"]
    assert props and props[0]["proposed_category"] == "invented"


def test_prompt_lists_scheme_and_other_label(cfg):
    p = stage4_classify.build_system_prompt(cfg, load_categories(cfg))
    assert "category_a" in p and "sub_b1" in p and "unclassified/other" in p


# ---- stage 5
def test_sample_size_allocation_and_determinism():
    assert stage5_validate.sample_size(1000, 0.2, 100) == 200
    assert stage5_validate.sample_size(300, 0.2, 100) == 100
    assert stage5_validate.sample_size(50, 0.2, 100) == 50
    alloc = stage5_validate.allocate({"a": 800, "b": 190, "c": 10}, 200)
    assert sum(alloc.values()) == 200 and alloc["c"] >= 1 and alloc["a"] > alloc["b"]
    rows = [{"bug_id": f"{c}{i}", "category": c} for c in "abc" for i in range(100)]
    s1 = stage5_validate.draw_sample(rows, "category", 0.2, 10, 42)
    s2 = stage5_validate.draw_sample(rows, "category", 0.2, 10, 42)
    s3 = stage5_validate.draw_sample(rows, "category", 0.2, 10, 7)
    assert [r["bug_id"] for r in s1] == [r["bug_id"] for r in s2] != [r["bug_id"] for r in s3]
    assert len(s1) == 60 and sum(r["category"] == "a" for r in s1) == 20


# ---- agreement
def test_kappa_known_values():
    assert cohen_kappa(["a", "b", "a", "b"], ["a", "b", "a", "b"]) == 1.0
    # po=0.7, pe=0.54 -> kappa=0.16/0.46
    a = ["y"] * 25 + ["y"] * 10 + ["n"] * 5 + ["n"] * 10
    b = ["y"] * 25 + ["n"] * 10 + ["y"] * 5 + ["n"] * 10
    assert cohen_kappa(a, b) == pytest.approx(0.16 / 0.46)
    assert cohen_kappa(["a", "a", "b", "b"], ["a", "b", "a", "b"]) == 0.0
    assert cohen_kappa([], []) is None
    assert cohen_kappa(["a", "a"], ["a", "a"]) == 1.0


def test_confusions():
    a, b = ["x", "x", "y", "y"], ["x", "y", "y", "y"]
    cm = confusion_matrix(a, b)
    assert cm["labels"] == ["x", "y"] and cm["matrix"] == [[1, 1], [0, 2]]
    pc = per_category_confusion(a, b)
    assert pc["x"] == {"tp": 1, "fp": 0, "fn": 1, "tn": 2}


def test_compare_skips_unlabelled_rows():
    rows = [{"labeller1_category": "x", "labeller2_category": "x"}, {"labeller1_category": "x", "labeller2_category": ""}]
    r = compare(rows, "labeller1", "labeller2", "category")
    assert r["n"] == 1 and r["cohens_kappa"] == 1.0
