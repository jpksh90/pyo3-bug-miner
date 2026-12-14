#!/usr/bin/env python3
"""Inter-rater agreement for the validation sample.

Computes Cohen's kappa between the two human labellers and between each human and the agent (LLM),
plus a confusion matrix and per-category (one-vs-rest) confusion counts for every pair.

Usage:
  python agreement.py --sample data/final/validation_sample.csv --key data/interim/validation_key.csv \
      [--level category|sub_category] [--out data/final/agreement.json]
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

from pipeline.common.config import load_config


def cohen_kappa(a: list[str], b: list[str]) -> float | None:
    """Cohen's kappa. Returns None when undefined (no items)."""
    if len(a) != len(b):
        raise ValueError("label lists differ in length")
    n = len(a)
    if n == 0:
        return None
    po = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum(ca[k] * cb[k] for k in set(ca) | set(cb)) / (n * n)
    if pe == 1.0:
        return 1.0 if po == 1.0 else 0.0  # both raters constant: perfect if identical
    return (po - pe) / (1 - pe)


def confusion_matrix(a: list[str], b: list[str], labels: list[str] | None = None) -> dict:
    labels = labels or sorted(set(a) | set(b))
    counts = Counter(zip(a, b))
    return {"labels": labels, "rows": "first rater", "cols": "second rater",
            "matrix": [[counts.get((r, c), 0) for c in labels] for r in labels]}


def per_category_confusion(a: list[str], b: list[str]) -> dict[str, dict[str, int]]:
    """One-vs-rest counts for each category, treating `a` as reference and `b` as prediction."""
    out = {}
    for cat in sorted(set(a) | set(b)):
        tp = sum(x == cat and y == cat for x, y in zip(a, b))
        fp = sum(x != cat and y == cat for x, y in zip(a, b))
        fn = sum(x == cat and y != cat for x, y in zip(a, b))
        tn = len(a) - tp - fp - fn
        out[cat] = {"tp": tp, "fp": fp, "fn": fn, "tn": tn}
    return out


def _norm(v: str | None) -> str:
    return (v or "").strip()


def _label(row: dict[str, str], prefix: str, level: str) -> str:
    cat = _norm(row.get(f"{prefix}_category"))
    if level == "category" or not cat:
        return cat
    sub = _norm(row.get(f"{prefix}_sub_category"))
    return f"{cat}/{sub}" if sub else cat


def compare(rows: list[dict[str, str]], first: str, second: str, level: str) -> dict:
    pairs = [(_label(r, first, level), _label(r, second, level)) for r in rows]
    pairs = [(x, y) for x, y in pairs if x and y]
    a, b = [p[0] for p in pairs], [p[1] for p in pairs]
    k = cohen_kappa(a, b)
    return {
        "raters": [first, second], "n": len(pairs),
        "observed_agreement": (sum(x == y for x, y in pairs) / len(pairs)) if pairs else None,
        "cohens_kappa": k,
        "confusion_matrix": confusion_matrix(a, b) if pairs else None,
        "per_category_confusion": per_category_confusion(a, b) if pairs else {},
    }


def load_joined(sample_path: str | Path, key_path: str | Path, agent_prefix: str) -> list[dict[str, str]]:
    with open(key_path, encoding="utf-8", newline="") as fh:
        key = {r["bug_id"]: r for r in csv.DictReader(fh)}
    rows = []
    with open(sample_path, encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            k = key.get(r["bug_id"], {})
            r = dict(r)
            for col in ("category", "sub_category"):
                r[f"{agent_prefix}_{col}"] = k.get(f"{agent_prefix}_{col}", "")
            rows.append(r)
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config.yaml", help="supplies labeller/agent column prefixes and default paths")
    ap.add_argument("--sample", default=None, help="default: <final_dir>/validation_sample.csv")
    ap.add_argument("--key", default=None, help="default: <interim_dir>/validation_key.csv")
    ap.add_argument("--level", choices=["category", "sub_category"], default="category")
    ap.add_argument("--out", default=None, help="default: <final_dir>/agreement.json")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    final, interim = Path(cfg["paths"]["final_dir"]), Path(cfg["paths"]["interim_dir"])
    labellers, agent = cfg["stage5"]["labellers"], cfg["stage5"]["agent_prefix"]
    args.out = args.out or str(final / "agreement.json")
    rows = load_joined(args.sample or final / "validation_sample.csv", args.key or interim / "validation_key.csv", agent)
    pairs = [(a, b) for i, a in enumerate(labellers) for b in labellers[i + 1:]] + [(lab, agent) for lab in labellers]
    res = {"level": args.level, **{f"{a}_vs_{b}": compare(rows, a, b, args.level) for a, b in pairs}}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(res, indent=2), encoding="utf-8")
    for a, b in pairs:
        k = f"{a}_vs_{b}"
        r = res[k]
        kap = "n/a" if r["cohens_kappa"] is None else f"{r['cohens_kappa']:.3f}"
        print(f"{k}: n={r['n']} kappa={kap}")
    print(f"details written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
