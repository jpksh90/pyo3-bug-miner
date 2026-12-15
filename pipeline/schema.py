"""Structural constants: output schemas and identifiers that are part of the data format, not study parameters.

Everything tunable or domain-specific (patterns, keywords, reasons, endpoints, prompts) lives in config.yaml.
"""
from __future__ import annotations

# Record kinds and file languages used in the JSONL data model.
KIND_PR, KIND_ISSUE, KIND_COMMIT = "pr", "issue", "commit"
LANG_RUST, LANG_PYTHON = "rust", "python"

# Discovery source labels (recorded per repository).
SRC_CRATES_IO, SRC_CODE_SEARCH, SRC_REPO_SEARCH, SRC_USER_LIST = "crates.io", "code_search", "repo_search", "user_list"

# Exclusion levels / stages written to exclusions.csv.
LEVEL_REPO, LEVEL_CANDIDATE, LEVEL_BUG = "repository", "candidate", "bug"
STAGE_REPOS, STAGE_DEDUPE, STAGE_FILTER = "stage1", "stage3_dedupe", "stage3_filter"

# Keys that every config must provide under stageN.exclusion_reasons.
STAGE1_REASON_CODES = ["not_found", "private", "fork", "archived", "min_stars", "no_commits", "stale",
                       "tree_unreadable", "no_rust", "no_python", "no_dependency", "api_error"]
STAGE3_REASON_CODES = ["no_diff", "no_rust", "no_binding", "no_boundary", "duplicate"]

EXCLUSION_FIELDS = ["level", "stage", "repo", "repo_stars", "candidate_id", "kind", "url", "title", "reason"]
BUG_FIELDS = [
    "bug_id", "repo", "repo_stars", "url", "issue_urls", "pr_urls", "linked_shas", "repo_commit_sha_at_mining", "title",
    "created_at", "closed_at", "merged_at", "matched_keywords", "matched_via_alias", "category", "sub_category", "confidence",
    "justification", "other_reason", "classifier_model", "classifier_model_served", "prompt_sha256", "classified_at",
]
PROPOSED_FIELDS = ["bug_id", "url", "proposed_category", "proposed_sub_category", "description", "source"]


def key_fields(agent_prefix: str) -> list[str]:
    """validation_key.csv columns (agent labels of the sampled bugs)."""
    return ["bug_id", f"{agent_prefix}_category", f"{agent_prefix}_sub_category", f"{agent_prefix}_confidence"]


def sample_fields(labellers: list[str]) -> list[str]:
    """validation_sample.csv columns: bug identity, then category/sub-category columns per human labeller."""
    cols = ["bug_id", "url", "repo", "title"]
    for lab in labellers:
        cols += [f"{lab}_category", f"{lab}_sub_category"]
    return cols + ["labeller_notes"]


def item_id(repo: str, kind: str, ident: str | int) -> str:
    """Identifier of a mined candidate, e.g. 'owner/name#pr-12'."""
    return f"{repo}#{kind}-{ident}"
