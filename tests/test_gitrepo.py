import pytest

from pipeline.common.gitrepo import GitError, LocalRepo
from tests.gitworld import Upstream

LIB1 = "use pyo3::prelude::*;\n#[pymethods]\nimpl X {\n    fn get(&self) -> u32 { 1 }\n}\n"
LIB2 = "use pyo3::prelude::*;\n#[pymethods]\nimpl X {\n    fn get(slf: PyRef<'_, Self>) -> u32 { 1 }\n}\n"


@pytest.fixture
def world(cfg, tmp_path):
    up = Upstream(tmp_path / "upstream")
    cfg["git"]["clone_url_template"] = up.url_template
    up.init("o/r")
    shas = {}
    shas["c1"] = up.commit("o/r", "initial", {"src/lib.rs": LIB1, "README.md": "hi\n", "old.py": "a = 1\n"})
    shas["c2"] = up.commit("o/r", "Use PyRef in get", {"src/lib.rs": LIB2, "old.py": None, "new/mod.py": "b = 2\n"})
    shas["c3"] = up.commit("o/r", "docs only\n\nbody line", {"README.md": "hi there\n"})
    return up, shas


def local(cfg, name="o/r"):
    return LocalRepo(cfg, name)


def test_clone_log_and_commit_metadata(cfg, world):
    up, s = world
    lr = local(cfg).ensure(s["c3"])
    log = lr.log(s["c3"])
    assert [c["sha"] for c in log] == [s["c3"], s["c2"], s["c1"]]  # newest first, like the REST listing
    assert log[0]["message"] == "docs only\n\nbody line" and log[0]["parents"] == [s["c2"]] and log[2]["parents"] == []
    assert log[0]["date"].endswith("Z") and len(log[0]["date"]) == 20
    assert [c["sha"] for c in lr.log(s["c3"], limit=2)] == [s["c3"], s["c2"]]
    assert lr.commit("0" * 40) is None and lr.commit(s["c2"])["message"] == "Use PyRef in get"


def test_commit_files_match_github_shape(cfg, world):
    up, s = world
    lr = local(cfg).ensure(s["c3"])
    files = {f["filename"]: f for f in lr.commit_files(s["c2"])}
    assert set(files) == {"src/lib.rs", "old.py", "new/mod.py"}
    lib = files["src/lib.rs"]
    assert lib["status"] == "modified" and (lib["additions"], lib["deletions"]) == (1, 1)
    assert lib["patch"].startswith("@@") and "+    fn get(slf: PyRef<'_, Self>)" in lib["patch"] and "diff --git" not in lib["patch"]
    assert files["old.py"]["status"] == "removed" and files["new/mod.py"]["status"] == "added"
    root = {f["filename"]: f["status"] for f in lr.commit_files(s["c1"])}  # root commit diffs against the empty tree
    assert root == {"src/lib.rs": "added", "README.md": "added", "old.py": "added"}


def test_rename_and_binary_files(cfg, tmp_path):
    up = Upstream(tmp_path / "u2")
    cfg["git"]["clone_url_template"] = up.url_template
    up.init("o/b")
    base = up.commit("o/b", "base", {"a.rs": "fn main() {}\n" * 30})
    (up.root / "o/b" / "blob.bin").write_bytes(b"\x00\x01\x02\xff")
    head = up.commit("o/b", "rename + binary", {"b.rs": "fn main() {}\n" * 30, "a.rs": None})
    lr = local(cfg, "o/b").ensure(head)
    files = {f["filename"]: f for f in lr.diff_files(base, head)}
    assert files["b.rs"]["status"] == "renamed" and files["b.rs"]["patch"] == ""  # pure rename: no hunks
    assert "blob.bin" in files and files["blob.bin"]["patch"] == ""  # binary: no patch


def test_tree_and_batched_file_reads(cfg, world):
    up, s = world
    lr = local(cfg).ensure(s["c3"])
    tree = {e["path"]: e for e in lr.tree(s["c3"])}
    assert set(tree) == {"src/lib.rs", "README.md", "new/mod.py"} and tree["src/lib.rs"]["size"] == len(LIB2)
    got = lr.read_files(s["c3"], ["src/lib.rs", "missing.rs", "README.md"])
    assert got == {"src/lib.rs": LIB2, "README.md": "hi there\n"}
    assert lr.read_files(s["c3"], []) == {}


def test_fetch_pr_heads_and_pr_files(cfg, world):
    up, s = world
    up.branch("o/r", "feature", s["c1"])
    pr_commit = up.commit("o/r", "pr work", {"src/lib.rs": LIB2})
    up.ref("o/r", "refs/pull/7/head", pr_commit)
    up.checkout("o/r", "main")
    lr = local(cfg).ensure(s["c3"])
    assert not lr.has(pr_commit)
    assert lr.fetch_pr_heads([7, 99]) == {7}  # 99 does not exist; one missing ref must not sink the batch
    assert lr.pr_head(7) == pr_commit and lr.pr_head(99) is None
    files = lr.pr_files(s["c1"], pr_commit)
    assert [f["filename"] for f in files] == ["src/lib.rs"] and "PyRef" in files[0]["patch"]
    assert lr.rev_list(pr_commit, s["c1"]) == [pr_commit]
    assert lr.pr_files(s["c1"], "f" * 40) is None


def test_ensure_fetches_a_commit_missing_from_the_clone(cfg, world):
    up, s = world
    lr = local(cfg).ensure(s["c3"])
    up.branch("o/r", "side", s["c1"])
    side = up.commit("o/r", "only on a side branch", {"x.rs": "fn x() {}\n"})
    assert not lr.has(side)
    lr.ensure(side)  # git fetch <sha>, no REST call
    assert lr.has(side)


def test_clone_failure_raises_giterror_and_leaves_no_partial_clone(cfg, tmp_path):
    cfg["git"]["clone_url_template"] = f"file://{tmp_path}/nope/{{repo}}"
    lr = local(cfg, "x/y")
    with pytest.raises(GitError):
        lr.ensure()
    assert not lr.path.exists()


def test_ensure_recovers_from_a_corrupt_clone(cfg, world):
    up, s = world
    lr = local(cfg).ensure(s["c3"])
    (lr.path / "HEAD").write_text("garbage")
    assert local(cfg).ensure(s["c3"]).has(s["c3"])


def test_inter_hunk_context_merges_hunks_one_line_apart(cfg, tmp_path):
    up = Upstream(tmp_path / "u3")
    cfg["git"]["clone_url_template"] = up.url_template
    up.init("o/h")
    body = [f"line{i}\n" for i in range(30)]
    base = up.commit("o/h", "base", {"a.rs": "".join(body)})
    changed = list(body)
    changed[5], changed[13] = "CHANGED5\n", "CHANGED13\n"  # with 3 lines of context the hunks end 1 line short of touching
    head = up.commit("o/h", "two edits", {"a.rs": "".join(changed)})
    hunks = lambda: local(cfg, "o/h").ensure(head).diff_files(base, head)[0]["patch"].count("\n@@ -") + 1
    assert hunks() == 1  # configured inter_hunk_context=1: one hunk, as GitHub renders it
    cfg["git"]["diff"]["inter_hunk_context"] = 0
    assert hunks() == 2  # plain git default
