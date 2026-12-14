import subprocess
import sys
from pathlib import Path

import pytest

from pipeline import cli

ROOT = Path(__file__).resolve().parent.parent


def test_parse_stages():
    assert cli.parse_stages("all") == ["1", "2", "3", "4", "5"]
    assert cli.parse_stages("3-5,1") == ["1", "3", "4", "5"]
    with pytest.raises(SystemExit):
        cli.parse_stages("9")


@pytest.mark.parametrize("cmd", ["doctor", "repos", "mine", "filter", "classify", "validate", "provenance", "run"])
def test_subcommand_help(cmd):
    r = subprocess.run([sys.executable, "-m", "pipeline.cli", cmd, "--help"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0 and "--config" in r.stdout


def test_run_help_has_stages_and_resume():
    r = subprocess.run([sys.executable, "-m", "pipeline.cli", "run", "--help"], cwd=ROOT, capture_output=True, text=True)
    assert "--stages" in r.stdout and "--resume" in r.stdout


def test_agreement_passthrough():
    r = subprocess.run([sys.executable, "-m", "pipeline.cli", "agreement", "--help"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0 and "--sample" in r.stdout


def test_dispatch_calls_stage(monkeypatch, cfg, tmp_path):
    called = {}
    monkeypatch.setattr(cli, "_stage_fn", lambda sid: ("m", lambda c, resume, **kw: called.update(sid=sid, resume=resume, **kw)))
    monkeypatch.setattr("pipeline.common.load_config", lambda p: cfg)
    assert cli.main(["mine", "--resume"]) == 0
    assert called == {"sid": "2", "resume": True, "refresh": False, "refresh_repos": ()}
    called.clear()
    cli.main(["repos", "--refresh", "--refresh-repo", "a/b"])
    assert called["refresh"] is True and called["refresh_repos"] == ("a/b",)


def test_legacy_run_py_alias_and_installed_script():
    r = subprocess.run([sys.executable, "run.py", "--help"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0 and "--stages" in r.stdout
    r = subprocess.run([sys.executable, "run.py", "doctor", "--help"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0 and "--offline" in r.stdout
