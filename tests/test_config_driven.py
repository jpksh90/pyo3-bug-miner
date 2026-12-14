"""Behaviour is driven by config.yaml: changing a config value changes the result; bad config fails loudly."""
import copy
from pathlib import Path

import pytest
import yaml

from pipeline import doctor, stage1_repos, stage2_mine, stage3_filter, stage4_classify, stage5_validate
from pipeline.common import ConfigError, load_categories, load_config
from pipeline.common.config import validate_config
from pipeline.common.text import KeywordMatcher

ROOT = Path(__file__).resolve().parent.parent


def rustfile(patch):
    return {"filename": "src/lib.rs", "language": "rust", "patch": patch}


def bug(files, text="plain"):
    return {"files": files, "text": text, "commit_messages": []}


# ---- loader errors
def write_cfg(tmp_path, mutate):
    data = yaml.safe_load((ROOT / "config.yaml").read_text())
    mutate(data)
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(data))
    return p


def test_missing_key_gives_clear_error(tmp_path):
    p = write_cfg(tmp_path, lambda d: d["stage2"].pop("closing_keyword_regex"))
    with pytest.raises(ConfigError, match="missing required key stage2.closing_keyword_regex"):
        load_config(p)


def test_invalid_regex_and_group_count_are_reported(tmp_path):
    p = write_cfg(tmp_path, lambda d: d["stage2"].update(closing_keyword_regex="(unclosed"))
    with pytest.raises(ConfigError, match="stage2.closing_keyword_regex.*invalid regex"):
        load_config(p)
    p = write_cfg(tmp_path, lambda d: d["stage2"].update(closing_keyword_regex=r"fixes #\d+"))
    with pytest.raises(ConfigError, match="capture group"):
        load_config(p)


def test_missing_reason_code_and_bad_type(cfg):
    c = copy.deepcopy(cfg)
    del c["stage3"]["exclusion_reasons"]["no_boundary"]
    c["stage4"]["batch_size"] = "twenty"
    errs = validate_config(c)
    assert "missing required key stage3.exclusion_reasons.no_boundary" in errs
    assert any(e.startswith("stage4.batch_size") for e in errs)


def test_prompt_files_resolved_relative_to_config(tmp_path):
    p = write_cfg(tmp_path, lambda d: None)
    assert load_config(p)["stage4"]["system_prompt_file"] == str(tmp_path / "prompts/classify_system.md")


# ---- stage 2
def test_closing_regex_is_config_driven(cfg):
    assert stage2_mine.closing_refs(cfg, "Fixes #12 and closes a/b#7") == [7, 12]
    cfg["stage2"]["closing_keyword_regex"] = r"(?i)\bsolves\s+#(\d+)"
    assert stage2_mine.closing_refs(cfg, "Fixes #12, solves #3") == [3]


def test_pyo3_file_markers_and_extensions_drive_file_classification(cfg):
    f = {"filename": "src/x.rs", "patch": "+use my_marker;"}
    assert stage2_mine.classify_file(cfg, {}, f) is None
    cfg["stage2"]["pyo3_file_markers"] = ["my_marker"]
    assert stage2_mine.classify_file(cfg, {}, f) == "rust"
    cfg["stage1"]["python_extensions"] = [".rs"]
    assert stage2_mine.classify_file(cfg, {}, f) == "python"


# ---- stage 3
def test_binding_markers_drive_filter(cfg):
    b = bug([rustfile("+let x = my_ffi_call();")], "panic")
    assert stage3_filter.evaluate_bug(cfg, b)[0] is not None
    cfg["stage3"]["binding_rust_markers"] = ["my_ffi_call"]
    assert stage3_filter.evaluate_bug(cfg, b)[0] is None


def test_boundary_keywords_and_matching_flags_drive_filter(cfg):
    b = bug([rustfile("+#[pymethods]")], "A Frobnicate crash")
    assert "boundary" in stage3_filter.evaluate_bug(cfg, b)[0]
    cfg["stage3"]["boundary_keywords_in_text_or_diff"] = ["frobnicate"]
    assert stage3_filter.evaluate_bug(cfg, b)[0] is None
    cfg["matching"]["case_insensitive"] = False
    assert "boundary" in stage3_filter.evaluate_bug(cfg, b)[0]


def test_reason_texts_come_from_config(cfg):
    cfg["stage3"]["exclusion_reasons"]["no_diff"] = "NO DIFF (custom)"
    assert stage3_filter.evaluate_bug(cfg, bug([]))[0] == "NO DIFF (custom)"


def test_dedupe_priority_and_diff_prefixes_from_config(cfg):
    base = {"repo": "a/b", "url": "u", "title": "t", "body": "", "labels": [], "linked_prs": [], "linked_issues": [],
            "linked_shas": [], "files": [], "matched_keywords": [], "commit_messages": [], "created_at": None,
            "closed_at": None, "merged_at": None, "repo_commit_sha_at_mining": "s", "number": 1}
    group = [{**base, "id": "a/b#pr-1", "kind": "pr"}, {**base, "id": "a/b#issue-2", "kind": "issue"}]
    assert stage3_filter.merge_group(cfg, group)["bug_id"] == "a/b#pr-1"
    cfg["stage3"]["dedupe_priority"] = ["issue", "pr", "commit"]
    assert stage3_filter.merge_group(cfg, group)["bug_id"] == "a/b#issue-2"
    assert stage3_filter.changed_lines(cfg, "+a\n-b\n c") == "a\nb"
    cfg["stage3"]["diff_changed_prefixes"] = ["+"]
    assert stage3_filter.changed_lines(cfg, "+a\n-b\n c") == "a"


def test_text_header_format_from_config(cfg):
    base = {"repo": "a/b", "url": "u", "title": "T", "body": "B", "labels": [], "linked_prs": [], "linked_issues": [],
            "linked_shas": [], "files": [], "matched_keywords": [], "commit_messages": [], "created_at": None,
            "closed_at": None, "merged_at": None, "repo_commit_sha_at_mining": "s", "number": 5,
            "id": "a/b#pr-5", "kind": "pr"}
    cfg["stage3"]["text_header_format"] = "<<{kind}:{ref}:{title}>>"
    assert stage3_filter.merge_group(cfg, [base])["text"].startswith("<<PR:5:T>>")


# ---- stage 1
def test_cargo_sections_and_reasons_from_config(cfg):
    toml = '[build-dependencies]\npyo3 = "0.1"\n'
    assert stage1_repos.parse_cargo_pyo3(cfg, toml, "pyo3") == ["0.1"]
    cfg["stage1"]["cargo"]["dependency_sections"] = ["dependencies"]
    assert stage1_repos.parse_cargo_pyo3(cfg, toml, "pyo3") == []
    cfg["stage1"]["exclusion_reasons"]["fork"] = "is a fork!"
    node = {"nameWithOwner": "a/b", "isFork": True}
    assert stage1_repos.evaluate_metadata(cfg, node) == "is a fork!"


def test_github_url_regex_from_config(cfg):
    from pipeline import discovery

    assert discovery.repo_from_url(cfg, "https://gitlab.com/a/b") is None
    cfg["stage1"]["discovery"]["github_url_regex"] = r"gitlab\.com/([^/]+)/([^/]+)"
    assert discovery.repo_from_url(cfg, "https://gitlab.com/a/b") == "a/b"


# ---- stage 4
def test_prompt_file_and_other_label_drive_prompt(cfg, tmp_path):
    cats = load_categories(cfg)
    default = stage4_classify.build_system_prompt(cfg, cats)
    assert "unclassified/other" in default
    f = tmp_path / "sys.md"
    f.write_text("CUSTOM {scheme} / {other} / {levels} / {max_sentences}")
    cfg["stage4"]["system_prompt_file"] = str(f)
    cfg["stage4"]["other_label"] = "misc"
    cfg["stage4"]["max_justification_sentences"] = 2
    p = stage4_classify.build_system_prompt(cfg, cats)
    assert p.startswith("CUSTOM ") and "/ misc /" in p and p.endswith("/ 2")


def test_user_prompt_template_and_limits_from_config(cfg, tmp_path):
    f = tmp_path / "u.md"
    f.write_text("R={repo}|L={labels}|T={text}|D={diff}")
    cfg["stage4"]["user_prompt_file"] = str(f)
    cfg["stage4"]["empty_labels"] = "NOLABELS"
    cfg["stage4"]["max_text_chars"] = 3
    b = {"repo": "a/b", "url": "u", "labels": [], "text": "abcdef", "commit_messages": [], "files": []}
    assert stage4_classify.build_user_prompt(cfg, b) == "R=a/b|L=NOLABELS|T=abc|D=(no diff)"


def test_validation_uses_configured_levels_and_sentence_limit(cfg):
    cats = load_categories(cfg)
    good = {"category": "category_a", "sub_category": "sub_a1", "confidence": "high", "justification": "One. Two.",
            "other_reason": ""}
    assert stage4_classify.validate_classification(good, cats, cfg)[0]
    cfg["stage4"]["max_justification_sentences"] = 1
    assert stage4_classify.validate_classification(good, cats, cfg)[0] is None
    cfg["stage4"]["max_justification_sentences"] = 3
    cfg["stage4"]["confidence_levels"] = ["certain"]
    assert stage4_classify.validate_classification(good, cats, cfg)[0] is None


def test_proposals_use_configured_other_label(cfg):
    cats = load_categories(cfg)
    b = {"bug_id": "x", "url": "u"}
    cfg["stage4"]["other_label"] = "misc"
    assert stage4_classify.proposals_from(cfg, {"category": "misc"}, b, cats, "s") == []
    out = stage4_classify.proposals_from(cfg, {"category": "unclassified/other"}, b, cats, "s")
    assert out and out[0]["source"] == cfg["stage4"]["proposal_sources"]["rejected_label"]


def test_json_fence_regex_from_config(cfg):
    txt = "<<{\"a\": 1}>>"
    with pytest.raises(ValueError):
        stage4_classify.extract_json(cfg, txt.replace("<<", "").replace(">>", "x").replace("{", "").replace("}", ""))
    cfg["stage4"]["json_fence_regex"] = r"<<(\{.*?\})>>"
    assert stage4_classify.extract_json(cfg, txt) == {"a": 1}


# ---- stage 5
def test_labellers_from_config_drive_sample_columns(cfg, tmp_path):
    from pipeline.common.text import write_csv

    cfg["stage5"]["labellers"] = ["ann", "bo", "cy"]
    cfg["stage5"]["min_sample_size"] = 1
    rows = [{"bug_id": f"b{i}", "url": "u", "repo": "r", "title": "t", "category": "c", "sub_category": "",
             "confidence": "high"} for i in range(3)]
    final = Path(cfg["paths"]["final_dir"])
    final.mkdir(parents=True, exist_ok=True)
    write_csv(final / "bugs.csv", rows, list(rows[0]))
    stage5_validate.run(cfg)
    header = (final / "validation_sample.csv").read_text().splitlines()[0].split(",")
    assert {"ann_category", "bo_category", "cy_sub_category"} <= set(header) and "labeller1_category" not in header


# ---- keyword matching + doctor
def test_word_char_class_from_config(cfg):
    assert KeywordMatcher.from_cfg(cfg, ["send"]).matches("resend") == []
    cfg["matching"]["word_char_class"] = "A-Z"   # lowercase letters no longer count as word characters
    assert KeywordMatcher.from_cfg(cfg, ["send"]).matches("resend") == ["send"]


def test_doctor_reports_bad_patterns(cfg):
    ok = doctor.check_patterns(cfg)
    assert all(s == doctor.PASS for s, _, _ in ok)
    cfg["stage4"]["sentence_split_regex"] = "[bad"
    del cfg["stage2"]["timeline"]
    cfg["stage4"]["user_prompt_file"] = "/nonexistent/u.md"
    res = doctor.check_patterns(cfg)
    assert any(s == doctor.FAIL and "sentence_split_regex" in d for s, _, d in res)
    assert any(s == doctor.FAIL and "stage2.timeline" in d for s, _, d in res)
    cfg2 = copy.deepcopy(cfg)
    cfg2["stage4"]["sentence_split_regex"] = r"\s+"
    cfg2["stage2"]["timeline"] = {"commit_events": [], "crossref_event": "x"}
    res = doctor.check_patterns(cfg2)
    assert any(s == doctor.FAIL and "user_prompt_file" in n for s, n, _ in res)
