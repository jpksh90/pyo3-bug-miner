"""Config loading. All study parameters live in config.yaml; nothing is hard-coded in the stages."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

REQUIRED_SECTIONS = ["researcher", "paths", "github", "crates_io", "stage1", "stage2", "stage3", "stage4", "stage5"]


class ConfigError(ValueError):
    pass


def load_config(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    with path.open("r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    if not isinstance(cfg, dict):
        raise ConfigError(f"{path} is not a YAML mapping")
    missing = [s for s in REQUIRED_SECTIONS if s not in cfg]
    if missing:
        raise ConfigError(f"config missing sections: {missing}")
    cfg = copy.deepcopy(cfg)
    cfg["_config_path"] = str(path)
    return cfg


def load_categories(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Load and validate the category scheme referenced by the config."""
    path = Path(cfg["paths"]["categories_file"])
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    cats = (data or {}).get("categories")
    if not cats:
        raise ConfigError(f"{path}: no categories defined")
    seen = set()
    for c in cats:
        if "name" not in c:
            raise ConfigError(f"{path}: category without a name: {c}")
        if c["name"] in seen:
            raise ConfigError(f"{path}: duplicate category {c['name']}")
        seen.add(c["name"])
        c.setdefault("sub_categories", [])
        c["sub_categories"] = c["sub_categories"] or []
    return cats


def dir_for(cfg: dict[str, Any], kind: str) -> Path:
    p = Path(cfg["paths"][f"{kind}_dir"])
    p.mkdir(parents=True, exist_ok=True)
    return p
