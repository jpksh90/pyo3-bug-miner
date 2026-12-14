import copy
import subprocess
import sys

from pipeline import doctor
from pipeline.doctor import FAIL, PASS, WARN


def status(results, name):
    return [r[0] for r in results if r[1].startswith(name)]


class FakeResp:
    def __init__(self, code, body=None):
        self.status_code, self._b = code, body or {}

    def json(self):
        return self._b


class FakeSession:
    def __init__(self, code=200):
        self.code, self.calls = code, []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        return FakeResp(self.code, {"resources": {"core": {"remaining": 4999, "limit": 5000}}})


def test_missing_env_fails_and_offline_makes_no_requests(cfg):
    s = FakeSession()
    res = doctor.run_checks(cfg, offline=True, env={}, session=s)
    assert status(res, "github token") == [FAIL]
    assert status(res, "llm api key") == [FAIL]
    assert s.calls == []
    assert doctor.report(res, out=lambda _: None) == 1


def test_online_checks_and_no_secret_leak(cfg):
    env = {"GITHUB_TOKEN": "ghp_SECRET123", "OPENAI_API_KEY": "sk-SECRET456"}
    s = FakeSession(200)
    res = doctor.run_checks(cfg, env=env, session=s)
    assert status(res, "github /rate_limit") == [PASS]
    assert status(res, "llm ping") == [PASS]
    assert len(s.calls) == 2
    text = "\n".join(f"{a}{b}{c}" for a, b, c in res)
    assert "SECRET" not in text


def test_rejected_token_fails(cfg):
    res = doctor.check_github(cfg, False, {"GITHUB_TOKEN": "x"}, FakeSession(401))
    assert status(res, "github /rate_limit") == [FAIL]


def test_config_value_validation(cfg):
    bad = copy.deepcopy(cfg)
    bad["stage1"]["last_commit_after"] = "01/01/2024"
    bad["stage5"]["sample_fraction"] = 1.5
    bad["stage5"]["seed"] = "x"
    bad["stage4"]["base_url"] = "not a url"
    res = doctor.check_config(bad) + doctor.check_llm(bad, True, {}, None)
    assert status(res, "stage1.last_commit_after") == [FAIL]
    assert status(res, "stage5.sample_fraction") == [FAIL]
    assert status(res, "stage5.seed") == [FAIL]
    assert status(res, "llm base_url") == [FAIL]
    assert all(s == PASS for s in status(doctor.check_config(cfg), "stage"))


def test_categories_placeholder_warns_and_missing_fails(cfg, tmp_path):
    assert status(doctor.check_categories(cfg), "categories") == [WARN]
    real = tmp_path / "real.yaml"
    real.write_text("categories:\n  - name: lifetimes\n")
    cfg["paths"]["categories_file"] = str(real)
    assert status(doctor.check_categories(cfg), "categories") == [PASS]
    cfg["paths"]["categories_file"] = str(tmp_path / "nope.yaml")
    assert status(doctor.check_categories(cfg), "categories") == [FAIL]


def test_checkpoint_summary(cfg, tmp_path):
    from pathlib import Path

    from pipeline.common import Checkpoint

    ck = Checkpoint(Path(cfg["paths"]["interim_dir"]) / "stage2.checkpoint.json", resume=False)
    ck.mark_done("a/b")
    res = doctor.check_state(cfg)
    assert status(res, "checkpoint stage2") == [WARN]
    assert status(res, "checkpoint stage1") == [PASS]
    assert status(doctor.check_dirs(cfg), "data dir") == [PASS] * 3


def test_cli_exit_code_and_run_py_alias(tmp_path):
    cmd = [sys.executable, "run.py", "doctor", "--offline"]
    env = {"PATH": "/usr/bin:/bin"}
    r = subprocess.run(cmd, capture_output=True, text=True, env=env)
    assert r.returncode == 1 and "[FAIL] github token" in r.stdout
    r2 = subprocess.run([sys.executable, "-m", "pipeline.cli", "doctor", "--offline"], capture_output=True, text=True, env=env)
    assert r2.returncode == 1 and "[FAIL] github token" in r2.stdout
