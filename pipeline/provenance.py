"""Provenance record: everything needed to reproduce a run, written to data/final/provenance.json."""
from __future__ import annotations

import json
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

from .common import dir_for
from .common.jsonl import read_jsonl
from .common.text import utcnow_iso


def _alias_engine(cfg: dict[str, Any], interim: Any) -> dict[str, Any]:
    path = interim / "repo_aliases.jsonl"
    per_repo: dict[str, int] = {}
    for r in read_jsonl(path) if path.exists() else []:
        eng = (r.get("meta") or {}).get("engine", "unknown")
        per_repo[eng] = per_repo.get(eng, 0) + 1
    a = cfg["aliases"]
    return {"configured": a["engine"], "fallback_to_regex": a["fallback_to_regex"], "repos_by_engine_used": per_repo}


def git_info(root: Path | None = None) -> dict[str, Any]:
    root = root or Path(__file__).resolve().parent.parent

    def git(*args: str) -> str | None:
        try:
            return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return None

    status = git("status", "--porcelain")
    return {"commit": git("rev-parse", "HEAD"), "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": bool(status) if status is not None else None}


def _count(path: Path) -> int:
    return len(read_jsonl(path)) if path.exists() else 0


def compute_counts(cfg: dict[str, Any]) -> dict[str, Any]:
    interim = dir_for(cfg, "interim")
    final = dir_for(cfg, "final")
    classified = read_jsonl(interim / "classified.jsonl") if (interim / "classified.jsonl").exists() else []
    seen = {r["bug_id"] for r in classified}
    other = cfg["stage4"]["other_label"]
    sample = interim / "stage5_meta.json"
    return {
        "stage1_repos": {"found": _count(interim / "repos_candidates.jsonl"), "included": _count(interim / "repos.jsonl"),
                         "excluded": _count(interim / "repos_excluded.jsonl")},
        "stage2_candidates": _count(interim / "candidates.jsonl"),
        "stage3": {"filtered_kept": _count(interim / "bugs_filtered.jsonl"),
                   "exclusion_log_rows": _count(interim / "exclusions.jsonl")},
        "stage4_classified": len(seen),
        "stage4_unclassified_other": sum(1 for r in classified if r["category"] == other),
        "stage5_validation_sample": json.loads(sample.read_text())["sample_size"] if sample.exists() else 0,
    }


def write(cfg: dict[str, Any], run_info: dict[str, Any] | None = None) -> Path:
    interim = dir_for(cfg, "interim")
    final = dir_for(cfg, "final")
    repos = read_jsonl(interim / "repos.jsonl") if (interim / "repos.jsonl").exists() else []
    s5 = interim / "stage5_meta.json"
    classified = read_jsonl(interim / "classified.jsonl") if (interim / "classified.jsonl").exists() else []
    prompt_file = interim / "classifier_prompt.txt"
    prov = {
        "researcher": cfg["researcher"],
        "generated_at": utcnow_iso(),
        "run": run_info or {},
        "pipeline_code": git_info(),
        "environment": {"python": sys.version.split()[0], "platform": platform.platform()},
        "config": {k: v for k, v in cfg.items() if not k.startswith("_")},
        "config_file": cfg.get("_config_path"),
        "repos": [{"full_name": r["full_name"], "commit_sha": r["commit_sha"], "date_mined": r.get("date_mined"),
                   "stars": r["stars"], "pyo3_versions": r["pyo3_versions"]} for r in repos],
        "classifier": {
            "model_requested": cfg["stage4"]["model"],
            "model_version_note": cfg["stage4"].get("model_version"),
            "models_served": sorted({r.get("classifier_model_served") for r in classified if r.get("classifier_model_served")}),
            "base_url": cfg["stage4"]["base_url"],
            "temperature": cfg["stage4"]["temperature"],
            "prompt_files": {"system": cfg["stage4"]["system_prompt_file"], "user": cfg["stage4"]["user_prompt_file"]},
            "prompt_sha256": next((r["prompt_sha256"] for r in classified if r.get("prompt_sha256")), None),
            "prompt": prompt_file.read_text(encoding="utf-8") if prompt_file.exists() else None,
        },
        "repo_cache": {"enabled": cfg["cache"]["enabled"], "path": cfg["cache"]["path"], "ttl_days": cfg["cache"]["ttl_days"],
                       "per_stage": json.loads((interim / "cache_stats.json").read_text()) if (interim / "cache_stats.json").exists() else {}},
        "alias_engine": _alias_engine(cfg, interim),
        "sampling": json.loads(s5.read_text()) if s5.exists() else None,
        "seed": cfg["stage5"]["seed"],
        "counts": compute_counts(cfg),
    }
    out = final / "provenance.json"
    out.write_text(json.dumps(prov, indent=2, sort_keys=True, default=str), encoding="utf-8")
    return out


def run(cfg: dict[str, Any], resume: bool = True) -> dict[str, int]:
    write(cfg)
    return {}


if __name__ == "__main__":
    from .common.cli import stage_main

    raise SystemExit(stage_main(run))
