"""Shared text helpers: keyword matching and CSV writing."""
from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any, Iterable


def keyword_regex(keyword: str) -> re.Pattern[str]:
    """Case-insensitive; word boundaries are applied only where the keyword edge is a word char."""
    esc = re.escape(keyword)
    pre = r"(?<![A-Za-z0-9_])" if re.match(r"\w", keyword) else ""
    post = r"(?![A-Za-z0-9_])" if re.search(r"\w$", keyword) else ""
    return re.compile(pre + esc + post, re.IGNORECASE)


class KeywordMatcher:
    def __init__(self, keywords: Iterable[str]):
        self.keywords = list(keywords)
        self._pats = [(k, keyword_regex(k)) for k in self.keywords]

    def matches(self, text: str | None) -> list[str]:
        if not text:
            return []
        return [k for k, p in self._pats if p.search(text)]


def write_csv(path: str | Path, rows: list[dict[str, Any]], fieldnames: list[str]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def read_csv(path: str | Path) -> list[dict[str, str]]:
    with Path(path).open("r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def utcnow_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
