"""Console-script entry points (see [project.scripts] in pyproject.toml)."""
from __future__ import annotations

from .common.cli import stage_main


def _entry(module: str) -> int:
    import importlib

    mod = importlib.import_module(f"pipeline.{module}")
    return stage_main(mod.run)


def stage1() -> int:
    return _entry("stage1_repos")


def stage2() -> int:
    return _entry("stage2_mine")


def stage3() -> int:
    return _entry("stage3_filter")


def stage4() -> int:
    return _entry("stage4_classify")


def stage5() -> int:
    return _entry("stage5_validate")


def provenance() -> int:
    return _entry("provenance")
