"""Local bare clones: commit history, diffs and file contents without spending GitHub API quota.

Everything here talks to `git` over a subprocess. Clones live under git.clone_dir, one bare repository per GitHub repo.
Diffs are returned in the same shape as the GitHub REST "files" objects (filename, status, additions, deletions, patch)
so the rest of stage 2 does not care where they came from.
"""
from __future__ import annotations

import shutil
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .log import get_logger

log = get_logger()

_RECORD, _FIELD = "\x1e", "\x1f"
_clone_locks: dict[str, threading.Lock] = {}
_clone_locks_guard = threading.Lock()


class GitError(RuntimeError):
    """A git command failed (clone, fetch, ...). Treated like a transient API failure: the repo is retried on resume."""


def _lock_for(path: Path) -> threading.Lock:
    with _clone_locks_guard:
        return _clone_locks.setdefault(str(path), threading.Lock())


def iso_utc(epoch: int | str) -> str:
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class LocalRepo:
    def __init__(self, cfg: dict[str, Any], full_name: str):
        self.g = cfg["git"]
        self.full_name = full_name
        self.url = self.g["clone_url_template"].format(repo=full_name)
        self.path = Path(self.g["clone_dir"]) / (full_name.replace("/", "__") + ".git")

    # ------------------------------------------------------------------ plumbing
    def _run(self, *args: str, input: bytes | None = None, ok_codes: tuple[int, ...] = (0,), cwd: Path | None = None) -> bytes:
        # --git-dir pins every command to this clone: a broken clone must never fall through to a parent repository
        cmd = [self.g["executable"], *(() if cwd else ("--git-dir", str(self.path))), *args]
        try:
            p = subprocess.run(cmd, cwd=cwd or self.path.parent, input=input, capture_output=True, timeout=self.g["timeout_seconds"])
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise GitError(f"{' '.join(cmd[:3])}: {type(exc).__name__}: {exc}") from exc
        if p.returncode not in ok_codes:
            raise GitError(f"git {' '.join(args[:3])} failed ({p.returncode}): {p.stderr.decode('utf-8', 'replace')[:300]}")
        return p.stdout

    def _text(self, *args: str, **kw: Any) -> str:
        return self._run(*args, **kw).decode("utf-8", "replace")

    # ------------------------------------------------------------------ clone management
    def ensure(self, sha: str | None = None) -> "LocalRepo":
        """Clone if needed (once, even with concurrent callers) and make sure `sha` is present."""
        with _lock_for(self.path):
            if self.path.exists() and not self._is_valid():
                shutil.rmtree(self.path, ignore_errors=True)  # interrupted clone
            if not self.path.exists():
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".part")
                shutil.rmtree(tmp, ignore_errors=True)
                self._run("clone", *self.g["clone_args"], self.url, str(tmp), cwd=self.path.parent)
                tmp.rename(self.path)
                log.info("cloned %s", self.full_name)
            if sha and not self.has(sha):
                self.fetch_commits([sha])
                if not self.has(sha):
                    raise GitError(f"{self.full_name}: commit {sha} is not available after fetching")
        return self

    def _is_valid(self) -> bool:
        try:
            self._run("rev-parse", "--git-dir")
            return True
        except GitError:
            return False

    def remove(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)

    def has(self, sha: str) -> bool:
        return self._quiet("cat-file", "-e", f"{sha}^{{commit}}")

    def fetch_commits(self, shas: list[str]) -> set[str]:
        """Fetch specific commits by id (git protocol, not the REST API). Returns the subset that is now present."""
        missing = [s for s in shas if not self.has(s)]
        for s in missing:
            try:
                self._run("fetch", "--no-tags", "--quiet", "origin", s)
            except GitError as exc:
                log.debug("%s: cannot fetch %s (%s)", self.full_name, s[:10], exc)
        return {s for s in shas if self.has(s)}

    def fetch_pr_heads(self, numbers: list[int]) -> set[int]:
        """Fetch refs/pull/N/head for the given pull requests. Returns the numbers whose head is now local."""
        tmpl = self.g["pr_ref_template"]
        todo = [n for n in sorted(set(numbers)) if not self._ref_exists(self._local_pr_ref(n))]
        for i in range(0, len(todo), self.g["fetch_batch_size"]):
            chunk = todo[i : i + self.g["fetch_batch_size"]]
            specs = [f"+{tmpl.format(number=n)}:{self._local_pr_ref(n)}" for n in chunk]
            try:
                self._run("fetch", "--no-tags", "--quiet", "origin", *specs)
            except GitError:  # one missing ref aborts a batched fetch; retry individually
                for n, spec in zip(chunk, specs):
                    try:
                        self._run("fetch", "--no-tags", "--quiet", "origin", spec)
                    except GitError as exc:
                        log.debug("%s: PR #%d head unavailable (%s)", self.full_name, n, exc)
        return {n for n in numbers if self._ref_exists(self._local_pr_ref(n))}

    @staticmethod
    def _local_pr_ref(n: int) -> str:
        return f"refs/pr/{n}"

    def _ref_exists(self, ref: str) -> bool:
        return self._quiet("show-ref", "--verify", "--quiet", ref)

    def _quiet(self, *args: str) -> bool:
        if not self.path.exists():
            return False
        return subprocess.run([self.g["executable"], "--git-dir", str(self.path), *args],
                              capture_output=True).returncode == 0

    def pr_head(self, n: int) -> str | None:
        ref = self._local_pr_ref(n)
        return self._text("rev-parse", ref).strip() if self._ref_exists(ref) else None

    # ------------------------------------------------------------------ history
    def _parse_commits(self, raw: str) -> list[dict[str, Any]]:
        out = []
        for rec in raw.split(_RECORD):
            rec = rec.strip("\n")
            if not rec:
                continue
            sha, parents, epoch, msg = rec.split(_FIELD, 3)
            out.append({"sha": sha, "parents": parents.split(), "date": iso_utc(epoch), "message": msg.rstrip("\n")})
        return out

    _FMT = f"%H{_FIELD}%P{_FIELD}%at{_FIELD}%B{_RECORD}"

    def log(self, rev: str, limit: int | None = None) -> list[dict[str, Any]]:
        """Commits reachable from `rev`, newest first, like the REST commits listing."""
        args = ["log", f"--format={self._FMT}", "--no-color"]
        if limit:
            args.append(f"-n{limit}")
        return self._parse_commits(self._text(*args, rev, "--"))

    def commit(self, sha: str) -> dict[str, Any] | None:
        if not self.has(sha):
            return None
        got = self._parse_commits(self._text("log", "-1", f"--format={self._FMT}", "--no-color", sha, "--"))
        return got[0] if got else None

    def rev_list(self, head: str, base: str) -> list[str]:
        """Commits in `head` that are not in `base`, oldest first (the commits of a pull request)."""
        return self._text("rev-list", "--reverse", head, f"^{base}", "--").split()

    def merge_base(self, a: str, b: str) -> str | None:
        out = self._run("merge-base", a, b, ok_codes=(0, 1)).decode().strip()
        return out or None

    # ------------------------------------------------------------------ diffs
    def diff_files(self, old: str, new: str) -> list[dict[str, Any]]:
        """Changed files between two trees, in GitHub's REST "files" shape."""
        d = self.g["diff"]
        base = ["diff", "--no-color", "--no-ext-diff", f"-U{d['context_lines']}", f"--inter-hunk-context={d['inter_hunk_context']}"]
        if d["find_renames"]:
            base.append("-M")
        status = self._run(*base, "--name-status", "-z", old, new).split(b"\0")
        numstat = self._run(*base, "--numstat", "-z", old, new).split(b"\0")
        patch = self._text(*base, old, new)
        entries = self._parse_name_status(status)
        stats = self._parse_numstat(numstat)
        blocks = self._split_patch(patch)
        files = []
        for i, (code, name) in enumerate(entries):
            adds, dels = stats[i] if i < len(stats) else (0, 0)
            files.append({"filename": name, "status": self.g["status_names"].get(code, code), "additions": adds,
                          "deletions": dels, "patch": blocks[i] if i < len(blocks) else ""})
        return files

    @staticmethod
    def _parse_name_status(tokens: list[bytes]) -> list[tuple[str, str]]:
        out, i = [], 0
        while i < len(tokens) and tokens[i]:
            code = tokens[i].decode()
            if code[0] in "RC":  # status, old path, new path
                out.append((code[0], tokens[i + 2].decode("utf-8", "replace")))
                i += 3
            else:
                out.append((code[0], tokens[i + 1].decode("utf-8", "replace")))
                i += 2
        return out

    @staticmethod
    def _parse_numstat(tokens: list[bytes]) -> list[tuple[int, int]]:
        out, i = [], 0
        while i < len(tokens) and tokens[i]:
            adds, dels, path = tokens[i].decode("utf-8", "replace").split("\t", 2)
            i += 3 if path == "" else 1  # renames: "a\td\t" then old path, new path
            out.append((int(adds) if adds.isdigit() else 0, int(dels) if dels.isdigit() else 0))
        return out

    @staticmethod
    def _split_patch(patch: str) -> list[str]:
        """One entry per file in `git diff` order: the hunks only (from the first '@@'), '' for binary / mode-only changes."""
        blocks: list[list[str]] = []
        for line in patch.split("\n"):
            if line.startswith("diff --git "):
                blocks.append([])
            elif blocks:
                blocks[-1].append(line)
        out = []
        for b in blocks:
            start = next((i for i, l in enumerate(b) if l.startswith("@@")), None)
            out.append("\n".join(b[start:]).rstrip("\n") if start is not None else "")
        return out

    def commit_files(self, sha: str) -> list[dict[str, Any]]:
        """Files changed by a commit relative to its first parent (the empty tree for a root commit)."""
        c = self.commit(sha)
        parent = c["parents"][0] if c and c["parents"] else self.g["empty_tree"]
        return self.diff_files(parent, sha)

    def pr_files(self, base: str, head: str) -> list[dict[str, Any]] | None:
        """Files of a pull request: the diff from merge-base(base, head) to head. None if either side is not local."""
        if not (self.has(base) and self.has(head)):
            return None
        mb = self.merge_base(base, head) or base
        return self.diff_files(mb, head)

    # ------------------------------------------------------------------ tree and contents
    def tree(self, ref: str) -> list[dict[str, Any]]:
        """Blobs at `ref` as {"path", "type", "size"} (same shape as the REST git-tree entries)."""
        raw = self._run("ls-tree", "-r", "-l", "-z", ref)
        out = []
        for ent in raw.split(b"\0"):
            if not ent:
                continue
            meta, path = ent.split(b"\t", 1)
            _mode, typ, _sha, size = meta.split()
            if typ == b"blob":
                out.append({"path": path.decode("utf-8", "replace"), "type": "blob", "size": int(size)})
        return out

    def read_files(self, ref: str, paths: list[str]) -> dict[str, str]:
        """Contents of several files at `ref` with one `git cat-file --batch` call; missing paths are omitted."""
        if not paths:
            return {}
        req = "".join(f"{ref}:{p}\n" for p in paths).encode()
        raw = self._run("cat-file", "--batch", input=req)
        out: dict[str, str] = {}
        pos = 0
        for p in paths:
            nl = raw.index(b"\n", pos)
            header = raw[pos:nl].decode("utf-8", "replace")
            pos = nl + 1
            if header.endswith(" missing"):
                continue
            size = int(header.split()[2])
            out[p] = raw[pos : pos + size].decode("utf-8", "replace")
            pos += size + 1
        return out


class LazyLocal:
    """A LocalRepo that is cloned (and the pinned commit fetched) on first use, so repos fully served by the
    repository cache never touch the network. Delegates every attribute to the underlying LocalRepo."""

    def __init__(self, cfg: dict[str, Any], full_name: str, sha: str | None = None):
        self._repo = LocalRepo(cfg, full_name)
        self._sha = sha
        self._ready = False
        self._lock = threading.Lock()

    @property
    def touched(self) -> bool:
        return self._ready

    def local(self) -> LocalRepo:
        with self._lock:
            if not self._ready:
                self._repo.ensure(self._sha)
                self._ready = True
        return self._repo

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self.local(), name)
