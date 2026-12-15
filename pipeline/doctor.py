"""`doctor`: cheap pre-flight checks of the environment and configuration. Never prints secret values."""
from __future__ import annotations

import argparse
import importlib
import os
import re
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import yaml

from .common.config import (REQUIRED_SECTIONS, ConfigError, fmt, load_categories, load_config, read_template, rx,
                            validate_config)

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
DEPENDENCIES = ["requests", "yaml", "openai"]
PLACEHOLDER_NAMES = {"category_a", "category_b", "category_c"}
CHECKPOINTS = {"stage1": "stage1.checkpoint.json", "stage2": "stage2.checkpoint.json",
               "stage4": "stage4.checkpoint.json"}

Result = tuple[str, str, str]  # (status, check, detail)


def _http_url_ok(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    p = urlparse(url)
    return p.scheme in ("http", "https") and bool(p.netloc)


def check_python() -> list[Result]:
    v = sys.version_info
    ok = (v.major, v.minor) >= (3, 11)
    return [(PASS if ok else FAIL, "python", f"{v.major}.{v.minor}.{v.micro}" + ("" if ok else " (need >= 3.11)"))]


def check_dependencies() -> list[Result]:
    out = []
    for mod in DEPENDENCIES:
        try:
            importlib.import_module(mod)
            out.append((PASS, f"dependency {mod}", "importable"))
        except ImportError as e:
            out.append((FAIL, f"dependency {mod}", f"not importable ({e}); run `uv sync`"))
    return out


def check_config(cfg: dict[str, Any]) -> list[Result]:
    out: list[Result] = []
    missing = [s for s in REQUIRED_SECTIONS if s not in cfg]
    if missing:
        return [(FAIL, "config sections", f"missing {missing}")]
    out.append((PASS, "config sections", "all required sections present"))
    s1, s4, s5 = cfg["stage1"], cfg["stage4"], cfg["stage5"]

    def need(cond: bool, name: str, ok_msg: str, bad_msg: str) -> None:
        out.append((PASS if cond else FAIL, name, ok_msg if cond else bad_msg))

    ms = s1.get("min_stars")
    need(isinstance(ms, int) and not isinstance(ms, bool) and ms >= 0, "stage1.min_stars", str(ms),
         f"must be a non-negative integer, got {ms!r}")
    d = s1.get("last_commit_after")
    try:
        date.fromisoformat(str(d))
        need(True, "stage1.last_commit_after", str(d), "")
    except ValueError:
        need(False, "stage1.last_commit_after", "", f"must be YYYY-MM-DD, got {d!r}")
    frac = s5.get("sample_fraction")
    need(isinstance(frac, (int, float)) and 0 < frac <= 1, "stage5.sample_fraction", str(frac),
         f"must be in (0, 1], got {frac!r}")
    mn = s5.get("min_sample_size")
    need(isinstance(mn, int) and mn >= 1, "stage5.min_sample_size", str(mn), f"must be a positive integer, got {mn!r}")
    seed = s5.get("seed")
    need(isinstance(seed, int) and not isinstance(seed, bool), "stage5.seed", str(seed),
         f"must be an integer, got {seed!r}")
    kws = cfg["stage2"].get("keywords")
    need(isinstance(kws, list) and len(kws) > 0, "stage2.keywords", f"{len(kws or [])} keywords",
         "must be a non-empty list")
    need(isinstance(cfg.get("researcher"), str) and bool(cfg.get("researcher")), "researcher",
         str(cfg.get("researcher")), "must be a non-empty string")
    need(_http_url_ok(cfg["github"].get("api_url")) and _http_url_ok(cfg["github"].get("graphql_url")),
         "github urls", "well-formed", "github.api_url / graphql_url must be http(s) URLs")
    bs = s4.get("batch_size")
    need(isinstance(bs, int) and bs >= 1, "stage4.batch_size", str(bs), f"must be a positive integer, got {bs!r}")
    return out


def check_patterns(cfg: dict[str, Any]) -> list[Result]:
    """Every domain pattern/template key is present, well-typed, and every regex compiles; prompt files render."""
    errors = validate_config(cfg)
    if errors:
        return [(FAIL, "config keys", e) for e in errors]
    out: list[Result] = [(PASS, "config keys", "all required keys present; all regexes compile")]
    s4 = cfg["stage4"]
    dummy_system = dict(scheme="", other="", levels="", max_sentences=0)
    dummy_user = dict(repo="", url="", labels="", text="", commit_messages="", diff="")
    for key, dummy in (("system_prompt_file", dummy_system), ("user_prompt_file", dummy_user)):
        path = Path(s4[key])
        try:
            fmt(read_template(path), **dummy)
            out.append((PASS, f"stage4.{key}", f"{path} renders"))
        except ConfigError as e:
            out.append((FAIL, f"stage4.{key}", str(e)))
    return out


def check_aliases(cfg: dict[str, Any]) -> list[Result]:
    a = cfg["aliases"]
    if not a["enabled"]:
        return [(WARN, "aliases", "alias-aware matching disabled (aliases.enabled: false); only literal keywords/markers match")]
    kws = set(cfg["stage2"]["keywords"]) | set(cfg["stage3"]["boundary_keywords_in_text_or_diff"])
    marks = set(cfg["stage2"]["pyo3_file_markers"]) | set(cfg["stage3"]["binding_rust_markers"])
    out: list[Result] = [(PASS, "aliases", f"enabled: {len(a['canonical'])} canonical entries, {len(a['definitions'])} definition patterns, "
                                           f"max_depth={a['max_depth']}, ref={a['ref']}")]
    for e in a["canonical"]:
        for k in e["keywords"]:
            if k not in kws:
                out.append((WARN, "aliases.canonical", f"keyword {k!r} (names {e['names']}) is in no stage2/stage3 keyword list, so it never matches"))
        for m in e["markers"]:
            if m not in marks:
                out.append((WARN, "aliases.canonical", f"marker {m!r} (names {e['names']}) is in no stage2/stage3 marker list, so it never matches"))
    out += check_tree_sitter(cfg)
    return out


def check_tree_sitter(cfg: dict[str, Any]) -> list[Result]:
    """tree-sitter + grammar import, and every configured node kind / field name exists in the grammar."""
    from .aliases_ast import AstUnavailable, language

    a, ab = cfg["aliases"], cfg["stage3"]["ast_binding"]
    if a["engine"] != "tree_sitter" and not ab["enabled"]:
        return [(PASS, "aliases.engine", f"{a['engine']} (tree-sitter not used)")]
    try:
        lang = language(cfg)
    except AstUnavailable as exc:
        level = WARN if a["fallback_to_regex"] else FAIL
        return [(level, "aliases.engine", f"{exc}" + ("; regex fallback will be used" if a["fallback_to_regex"] else ""))]
    t = a["tree_sitter"]
    kinds = set(t["kinds"]["scope"]) | set(ab["attribute_kinds"]) | set(ab["identifier_kinds"])
    for k, v in t["kinds"].items():
        if k != "scope":
            kinds |= set(v)
    bad = sorted(k for k in kinds if not lang.id_for_node_kind(k, True) and not lang.id_for_node_kind(k, False))
    bad_f = sorted(f for f in t["fields"].values() if not lang.field_id_for_name(f))
    out: list[Result] = [(PASS, "aliases.engine", f"{a['engine']}: grammar {t['language_module']} loaded, {len(kinds)} node kinds checked")]
    if bad:
        out.append((FAIL, "aliases.tree_sitter.kinds", f"node kinds not in the grammar: {bad}"))
    if bad_f:
        out.append((FAIL, "aliases.tree_sitter.fields", f"field names not in the grammar: {bad_f}"))
    return out


def check_discovery(cfg: dict[str, Any]) -> list[Result]:
    from .discovery import enabled, read_extra_repos

    names = list(cfg["stage1"]["discovery"].keys() & {"crates_io", "code_search", "repo_search", "extra_repos"})
    names.sort()
    on = [n for n in names if enabled(cfg, n)]
    if not on:
        return [(FAIL, "stage1 discovery", "no discovery source enabled in stage1.discovery")]
    out: list[Result] = [(PASS, "stage1 discovery", "enabled: " + ", ".join(on))]
    if "crates_io" not in on:
        out.append((WARN, "stage1 discovery", "crates.io disabled: published_on_crates_io is still checked per repo if check_published is true"))
    if "extra_repos" in on:
        f = Path(cfg["stage1"]["discovery"]["extra_repos"].get("file", ""))
        if not f.is_file():
            out.append((FAIL, "extra_repos file", f"{f} not found"))
        else:
            out.append((PASS, "extra_repos file", f"{f}: {len(read_extra_repos(cfg, f))} repositories"))
    return out


def check_github(cfg: dict[str, Any], offline: bool, env: dict[str, str], session: Any) -> list[Result]:
    g = cfg["github"]
    name = g.get("token_env", "")
    token = env.get(name, "")
    if not token:
        return [(FAIL, f"github token (${name})", "not set; stage 1/2 need it for realistic rate limits and code search")]
    out = [(PASS, f"github token (${name})", "set")]
    if offline:
        return out + [(WARN, "github /rate_limit", "skipped (--offline)")]
    try:
        r = session.get(g["api_url"].rstrip("/") + "/" + g["endpoints"]["rate_limit"], timeout=g["timeout_seconds"],
                        headers={"Authorization": f"Bearer {token}", "Accept": g["accept_header"],
                                 "User-Agent": g["user_agent"]})
        if r.status_code == 200:
            core = r.json().get("resources", {}).get("core", {})
            out.append((PASS, "github /rate_limit", f"authenticated; core {core.get('remaining')}/{core.get('limit')} remaining"))
        elif r.status_code in (401, 403):
            out.append((FAIL, "github /rate_limit", f"token rejected (HTTP {r.status_code})"))
        else:
            out.append((WARN, "github /rate_limit", f"unexpected HTTP {r.status_code}"))
    except Exception as e:  # network errors are environment problems, not config errors
        out.append((WARN, "github /rate_limit", f"request failed: {type(e).__name__}"))
    return out


def check_llm(cfg: dict[str, Any], offline: bool, env: dict[str, str], session: Any) -> list[Result]:
    s4 = cfg["stage4"]
    out: list[Result] = []
    base = s4.get("base_url")
    url_ok = _http_url_ok(base)
    out.append((PASS if url_ok else FAIL, "llm base_url", str(base) if url_ok else f"not a valid http(s) URL: {base!r}"))
    name = s4.get("api_key_env", "")
    key = env.get(name, "")
    out.append((PASS, f"llm api key (${name})", "set") if key else
               (FAIL, f"llm api key (${name})", "not set; stage 4 needs it"))
    out.append((PASS if s4.get("model") else FAIL, "llm model", str(s4.get("model") or "missing")))
    if offline:
        out.append((WARN, "llm ping", "skipped (--offline)"))
    elif key and url_ok:
        try:
            r = session.get(base.rstrip("/") + "/models", headers={"Authorization": f"Bearer {key}"}, timeout=15)
            if r.status_code == 200:
                out.append((PASS, "llm ping", "GET /models ok"))
            elif r.status_code in (401, 403):
                out.append((FAIL, "llm ping", f"key rejected (HTTP {r.status_code})"))
            else:
                out.append((WARN, "llm ping", f"unexpected HTTP {r.status_code} (server may not expose /models)"))
        except Exception as e:
            out.append((WARN, "llm ping", f"request failed: {type(e).__name__}"))
    return out


def check_categories(cfg: dict[str, Any]) -> list[Result]:
    path = Path(cfg["paths"]["categories_file"])
    if not path.exists():
        return [(FAIL, "categories file", f"{path} not found")]
    try:
        cats = load_categories(cfg)
    except (ConfigError, yaml.YAMLError, OSError) as e:
        return [(FAIL, "categories file", f"{path}: {e}")]
    names = {c["name"] for c in cats}
    if "PLACEHOLDER" in path.read_text(encoding="utf-8") or names <= PLACEHOLDER_NAMES:
        return [(WARN, "categories file", f"{path} is the placeholder template; point paths.categories_file at the real scheme")]
    return [(PASS, "categories file", f"{path}: {len(cats)} categories")]


def _writable(d: Path) -> bool:
    if d.is_dir():
        try:
            with tempfile.NamedTemporaryFile(dir=d):
                return True
        except OSError:
            return False
    parent = d
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return parent.is_dir() and os.access(parent, os.W_OK)


def check_dirs(cfg: dict[str, Any]) -> list[Result]:
    out = []
    for k in ("raw", "interim", "final"):
        d = Path(cfg["paths"][f"{k}_dir"])
        out.append((PASS if _writable(d) else FAIL, f"data dir {k}", f"{d} " + ("writable" if _writable(d) else "not writable")))
    return out


def check_git(root: Path) -> list[Result]:
    def git(*a: str) -> str:
        return subprocess.run(["git", *a], cwd=root, capture_output=True, text=True, check=True).stdout.strip()

    try:
        git("--version")
    except (OSError, subprocess.CalledProcessError):
        return [(FAIL, "git", "git not available (needed for provenance)")]
    try:
        sha = git("rev-parse", "HEAD")
    except subprocess.CalledProcessError:
        return [(WARN, "git commit", "not a git repository or no commits; provenance will lack the pipeline commit")]
    dirty = bool(git("status", "--porcelain"))
    return [(PASS if not dirty else WARN, "git commit", sha[:12] + (" (working tree dirty; recorded in provenance)" if dirty else ""))]


def check_clones(cfg: dict[str, Any]) -> list[Result]:
    """Stage 2 reads commits, diffs and sources from local clones: git must run and the clone directory must be writable."""
    g = cfg["git"]
    try:
        ver = subprocess.run([g["executable"], "--version"], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return [(FAIL, "git (clones)", f"{g['executable']!r} not runnable; stage 2 needs it to clone repositories")]
    d = Path(g["clone_dir"])
    ok = _writable(d)
    return [(PASS, "git (clones)", ver), (PASS if ok else FAIL, "git clone_dir", f"{d} " + ("writable" if ok else "not writable"))]


def check_cache(cfg: dict[str, Any]) -> list[Result]:
    c = cfg["cache"]
    if not c["enabled"]:
        return [(WARN, "repo cache", "disabled (cache.enabled=false): every run re-fetches all repositories")]
    path = Path(c["path"])
    if not _writable(path.parent):
        return [(FAIL, "repo cache", f"{path.parent} not writable")]
    from .common.jsonl import read_jsonl

    n = len(read_jsonl(path)) if path.exists() else 0
    ttl = "never expires" if c["ttl_days"] is None else f"ttl {c['ttl_days']} days"
    return [(PASS, "repo cache", f"{path}: {n} entries, {ttl}")]


def check_state(cfg: dict[str, Any]) -> list[Result]:
    import json

    interim = Path(cfg["paths"]["interim_dir"])
    out = []
    for stage, fname in CHECKPOINTS.items():
        p = interim / fname
        if not p.exists():
            out.append((PASS, f"checkpoint {stage}", "none (fresh start)"))
            continue
        try:
            n = len(json.loads(p.read_text(encoding="utf-8")).get("done", []))
            out.append((WARN, f"checkpoint {stage}", f"{n} units done; use --resume to continue, otherwise it is reset"))
        except (json.JSONDecodeError, OSError):
            out.append((WARN, f"checkpoint {stage}", "unreadable; it will be ignored on resume"))
    return out


def run_checks(cfg: dict[str, Any], offline: bool = False, env: dict[str, str] | None = None,
               session: Any = None, root: Path | None = None) -> list[Result]:
    env = os.environ if env is None else env
    if session is None and not offline:
        import requests

        session = requests.Session()
    root = root or Path(__file__).resolve().parent.parent
    return (check_python() + check_dependencies() + check_config(cfg) + check_patterns(cfg) + check_aliases(cfg) + check_clones(cfg) + check_cache(cfg) + check_discovery(cfg) + check_github(cfg, offline, env, session)
            + check_llm(cfg, offline, env, session) + check_categories(cfg) + check_dirs(cfg)
            + check_git(root) + check_state(cfg))


def report(results: list[Result], out: Callable[[str], None] = print) -> int:
    for status, name, detail in results:
        out(f"[{status}] {name}: {detail}")
    counts = {s: sum(1 for r in results if r[0] == s) for s in (PASS, WARN, FAIL)}
    out(f"\n{counts[PASS]} passed, {counts[WARN]} warnings, {counts[FAIL]} failed")
    return 1 if counts[FAIL] else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Check the environment and configuration (no expensive calls)")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--offline", action="store_true", help="skip network checks")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except FileNotFoundError:
        return report(check_python() + [(FAIL, "config", f"{args.config} not found")])
    except (ConfigError, yaml.YAMLError) as e:
        return report(check_python() + [(FAIL, "config", str(e))])
    return report(run_checks(cfg, offline=args.offline))


if __name__ == "__main__":
    sys.exit(main())
