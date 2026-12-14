"""Logging with secret redaction."""
from __future__ import annotations

import logging
import os
import re
import sys

_SECRET_ENV_HINTS = ("TOKEN", "API_KEY", "SECRET")
_PATTERNS = [
    re.compile(r"(gh[pousr]_[A-Za-z0-9]{20,})"),
    re.compile(r"(github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"(sk-[A-Za-z0-9_\-]{16,})"),
    re.compile(r"(?i)(authorization['\"]?\s*[:=]\s*['\"]?(?:bearer|token)\s+)[^\s'\"]+"),
]


class RedactingFilter(logging.Filter):
    """Masks token-like strings and the values of secret-looking env vars."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for pat in _PATTERNS:
            msg = pat.sub(lambda m: (m.group(1) if m.lastindex and m.group(1).lower().startswith("authorization") else "") + "***", msg)
        for k, v in os.environ.items():
            if v and len(v) >= 8 and any(h in k.upper() for h in _SECRET_ENV_HINTS):
                msg = msg.replace(v, "***")
        record.msg, record.args = msg, ()
        return True


def get_logger(name: str = "pyo3miner") -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        h.addFilter(RedactingFilter())
        logger.addHandler(h)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger
