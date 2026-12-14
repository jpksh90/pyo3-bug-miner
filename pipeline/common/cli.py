"""Tiny CLI so each stage script can run on its own: python -m pipeline.stageN_xxx --config config.yaml"""
from __future__ import annotations

import argparse
from typing import Any, Callable

from .config import load_config


def add_refresh_args(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--refresh", action="store_true", help="ignore the repository cache for all repositories")
    ap.add_argument("--refresh-repo", action="append", default=[], metavar="OWNER/NAME",
                    help="ignore the repository cache for this repository (repeatable)")


def stage_main(run: Callable[..., Any], argv: list[str] | None = None, cached: bool = False) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--resume", action="store_true", help="continue from checkpoints instead of starting over")
    if cached:
        add_refresh_args(ap)
    args = ap.parse_args(argv)
    extra = {"refresh": args.refresh, "refresh_repos": tuple(args.refresh_repo)} if cached else {}
    run(load_config(args.config), resume=args.resume, **extra)
    return 0
