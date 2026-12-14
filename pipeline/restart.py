"""`restart`: clear checkpoints and outputs from a given stage onward so the pipeline can run again from scratch.

What is cleared comes entirely from config.yaml (`restart.*`). Only files inside paths.interim_dir / paths.final_dir
(plus, on request, the raw HTTP cache and the repository cache) are ever touched; categories, prompts and config never are.
"""
from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .common import ConfigError


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def plan(cfg: dict[str, Any], from_stage: int, purge_cache: bool = False, purge_repo_cache: bool = False) -> list[Path]:
    """Existing paths that a restart from `from_stage` would remove."""
    if not 1 <= from_stage <= 5:
        raise ConfigError(f"--from-stage must be 1-5, got {from_stage}")
    r = cfg["restart"]
    dirs = {"interim": Path(cfg["paths"]["interim_dir"]), "final": Path(cfg["paths"]["final_dir"])}
    groups = [r["always_files"]] + [r["stage_files"][f"stage{i}"] for i in range(from_stage, 6)]
    out: list[Path] = []
    for g in groups:
        for kind, root in dirs.items():
            for name in g.get(kind, []):
                p = root / name
                if not _inside(p, root):
                    raise ConfigError(f"restart file {name!r} resolves outside {root}")
                if p.exists() and p not in out:
                    out.append(p)
    if purge_cache:
        raw = Path(cfg["paths"]["raw_dir"])
        out += sorted(raw.iterdir()) if raw.is_dir() else []
    if purge_repo_cache and cfg["cache"]["enabled"]:
        p = Path(cfg["cache"]["path"])
        if p.exists():
            out.append(p)
    return out


def archive_target(cfg: dict[str, Any], now: datetime | None = None) -> Path:
    r = cfg["restart"]
    stamp = (now or datetime.now(timezone.utc)).strftime(r["timestamp_format"])
    return Path(r["archive_dir"].format(timestamp=stamp))


def _relative_key(cfg: dict[str, Any], p: Path) -> Path:
    """Path of `p` under the archive dir: interim/…, final/…, raw/…, or cache/<name>."""
    for label, root in (("interim", cfg["paths"]["interim_dir"]), ("final", cfg["paths"]["final_dir"]), ("raw", cfg["paths"]["raw_dir"])):
        if _inside(p, Path(root)):
            return Path(label) / p.resolve().relative_to(Path(root).resolve())
    return Path("cache") / p.name


def execute(cfg: dict[str, Any], paths: list[Path], archive: bool, now: datetime | None = None) -> Path | None:
    dest = archive_target(cfg, now) if archive else None
    for p in paths:
        if dest is not None and not _inside(p, Path(cfg["paths"]["raw_dir"])):  # raw responses are never archived
            target = dest / _relative_key(cfg, p)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(target))
        elif p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()
    return dest
