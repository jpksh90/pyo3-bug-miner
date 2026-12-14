#!/usr/bin/env python3
"""Pipeline orchestrator.

  python run.py --config config.yaml                    # all stages
  python run.py --config config.yaml --stages 3,4,5     # selected stages (1-5, provenance)
  python run.py --config config.yaml --resume           # continue from checkpoints

Each stage reads the previous stage's files from data/, so stages can be re-run independently.
Without --resume every selected stage starts from scratch (its checkpoint and outputs are reset;
the raw API cache in data/raw/ is kept, so re-fetching is cheap).
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from typing import Any

from pipeline import provenance, stage1_repos, stage2_mine, stage3_filter, stage4_classify, stage5_validate
from pipeline.common import get_logger, load_config

STAGES = {
    "1": ("stage1_repos", stage1_repos.run),
    "2": ("stage2_mine", stage2_mine.run),
    "3": ("stage3_filter", stage3_filter.run),
    "4": ("stage4_classify", stage4_classify.run),
    "5": ("stage5_validate", stage5_validate.run),
}

log = get_logger()


def parse_stages(spec: str) -> list[str]:
    if spec.strip().lower() == "all":
        return list(STAGES)
    out = []
    for tok in spec.split(","):
        tok = tok.strip()
        if "-" in tok:
            a, b = tok.split("-", 1)
            out += [str(i) for i in range(int(a), int(b) + 1)]
        elif tok:
            out.append(tok)
    bad = [s for s in out if s not in STAGES]
    if bad:
        raise SystemExit(f"unknown stage(s): {bad}; valid: 1-5 or all")
    return sorted(set(out), key=int)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="PyO3 Python-Rust boundary bug mining pipeline")
    ap.add_argument("command", nargs="?", choices=["doctor"], help="`doctor` checks the environment and exits")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--offline", action="store_true", help="with doctor: skip network checks")
    ap.add_argument("--stages", default="all", help="e.g. all | 1,2 | 3-5")
    ap.add_argument("--resume", action="store_true", help="resume from checkpoints")
    args = ap.parse_args(argv)
    if args.command == "doctor" or args.stages == "doctor":
        from pipeline import doctor

        return doctor.main(["--config", args.config] + (["--offline"] if args.offline else []))
    cfg: dict[str, Any] = load_config(args.config)
    stages = parse_stages(args.stages)
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log.info("researcher=%s stages=%s resume=%s", cfg["researcher"], stages, args.resume)
    log.info("sampling seed=%s", cfg["stage5"]["seed"])
    for s in stages:
        name, fn = STAGES[s]
        log.info("=== %s ===", name)
        counts = fn(cfg, resume=args.resume)
        log.info("%s counts: %s", name, counts)
    path = provenance.write(cfg, {"started_at": started, "stages_run": stages, "resumed": args.resume})
    log.info("provenance written to %s", path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
