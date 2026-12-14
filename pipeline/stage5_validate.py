"""Stage 5: stratified validation sample for human labelling.

Input:  data/final/bugs.csv
Output: data/final/validation_sample.csv  (agent label hidden; empty columns for two human labellers)
        data/interim/validation_key.csv   (agent labels for the sampled bugs; used only by agreement.py)
        data/interim/stage5_meta.json     (seed, sizes, strata)
Sampling: proportional stratified random sample (strata = agent category) of
max(min_sample_size, ceil(sample_fraction * N)) bugs, drawn with random.Random(seed); the seed is logged.
"""
from __future__ import annotations

import json
import math
import random
from collections import defaultdict
from typing import Any

from .common import dir_for, get_logger
from .common.text import read_csv, write_csv

log = get_logger()

SAMPLE_FIELDS = ["bug_id", "url", "repo", "title", "labeller1_category", "labeller1_sub_category",
                 "labeller2_category", "labeller2_sub_category", "labeller_notes"]
KEY_FIELDS = ["bug_id", "agent_category", "agent_sub_category", "agent_confidence"]


def sample_size(n: int, fraction: float, minimum: int) -> int:
    return min(n, max(minimum, math.ceil(fraction * n)))


def allocate(strata_sizes: dict[str, int], total: int) -> dict[str, int]:
    """Proportional allocation (largest remainder), at least one per stratum when the budget allows."""
    n = sum(strata_sizes.values())
    if total >= n:
        return dict(strata_sizes)
    raw = {k: v * total / n for k, v in strata_sizes.items()}
    alloc = {k: min(strata_sizes[k], int(math.floor(r))) for k, r in raw.items()}
    if total >= len(strata_sizes):
        alloc = {k: max(1, a) for k, a in alloc.items()}
    # fix up to hit `total` exactly
    order = sorted(raw, key=lambda k: (raw[k] - math.floor(raw[k]), k), reverse=True)
    while sum(alloc.values()) < total:
        progressed = False
        for k in order:
            if alloc[k] < strata_sizes[k] and sum(alloc.values()) < total:
                alloc[k] += 1
                progressed = True
        if not progressed:
            break
    while sum(alloc.values()) > total:
        k = max(alloc, key=lambda x: (alloc[x], x))
        if alloc[k] <= 1:
            break
        alloc[k] -= 1
    return alloc


def draw_sample(rows: list[dict[str, str]], strata_key: str, fraction: float, minimum: int, seed: int) -> list[dict[str, str]]:
    rng = random.Random(seed)
    strata: dict[str, list[dict[str, str]]] = defaultdict(list)
    for r in sorted(rows, key=lambda r: r["bug_id"]):
        strata[r[strata_key]].append(r)
    total = sample_size(len(rows), fraction, minimum)
    alloc = allocate({k: len(v) for k, v in strata.items()}, total)
    chosen: list[dict[str, str]] = []
    for k in sorted(strata):
        chosen += rng.sample(strata[k], alloc[k])
    rng.shuffle(chosen)  # hide stratum structure from labellers
    return chosen


def run(cfg: dict[str, Any], resume: bool = True) -> dict[str, int]:
    s5 = cfg["stage5"]
    final, interim = dir_for(cfg, "final"), dir_for(cfg, "interim")
    rows = read_csv(final / "bugs.csv")
    key = {"category": "category"}.get(s5.get("stratify_by", "category"), s5.get("stratify_by", "category"))
    log.info("stage5: sampling with seed=%s fraction=%s min=%s from %d bugs", s5["seed"], s5["sample_fraction"], s5["min_sample_size"], len(rows))
    chosen = draw_sample(rows, key, s5["sample_fraction"], s5["min_sample_size"], int(s5["seed"]))
    sample = [{"bug_id": r["bug_id"], "url": r["url"], "repo": r["repo"], "title": r["title"]} for r in chosen]
    keyrows = [{"bug_id": r["bug_id"], "agent_category": r["category"], "agent_sub_category": r["sub_category"],
                "agent_confidence": r["confidence"]} for r in chosen]
    write_csv(final / "validation_sample.csv", sample, SAMPLE_FIELDS)
    write_csv(interim / "validation_key.csv", keyrows, KEY_FIELDS)
    strata_counts: dict[str, int] = defaultdict(int)
    for r in chosen:
        strata_counts[r[key]] += 1
    meta = {"seed": int(s5["seed"]), "population": len(rows), "sample_size": len(chosen),
            "sample_fraction": s5["sample_fraction"], "min_sample_size": s5["min_sample_size"], "strata": dict(strata_counts)}
    (interim / "stage5_meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")
    return {"validation_sample": len(chosen)}


if __name__ == "__main__":
    from .common.cli import stage_main

    raise SystemExit(stage_main(run))
