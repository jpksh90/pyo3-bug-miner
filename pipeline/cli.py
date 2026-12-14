"""Single entry point: `pyo3-bug-miner <subcommand> [--config config.yaml]`."""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from typing import Any

from .common.cli import add_refresh_args

STAGE_COMMANDS = {  # subcommand -> (stage id, module, help)
    "repos": ("1", "stage1_repos", "stage 1: find qualifying PyO3 repositories"),
    "mine": ("2", "stage2_mine", "stage 2: mine candidate issues/PRs/commits"),
    "filter": ("3", "stage3_filter", "stage 3: dedupe and filter candidates"),
    "classify": ("4", "stage4_classify", "stage 4: LLM classification"),
    "validate": ("5", "stage5_validate", "stage 5: validation sample"),
}
STAGE_IDS = ["1", "2", "3", "4", "5"]
COMMANDS = ["doctor", *STAGE_COMMANDS, "provenance", "agreement", "run", "restart"]


def parse_stages(spec: str) -> list[str]:
    if spec.strip().lower() == "all":
        return list(STAGE_IDS)
    out: list[str] = []
    for tok in spec.split(","):
        tok = tok.strip()
        if "-" in tok:
            a, b = tok.split("-", 1)
            out += [str(i) for i in range(int(a), int(b) + 1)]
        elif tok:
            out.append(tok)
    bad = [s for s in out if s not in STAGE_IDS]
    if bad:
        raise SystemExit(f"unknown stage(s): {bad}; valid: 1-5 or all")
    return sorted(set(out), key=int)


def _stage_fn(stage_id: str):
    import importlib

    for cmd, (sid, module, _) in STAGE_COMMANDS.items():
        if sid == stage_id:
            return module, importlib.import_module(f"pipeline.{module}").run
    raise KeyError(stage_id)


CACHED_STAGES = {"1", "2"}


def run_all(cfg: dict[str, Any], stages: list[str], resume: bool, refresh: bool = False,
            refresh_repos: tuple[str, ...] = ()) -> int:
    from . import provenance
    from .common import get_logger

    log = get_logger()
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log.info("researcher=%s stages=%s resume=%s", cfg["researcher"], stages, resume)
    log.info("sampling seed=%s", cfg["stage5"]["seed"])
    for s in stages:
        name, fn = _stage_fn(s)
        log.info("=== %s ===", name)
        extra = {"refresh": refresh, "refresh_repos": refresh_repos} if s in CACHED_STAGES else {}
        log.info("%s counts: %s", name, fn(cfg, resume=resume, **extra))
    path = provenance.write(cfg, {"started_at": started, "stages_run": stages, "resumed": resume})
    log.info("provenance written to %s", path)
    return 0


def restart_cmd(cfg: dict[str, Any], args: argparse.Namespace, ask=input, interactive: bool | None = None) -> int:
    from . import restart
    from .common import get_logger

    log = get_logger()
    paths = restart.plan(cfg, args.from_stage, args.purge_cache, args.purge_repo_cache)
    archive = args.archive or cfg["restart"]["archive_by_default"]
    verb = "archive" if archive else "delete"
    print(f"Restart from stage {args.from_stage}: will {verb} {len(paths)} item(s):")
    for p in paths:
        print(f"  {p}")
    if archive and paths:
        print(f"Archive destination: {restart.archive_target(cfg)}")
    if args.dry_run:
        print("Dry run: nothing changed.")
        return 0
    if paths and not args.yes:
        if interactive is None:
            interactive = sys.stdin.isatty()
        if not interactive or ask("Proceed? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Aborted (pass --yes to skip the confirmation).")
            return 1
    dest = restart.execute(cfg, paths, archive)
    if dest is not None:
        log.info("previous outputs archived to %s", dest)
    stages = [s for s in STAGE_IDS if int(s) >= args.from_stage]
    return run_all(cfg, stages, resume=False, refresh=args.refresh, refresh_repos=tuple(args.refresh_repo))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="pyo3-bug-miner", description="PyO3 Python-Rust boundary bug mining pipeline")
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, help_: str, resume: bool = True, cached: bool = False) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_, description=help_)
        p.add_argument("--config", default="config.yaml")
        if resume:
            p.add_argument("--resume", action="store_true", help="continue from checkpoints instead of starting over")
        if cached:
            add_refresh_args(p)
        return p

    d = add("doctor", "check environment and configuration (no expensive calls)", resume=False)
    d.add_argument("--offline", action="store_true", help="skip network checks")
    for name, (_, _, h) in STAGE_COMMANDS.items():
        add(name, h, cached=STAGE_COMMANDS[name][0] in CACHED_STAGES)
    add("provenance", "write data/final/provenance.json")
    r = add("run", "run stages in order (default: all) and write provenance", cached=True)
    r.add_argument("--stages", default="all", help="e.g. all | 1,2 | 3-5")
    rs = add("restart", "clear checkpoints/outputs from a stage onward, then run again from scratch", resume=False, cached=True)
    rs.add_argument("--from-stage", type=int, default=1, metavar="N", help="clear stage N and everything downstream (default 1)")
    rs.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    rs.add_argument("--dry-run", action="store_true", help="only list what would be deleted; change nothing")
    rs.add_argument("--archive", action="store_true", help="move the old outputs to restart.archive_dir instead of deleting them")
    rs.add_argument("--purge-cache", action="store_true", help="also delete the raw API response cache (paths.raw_dir)")
    rs.add_argument("--purge-repo-cache", action="store_true", help="also delete the repository cache (cache.path)")
    sub.add_parser("agreement", help="Cohen's kappa and confusion matrices for validation labels "
                   "(options as in agreement.py --help)")
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "agreement":  # its options are defined by agreement.py itself
        import agreement

        return agreement.main(argv[1:])
    args = build_parser().parse_args(argv)
    cmd = args.command
    if cmd == "doctor":
        from . import doctor

        return doctor.main(["--config", args.config] + (["--offline"] if args.offline else []))
    from .common import ConfigError, load_config

    cfg = load_config(args.config)
    try:
        return _dispatch(cmd, cfg, args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _dispatch(cmd: str, cfg: dict[str, Any], args: argparse.Namespace) -> int:
    if cmd == "restart":
        return restart_cmd(cfg, args)
    if cmd == "run":
        return run_all(cfg, parse_stages(args.stages), args.resume, args.refresh, tuple(args.refresh_repo))
    if cmd == "provenance":
        from . import provenance

        provenance.run(cfg, resume=args.resume)
        return 0
    _, fn = _stage_fn(STAGE_COMMANDS[cmd][0])
    extra = {"refresh": args.refresh, "refresh_repos": tuple(args.refresh_repo)} if STAGE_COMMANDS[cmd][0] in CACHED_STAGES else {}
    fn(cfg, resume=args.resume, **extra)
    return 0


if __name__ == "__main__":
    sys.exit(main())
