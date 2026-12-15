"""Checkpointing: a small JSON state file written atomically after every unit of work."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any


class Checkpoint:
    def __init__(self, path: str | Path, resume: bool = True):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.state: dict[str, Any] = {"done": [], "meta": {}}
        if resume and self.path.exists():
            try:
                self.state = json.loads(self.path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        elif self.path.exists():
            self.path.unlink()
        self._done = set(self.state["done"])
        self._lock = threading.Lock()

    def is_done(self, key: str) -> bool:
        return key in self._done

    def mark_done(self, key: str) -> None:
        with self._lock:
            if key not in self._done:
                self._done.add(key)
                self.state["done"].append(key)
            self.save()

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock:
            self.state["meta"][key] = value
            self.save()

    def get_meta(self, key: str, default: Any = None) -> Any:
        return self.state["meta"].get(key, default)

    def save(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.state, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)
