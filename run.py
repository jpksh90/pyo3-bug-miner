#!/usr/bin/env python3
"""Compatibility wrapper: `python run.py --config config.yaml [--stages 3-5] [--resume]` is
`pyo3-bug-miner run ...`; `python run.py <subcommand> ...` also works."""
from __future__ import annotations

import sys

from pipeline.cli import COMMANDS, main as cli_main


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in COMMANDS:
        argv = ["run", *argv]
    return cli_main(argv)


if __name__ == "__main__":
    sys.exit(main())
