import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipeline.common import load_config  # noqa: E402


@pytest.fixture
def cfg(tmp_path):
    c = load_config(ROOT / "config.yaml")
    c = copy.deepcopy(c)
    for k in ("raw", "interim", "final"):
        c["paths"][f"{k}_dir"] = str(tmp_path / "data" / k)
    c["cache"]["path"] = str(tmp_path / "data" / "interim" / "repo_cache.jsonl")
    c["git"]["clone_dir"] = str(tmp_path / "data" / "raw" / "clones")
    c["github"]["http_cache"]["path"] = str(tmp_path / "data" / "raw" / "github_http_cache.sqlite")
    c["paths"]["categories_file"] = str(ROOT / "categories.yaml")
    c["crates_io"]["min_interval_seconds"] = 0
    c["stage4"]["batch_size"] = 1
    c["github"]["rate_limit"]["mode"] = "off"  # tests must not sleep; the limiter has its own tests
    return c


@pytest.fixture(autouse=True)
def _github_token(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token_not_real")


@pytest.fixture
def no_token(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
