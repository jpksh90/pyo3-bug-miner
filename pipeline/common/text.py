"""Shared text helpers: keyword matching and CSV writing."""
from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any, Iterable

from .config import rx


def keyword_regex(keyword: str, word_char_class: str, case_insensitive: bool) -> re.Pattern[str]:
    """Word boundaries are applied only where the keyword edge is a word char (class from config `matching`)."""
    esc = re.escape(keyword)
    pre = f"(?<![{word_char_class}])" if rx(f"[{word_char_class}]").match(keyword[:1]) else ""
    post = f"(?![{word_char_class}])" if rx(f"[{word_char_class}]").match(keyword[-1:]) else ""
    return re.compile(pre + esc + post, re.IGNORECASE if case_insensitive else 0)


class KeywordMatcher:
    def __init__(self, keywords: Iterable[str], word_char_class: str, case_insensitive: bool):
        self.keywords = list(keywords)
        self._pats = [(k, keyword_regex(k, word_char_class, case_insensitive)) for k in self.keywords]

    @classmethod
    def from_cfg(cls, cfg: dict[str, Any], keywords: Iterable[str]) -> "KeywordMatcher":
        m = cfg["matching"]
        return cls(keywords, m["word_char_class"], m["case_insensitive"])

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
