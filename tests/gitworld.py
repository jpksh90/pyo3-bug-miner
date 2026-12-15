"""Build real git repositories on disk to act as the 'GitHub' side of offline tests (cloned over file://)."""
import os
import subprocess
from pathlib import Path

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


class Upstream:
    """root/<owner>/<name> are non-bare repositories; `url_template` is what cfg['git']['clone_url_template'] should be."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.url_template = f"file://{self.root}/{{repo}}"
        self._clock = 1_700_000_000

    def git(self, repo: str, *args: str, date: int | None = None) -> str:
        env = {**os.environ, **ENV}
        if date:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"{date} +0000"
        p = subprocess.run(["git", *args], cwd=self.root / repo, env=env, capture_output=True, text=True)
        assert p.returncode == 0, (args, p.stderr)
        return p.stdout.strip()

    def init(self, repo: str, branch: str = "main") -> None:
        (self.root / repo).mkdir(parents=True, exist_ok=True)
        self.git(repo, "init", "-q", "-b", branch)
        self.git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
        self.git(repo, "config", "uploadpack.allowReachableSHA1InWant", "true")

    def commit(self, repo: str, message: str, files: dict[str, str | None], date: int | None = None) -> str:
        """Write (or delete, with None) files and commit; returns the commit sha."""
        for name, text in files.items():
            path = self.root / repo / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        self.git(repo, "add", "-A")
        self._clock += 3600
        self.git(repo, "commit", "-q", "--allow-empty", "-m", message, date=date or self._clock)
        return self.git(repo, "rev-parse", "HEAD")

    def branch(self, repo: str, name: str, start: str | None = None) -> None:
        self.git(repo, "checkout", "-q", "-b", name, *([start] if start else []))

    def checkout(self, repo: str, name: str) -> None:
        self.git(repo, "checkout", "-q", name)

    def ref(self, repo: str, ref: str, sha: str) -> None:
        self.git(repo, "update-ref", ref, sha)

    def head(self, repo: str) -> str:
        return self.git(repo, "rev-parse", "HEAD")
