"""Tiny CLI so each stage script can run on its own: python -m pipeline.stageN_xxx --config config.yaml"""
from __future__ import annotations

import argparse
from typing import Any, Callable

from .config import load_config


def stage_main(run: Callable[..., Any], argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--resume", action="store_true", help="continue from checkpoints instead of starting over")
    args = ap.parse_args(argv)
    run(load_config(args.config), resume=args.resume)
    return 0
