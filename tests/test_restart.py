import argparse
from datetime import datetime, timezone
from pathlib import Path

import pytest

from pipeline import cli, restart
from pipeline.common import ConfigError
from pipeline.common.config import validate_config


def populate(cfg):
    """Create one file per configured output so we can see exactly what a restart removes."""
    made = {}
    for kind, d in (("interim", "interim_dir"), ("final", "final_dir")):
        Path(cfg["paths"][d]).mkdir(parents=True, exist_ok=True)
    groups = {"always": cfg["restart"]["always_files"], **{f"stage{i}": cfg["restart"]["stage_files"][f"stage{i}"] for i in range(1, 6)}}
    for name, g in groups.items():
        for kind in ("interim", "final"):
            for f in g.get(kind, []):
                p = Path(cfg["paths"][f"{kind}_dir"]) / f
                p.write_text(name)
                made[p] = name
    raw = Path(cfg["paths"]["raw_dir"]) / "github"
    raw.mkdir(parents=True, exist_ok=True)
    (raw / "x.json").write_text("{}")
    Path(cfg["cache"]["path"]).write_text("{}\n")
    return made


def ns(**kw):
    base = dict(from_stage=1, yes=True, dry_run=False, archive=False, purge_cache=False, purge_repo_cache=False,
                refresh=False, refresh_repos=(), refresh_repo=[])
    base.update(kw)
    return argparse.Namespace(**base)


def test_plan_clears_stage_and_downstream_only(cfg):
    made = populate(cfg)
    gone = set(restart.plan(cfg, 3))
    assert {made[p] for p in gone} == {"always", "stage3", "stage4", "stage5"}
    assert {made[p] for p in restart.plan(cfg, 5)} == {"always", "stage5"}
    assert {made[p] for p in restart.plan(cfg, 1)} == {"always", *(f"stage{i}" for i in range(1, 6))}
    with pytest.raises(ConfigError):
        restart.plan(cfg, 6)


def test_caches_kept_unless_purged(cfg):
    populate(cfg)
    names = {p.name for p in restart.plan(cfg, 1)}
    assert "github" not in names and Path(cfg["cache"]["path"]).name not in names
    names = {p.name for p in restart.plan(cfg, 1, purge_cache=True)}
    assert "github" in names and Path(cfg["cache"]["path"]).name not in names
    names = {p.name for p in restart.plan(cfg, 1, purge_repo_cache=True)}
    assert Path(cfg["cache"]["path"]).name in names and "github" not in names


def test_dry_run_changes_nothing(cfg, capsys, monkeypatch):
    made = populate(cfg)
    monkeypatch.setattr(cli, "run_all", lambda *a, **k: pytest.fail("must not run"))
    assert cli.restart_cmd(cfg, ns(dry_run=True)) == 0
    assert all(p.exists() for p in made) and "Dry run" in capsys.readouterr().out


def test_confirmation_required_and_declined(cfg, monkeypatch):
    made = populate(cfg)
    monkeypatch.setattr(cli, "run_all", lambda *a, **k: pytest.fail("must not run"))
    assert cli.restart_cmd(cfg, ns(yes=False), ask=lambda _: "n", interactive=True) == 1
    assert cli.restart_cmd(cfg, ns(yes=False), interactive=False) == 1  # no TTY and no --yes
    assert all(p.exists() for p in made)


def test_confirmed_restart_clears_then_runs_from_stage(cfg, monkeypatch):
    made = populate(cfg)
    calls = {}
    monkeypatch.setattr(cli, "run_all", lambda cfg, stages, resume, refresh=False, refresh_repos=(): calls.update(stages=stages, resume=resume) or 0)
    assert cli.restart_cmd(cfg, ns(yes=False, from_stage=4), ask=lambda _: "y", interactive=True) == 0
    assert calls == {"stages": ["4", "5"], "resume": False}
    assert {made[p] for p in made if p.exists()} == {"stage1", "stage2", "stage3"}
    assert Path(cfg["cache"]["path"]).exists() and (Path(cfg["paths"]["raw_dir"]) / "github" / "x.json").exists()


def test_archive_moves_outputs_to_configured_dir(cfg, tmp_path, monkeypatch):
    made = populate(cfg)
    cfg["restart"]["archive_dir"] = str(tmp_path / "arch" / "{timestamp}")
    cfg["restart"]["timestamp_format"] = "T%Y"
    monkeypatch.setattr(cli, "run_all", lambda *a, **k: 0)
    cli.restart_cmd(cfg, ns(archive=True, purge_cache=True, purge_repo_cache=True))
    arch = tmp_path / "arch" / f"T{datetime.now(timezone.utc).year}"
    assert (arch / "interim" / "repos.jsonl").read_text() == "stage1"
    assert (arch / "final" / "bugs.csv").exists() and (arch / "interim" / Path(cfg["cache"]["path"]).name).exists()
    assert not any(p.exists() for p in made) and not (arch / "raw").exists()  # raw cache is deleted, not archived


def test_config_controls_what_is_cleared_and_unsafe_names_rejected(cfg):
    populate(cfg)
    cfg["restart"]["stage_files"]["stage5"]["final"] = []
    assert not any(p.name == "validation_sample.csv" for p in restart.plan(cfg, 1))
    cfg["restart"]["stage_files"]["stage5"]["final"] = ["../categories.yaml"]
    assert any("plain file names" in e for e in validate_config(cfg))
    del cfg["restart"]["stage_files"]["stage2"]
    assert "missing required key restart.stage_files.stage2" in validate_config(cfg)


def test_cli_parser_exposes_restart_flags():
    a = cli.build_parser().parse_args(["restart", "--from-stage", "3", "--dry-run", "--yes", "--archive",
                                       "--purge-cache", "--purge-repo-cache", "--refresh-repo", "a/b"])
    assert (a.from_stage, a.dry_run, a.yes, a.archive, a.purge_cache, a.purge_repo_cache, a.refresh_repo) == (3, True, True, True, True, True, ["a/b"])
