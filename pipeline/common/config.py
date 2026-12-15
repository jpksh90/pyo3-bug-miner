"""Config loading. All study parameters live in config.yaml; nothing is hard-coded in the stages."""
from __future__ import annotations

import copy
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from .. import schema

REQUIRED_SECTIONS = ["researcher", "paths", "restart", "cache", "matching", "aliases", "github", "crates_io", "stage1", "stage2", "stage3", "stage4", "stage5"]


class ConfigError(ValueError):
    pass


# (dotted path, kind). Every key is required; there are no in-code defaults for domain patterns.
# kinds: str int num bool list dict strlist nullint regex nullstr
_SPEC: list[tuple[str, str]] = [
    ("researcher", "str"),
    ("paths.raw_dir", "str"), ("paths.interim_dir", "str"), ("paths.final_dir", "str"), ("paths.categories_file", "str"),
    ("restart.archive_dir", "str"), ("restart.timestamp_format", "str"), ("restart.archive_by_default", "bool"),
    ("restart.always_files", "dict"), ("restart.stage_files", "dict"),
    ("cache.enabled", "bool"), ("cache.path", "str"), ("cache.ttl_days", "nullnum"),
    ("matching.case_insensitive", "bool"), ("matching.word_char_class", "str"),
    ("aliases.enabled", "bool"), ("aliases.ref", "str"), ("aliases.max_depth", "int"), ("aliases.max_rust_files", "int"),
    ("aliases.max_file_bytes", "int"), ("aliases.case_sensitive", "bool"), ("aliases.name_regex_template", "str"),
    ("aliases.apply_to", "dict"), ("aliases.min_alias_length", "int"), ("aliases.text_ignore_names", "strlist"),
    ("aliases.ignore_names", "strlist"), ("aliases.exclude_path_regexes", "strlist"), ("aliases.comment_regexes", "strlist"),
    ("aliases.definitions", "list"), ("aliases.canonical", "list"),
    ("github.token_env", "str"), ("github.api_url", "str"), ("github.graphql_url", "str"), ("github.user_agent", "str"),
    ("github.accept_header", "str"), ("github.raw_accept_header", "str"), ("github.api_version", "str"),
    ("github.max_retries", "int"),
    ("github.timeout_seconds", "num"), ("github.per_page", "int"),
    ("github.graphql_batch_size", "int"), ("github.search_result_cap", "int"),
    ("github.negative_cache_statuses", "list"),
    ("github.endpoints", "dict"), ("github.http_cache.enabled", "bool"), ("github.http_cache.path", "str"), ("github.http_cache.max_size_mb", "int"),
    ("github.rate_limit.mode", "str"), ("github.rate_limit.search_path_prefix", "str"), ("github.rate_limit.max_concurrency", "int"),
    ("git.executable", "str"), ("git.clone_dir", "str"), ("git.clone_url_template", "str"), ("git.clone_args", "strlist"),
    ("git.timeout_seconds", "num"), ("git.fetch_batch_size", "int"), ("git.pr_ref_template", "str"), ("git.empty_tree", "str"),
    ("git.delete_after_mining", "bool"), ("git.diff.context_lines", "int"), ("git.diff.inter_hunk_context", "int"), ("git.diff.find_renames", "bool"), ("git.status_names", "dict"),
    ("parallel.workers.stage1", "int"), ("parallel.workers.stage2", "int"), ("parallel.workers.stage4", "int"),
    ("github.rate_limit.default.rate_per_second", "num"), ("github.rate_limit.default.burst", "int"),
    ("github.rate_limit.search.rate_per_second", "num"), ("github.rate_limit.search.burst", "int"),
    ("crates_io.api_url", "str"), ("crates_io.crate", "str"), ("crates_io.min_interval_seconds", "num"),
    ("crates_io.per_page", "int"), ("crates_io.endpoints", "dict"),
    ("stage1.min_stars", "int"), ("stage1.last_commit_after", "str"), ("stage1.exclude_forks", "bool"),
    ("stage1.exclude_archived", "bool"), ("stage1.require_rust", "bool"), ("stage1.require_python", "bool"),
    ("stage1.dependency_crate", "str"), ("stage1.repo_url_template", "str"), ("stage1.max_repos", "nullint"), ("stage1.python_extensions", "strlist"),
    ("stage1.rust_extensions", "strlist"), ("stage1.graphql_repo_fields", "str"),
    ("stage1.cargo.manifest_filename", "str"), ("stage1.cargo.dependency_sections", "strlist"),
    ("stage1.cargo.workspace_table", "str"), ("stage1.cargo.workspace_dependency_section", "str"),
    ("stage1.cargo.target_table", "str"), ("stage1.cargo.version_labels", "dict"),
    ("stage1.exclusion_reasons", "dict"),
    ("stage1.discovery.github_url_regex", "regex"), ("stage1.discovery.full_name_regex", "regex"),
    ("stage1.discovery.github_host_marker", "str"), ("stage1.discovery.comment_prefix", "str"),
    ("stage1.discovery.crates_io.enabled", "bool"),
    ("stage1.discovery.code_search.enabled", "bool"), ("stage1.discovery.code_search.cargo_queries", "strlist"),
    ("stage1.discovery.code_search.pyproject_queries", "strlist"), ("stage1.discovery.code_search.size_buckets", "list"),
    ("stage1.discovery.code_search.size_qualifier", "str"), ("stage1.discovery.code_search.max_pages", "int"),
    ("stage1.discovery.repo_search.enabled", "bool"), ("stage1.discovery.repo_search.queries", "strlist"),
    ("stage1.discovery.repo_search.max_stars", "int"), ("stage1.discovery.repo_search.created_from", "str"),
    ("stage1.discovery.repo_search.sort", "str"), ("stage1.discovery.repo_search.qualifiers", "dict"),
    ("stage1.discovery.extra_repos.enabled", "bool"), ("stage1.discovery.extra_repos.file", "str"),
    ("stage1.discovery.check_published", "bool"),
    ("stage2.keywords", "strlist"), ("stage2.match_fields", "strlist"), ("stage2.max_items_per_repo", "nullint"),
    ("stage2.commit_scan_max_pages", "nullint"), ("stage2.max_diff_chars_per_file", "int"),
    ("stage2.max_files_per_candidate", "int"), ("stage2.max_commit_messages_per_item", "int"),
    ("stage2.skip_merge_commits", "bool"), ("stage2.pyo3_file_markers", "strlist"), ("stage2.commit_url_template", "str"),
    ("stage2.skip_state_reasons", "list"), ("stage2.closing_keyword_regex", "regex"),
    ("stage2.graphql.page_size", "int"), ("stage2.graphql.batch_size", "int"), ("stage2.graphql.issue_states", "strlist"),
    ("stage2.graphql.pr_states", "strlist"), ("stage2.graphql.order", "dict"), ("stage2.graphql.timeline_item_types", "strlist"),
    ("stage2.graphql.timeline_page_size", "int"), ("stage2.graphql.item_fields", "str"), ("stage2.graphql.issue_extra_fields", "str"),
    ("stage2.graphql.pr_extra_fields", "str"), ("stage2.graphql.pr_detail_fields", "str"), ("stage2.graphql.timeline_fields", "str"),
    ("stage3.dedupe_priority", "strlist"), ("stage3.text_header_format", "str"), ("stage3.short_id_length", "int"),
    ("stage3.diff_changed_prefixes", "strlist"), ("stage3.diff_header_prefixes", "strlist"),
    ("stage3.binding_rust_markers", "strlist"), ("stage3.min_binding_hits", "int"),
    ("stage3.require_python_or_rust_pyo3_file", "bool"), ("stage3.boundary_keywords_in_text_or_diff", "strlist"),
    ("stage3.min_boundary_hits", "int"), ("stage3.exclusion_reasons", "dict"),
    ("stage4.backend", "str"), ("stage4.model", "str"), ("stage4.base_url", "str"), ("stage4.api_key_env", "str"),
    ("stage4.empty_api_key", "str"), ("stage4.temperature", "num"), ("stage4.batch_size", "int"),
    ("stage4.max_retries", "int"), ("stage4.max_text_chars", "int"), ("stage4.max_diff_chars", "int"),
    ("stage4.max_commit_message_chars", "int"), ("stage4.confidence_levels", "strlist"), ("stage4.other_label", "str"),
    ("stage4.max_justification_sentences", "int"), ("stage4.system_prompt_file", "str"),
    ("stage4.user_prompt_file", "str"), ("stage4.diff_file_header", "str"), ("stage4.empty_labels", "str"),
    ("stage4.empty_diff", "str"), ("stage4.json_fence_regex", "regex"), ("stage4.sentence_split_regex", "regex"),
    ("stage4.retry_messages.invalid_json", "str"), ("stage4.retry_messages.invalid_label", "str"),
    ("stage4.fallback.confidence", "str"), ("stage4.fallback.justification", "str"), ("stage4.fallback.other_reason", "str"),
    ("stage4.proposal_sources.model_suggestion", "str"), ("stage4.proposal_sources.rejected_label", "str"),
    ("stage4.rejected_description", "str"),
    ("stage5.sample_fraction", "num"), ("stage5.min_sample_size", "int"), ("stage5.seed", "int"),
    ("stage5.stratify_by", "str"), ("stage5.labellers", "strlist"), ("stage5.agent_prefix", "str"),
]
_REGEX_GROUPS = {"stage1.discovery.github_url_regex": 2, "stage2.closing_keyword_regex": 1, "stage4.json_fence_regex": 1}
_REQUIRED_ENDPOINTS = {"github": ["rate_limit", "git_tree", "contents", "pull_files", "commit", "search_code", "search_repositories"],
                       "crates_io": ["reverse_dependencies", "crate"]}
_MISSING = object()


@lru_cache(maxsize=None)
def rx(pattern: str, flags: int = 0) -> re.Pattern[str]:
    """Compile a config-supplied regex once (cached); raises ConfigError with the offending pattern."""
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise ConfigError(f"invalid regex {pattern!r}: {exc}") from exc


def _get(cfg: dict[str, Any], path: str) -> Any:
    cur: Any = cfg
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return _MISSING
        cur = cur[part]
    return cur


def _kind_ok(v: Any, kind: str) -> bool:
    num = isinstance(v, (int, float)) and not isinstance(v, bool)
    return {
        "str": isinstance(v, str) and v != "", "int": isinstance(v, int) and not isinstance(v, bool), "num": num,
        "bool": isinstance(v, bool), "list": isinstance(v, list), "dict": isinstance(v, dict),
        "strlist": isinstance(v, list) and all(isinstance(x, str) for x in v),
        "nullnum": v is None or (isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0),
        "nullint": v is None or (isinstance(v, int) and not isinstance(v, bool)),
        "regex": isinstance(v, str) and v != "",
    }[kind]


def _restart_errors(cfg: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    r = _get(cfg, "restart")
    if not isinstance(r, dict):
        return errs
    groups: dict[str, Any] = {"restart.always_files": r.get("always_files")}
    sf = r.get("stage_files")
    for i in range(1, 6):
        if isinstance(sf, dict):
            if f"stage{i}" not in sf:
                errs.append(f"missing required key restart.stage_files.stage{i}")
            else:
                groups[f"restart.stage_files.stage{i}"] = sf[f"stage{i}"]
    for name, g in groups.items():
        if not isinstance(g, dict):
            if g is not None:
                errs.append(f"{name}: expected dict with interim/final lists")
            continue
        for d in ("interim", "final"):
            names = g.get(d)
            if not isinstance(names, list) or not all(isinstance(n, str) and n and "/" not in n and ".." not in n for n in names):
                errs.append(f"{name}.{d}: expected a list of plain file names (no path separators)")
    return errs


ALIAS_REFS = ("commit_sha", "default_branch")


ALIAS_ENGINES = ("tree_sitter", "regex")
ALIAS_NAME_FALLBACKS = ("unique", "off")
_TS_STR = ("language_module", "language_function", "mod_file_stem")
_TS_STRLISTS = ("canonical_crates", "module_roots", "crate_root_stems")
_TS_PATH_KW = ("crate", "self", "super", "self_type")
_TS_FIELDS = ("name", "type", "path", "alias", "list", "argument", "body")
_TS_KIND_LISTS = ("type_alias", "newtype", "newtype_body", "use_declaration", "use_as", "use_list", "scoped_use_list",
                  "use_wildcard", "path", "name", "skip")


def _strs(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) and x for x in v)


def _tree_sitter_errors(t: Any, cfg: dict[str, Any]) -> list[str]:
    if not isinstance(t, dict):
        return ["aliases.tree_sitter: expected a mapping"]
    errs = [f"aliases.tree_sitter.{k}: expected non-empty string" for k in _TS_STR if not (isinstance(t.get(k), str) and t[k])]
    errs += [f"aliases.tree_sitter.{k}: expected list of strings" for k in _TS_STRLISTS if not _strs(t.get(k))]
    errs += [f"aliases.tree_sitter.path_keywords.{k}: expected non-empty string" for k in _TS_PATH_KW
             if not (isinstance((t.get("path_keywords") or {}).get(k), str) and t["path_keywords"][k])]
    errs += [f"aliases.tree_sitter.fields.{k}: expected non-empty string" for k in _TS_FIELDS
             if not (isinstance((t.get("fields") or {}).get(k), str) and t["fields"][k])]
    kinds = t.get("kinds") if isinstance(t.get("kinds"), dict) else {}
    errs += [f"aliases.tree_sitter.kinds.{k}: expected list of node kinds" for k in _TS_KIND_LISTS if not _strs(kinds.get(k))]
    scope = kinds.get("scope")
    if not (isinstance(scope, dict) and scope and set(scope.values()) <= {"module", "function", "impl"}):
        errs.append("aliases.tree_sitter.kinds.scope: expected mapping of node kind -> module|function|impl")
    ab = _get(cfg, "stage3.ast_binding")
    if not isinstance(ab, dict):
        errs.append("missing required key stage3.ast_binding")
    else:
        if not isinstance(ab.get("enabled"), bool):
            errs.append("stage3.ast_binding.enabled: expected bool")
        errs += [f"stage3.ast_binding.{k}: expected list of strings" for k in ("attribute_kinds", "identifier_kinds") if not _strs(ab.get(k))]
        am = ab.get("attribute_markers")
        if not (isinstance(am, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in am.items())):
            errs.append("stage3.ast_binding.attribute_markers: expected mapping of identifier -> binding marker")
    return errs


def _aliases_errors(cfg: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    a = _get(cfg, "aliases")
    if not isinstance(a, dict):
        return errs
    if a.get("ref") not in ALIAS_REFS:
        errs.append(f"aliases.ref: must be one of {list(ALIAS_REFS)}")
    for k in ("text", "diff"):
        if not isinstance((a.get("apply_to") or {}).get(k), bool):
            errs.append(f"aliases.apply_to.{k}: expected bool")
    for key in ("exclude_path_regexes", "comment_regexes"):
        for pat in a.get(key) or []:
            try:
                rx(pat)
            except ConfigError as exc:
                errs.append(f"aliases.{key}: {exc}")
    tpl = a.get("name_regex_template")
    if isinstance(tpl, str) and tpl:
        try:
            rx(fmt(tpl, word="A-Za-z", name="X"))
        except ConfigError as exc:
            errs.append(f"aliases.name_regex_template: {exc}")
    defs = a.get("definitions")
    if isinstance(defs, list):
        for i, d in enumerate(defs):
            if not isinstance(d, dict) or not isinstance(d.get("regex"), str):
                errs.append(f"aliases.definitions[{i}]: expected a mapping with a `regex`")
                continue
            for key in ("scope_regex", "regex"):
                if d.get(key) is None:
                    continue
                try:
                    pat = rx(d[key])
                except ConfigError as exc:
                    errs.append(f"aliases.definitions[{i}].{key}: {exc}")
                    continue
                if key == "regex" and not {"alias", "rhs"} <= set(pat.groupindex):
                    errs.append(f"aliases.definitions[{i}].regex: needs named groups `alias` and `rhs`")
    if a.get("engine") not in ALIAS_ENGINES:
        errs.append(f"aliases.engine: must be one of {list(ALIAS_ENGINES)}")
    if not isinstance(a.get("fallback_to_regex"), bool):
        errs.append("aliases.fallback_to_regex: expected bool")
    if a.get("name_fallback") not in ALIAS_NAME_FALLBACKS:
        errs.append(f"aliases.name_fallback: must be one of {list(ALIAS_NAME_FALLBACKS)}")
    errs += _tree_sitter_errors(a.get("tree_sitter"), cfg)
    canon = a.get("canonical")
    if isinstance(canon, list):
        for i, c in enumerate(canon):
            ok = (isinstance(c, dict) and isinstance(c.get("names"), list) and c["names"]
                  and all(isinstance(n, str) and n for n in c["names"])
                  and all(isinstance(c.get(k), list) and all(isinstance(x, str) for x in c[k]) for k in ("keywords", "markers"))
                  and isinstance(c.get("builtin"), bool))
            if not ok:
                errs.append(f"aliases.canonical[{i}]: needs non-empty `names`, list `keywords`, list `markers` and bool `builtin`")
    return errs


def validate_config(cfg: dict[str, Any]) -> list[str]:
    """Return human-readable problems (empty when the config is complete and well-formed)."""
    errors: list[str] = []
    for path, kind in _SPEC:
        v = _get(cfg, path)
        if v is _MISSING:
            errors.append(f"missing required key {path}")
        elif not _kind_ok(v, kind):
            errors.append(f"{path}: expected {kind}, got {v!r}")
        elif kind == "regex":
            try:
                pat = rx(v)
            except ConfigError as exc:
                errors.append(f"{path}: {exc}")
                continue
            need = _REGEX_GROUPS.get(path, 0)
            if pat.groups < need:
                errors.append(f"{path}: regex must define at least {need} capture group(s)")
    errors += _restart_errors(cfg)
    errors += _aliases_errors(cfg)
    for section, names in _REQUIRED_ENDPOINTS.items():
        eps = _get(cfg, f"{section}.endpoints")
        if isinstance(eps, dict):
            errors += [f"missing required key {section}.endpoints.{n}" for n in names if n not in eps]
    for stage, codes in (("stage1", schema.STAGE1_REASON_CODES), ("stage3", schema.STAGE3_REASON_CODES)):
        reasons = _get(cfg, f"{stage}.exclusion_reasons")
        if isinstance(reasons, dict):
            errors += [f"missing required key {stage}.exclusion_reasons.{c}" for c in codes if c not in reasons]
    prio = _get(cfg, "stage3.dedupe_priority")
    if isinstance(prio, list) and set(prio) != {schema.KIND_PR, schema.KIND_ISSUE, schema.KIND_COMMIT}:
        errors.append("stage3.dedupe_priority must list each of pr, issue, commit exactly once")
    wc = _get(cfg, "matching.word_char_class")
    if isinstance(wc, str) and wc:
        try:
            rx(f"[{wc}]")
        except ConfigError as exc:
            errors.append(f"matching.word_char_class: {exc}")
    return errors


def fmt(template: str, **kw: Any) -> str:
    """str.format with a clear error for unknown placeholders in a config-supplied template."""
    try:
        return template.format(**kw)
    except (KeyError, IndexError) as exc:
        raise ConfigError(f"template {template!r} uses unknown placeholder {exc}") from exc


def endpoint(cfg: dict[str, Any], section: str, name: str, **kw: Any) -> str:
    return fmt(cfg[section]["endpoints"][name], **kw)


def reason(cfg: dict[str, Any], stage: str, code: str, **kw: Any) -> str:
    return fmt(cfg[stage]["exclusion_reasons"][code], **kw)


def read_template(path: str | Path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read prompt file {path}: {exc}") from exc


def load_config(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    with path.open("r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    if not isinstance(cfg, dict):
        raise ConfigError(f"{path} is not a YAML mapping")
    missing = [s for s in REQUIRED_SECTIONS if s not in cfg]
    if missing:
        raise ConfigError(f"config missing sections: {missing}")
    errors = validate_config(cfg)
    if errors:
        raise ConfigError(f"{path}: invalid configuration:\n  - " + "\n  - ".join(errors))
    cfg = copy.deepcopy(cfg)
    for key in ("system_prompt_file", "user_prompt_file"):  # prompt files are resolved next to the config file
        p = Path(cfg["stage4"][key])
        if not p.is_absolute():
            cfg["stage4"][key] = str(path.parent / p)
    cfg["_config_path"] = str(path)
    return cfg


def load_categories(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Load and validate the category scheme referenced by the config."""
    path = Path(cfg["paths"]["categories_file"])
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    cats = (data or {}).get("categories")
    if not cats:
        raise ConfigError(f"{path}: no categories defined")
    seen = set()
    for c in cats:
        if "name" not in c:
            raise ConfigError(f"{path}: category without a name: {c}")
        if c["name"] in seen:
            raise ConfigError(f"{path}: duplicate category {c['name']}")
        seen.add(c["name"])
        c.setdefault("sub_categories", [])
        c["sub_categories"] = c["sub_categories"] or []
    return cats


def dir_for(cfg: dict[str, Any], kind: str) -> Path:
    p = Path(cfg["paths"][f"{kind}_dir"])
    p.mkdir(parents=True, exist_ok=True)
    return p
