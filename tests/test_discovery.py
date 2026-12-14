from datetime import date

import pytest

from pipeline import discovery, doctor, stage1_repos
from pipeline.doctor import FAIL, PASS


class FakeGH:
    """Repository search over a fixed list of repos: (name, stars, created)."""
    per_page = 100

    def __init__(self, repos):
        self.repos, self.queries = repos, []

    def _match(self, q):
        import re

        lo, hi = map(int, re.search(r"stars:(\d+)\.\.(\d+)", q).groups())
        d1, d2 = re.search(r"created:(\S+)\.\.(\S+)", q).groups()
        return [r for r in self.repos if lo <= r[1] <= hi and d1 <= r[2] <= d2]

    def get(self, path, params=None, **kw):
        self.queries.append(params["q"])
        return {"status": 200, "data": {"total_count": len(self._match(params["q"]))}, "link": None}

    def paginate(self, path, params=None, max_pages=None, list_key=None):
        assert max_pages == 10
        return iter([{"full_name": r[0]} for r in self._match(params["q"])][: max_pages * 100])


def make_cfg(cfg, **disc):
    cfg["stage1"]["discovery"].update(disc)
    return cfg


def test_repo_search_shards_past_cap(cfg, monkeypatch):
    cfg["github"]["search_result_cap"] = 5
    repos = [(f"o/r{i}", 10 + i % 40, f"2020-01-{1 + i % 28:02d}") for i in range(60)]
    cfg["stage1"]["discovery"]["repo_search"]["queries"] = ["topic:pyo3"]
    cfg["stage1"]["discovery"]["repo_search"]["max_stars"] = 100
    gh = FakeGH(repos)
    monkeypatch.setattr(FakeGH, "paginate", lambda self, path, params=None, max_pages=None, list_key=None:
                        iter([{"full_name": r[0]} for r in self._match(params["q"])]))
    out = discovery.discover_repo_search(cfg, gh, today=date(2025, 1, 1))
    assert len(out) == 60  # nothing lost although a single query would be capped at 5
    assert len(gh.queries) > 5
    assert all("fork:false" in q and "archived:false" in q and "pushed:>2024-01-01" in q for q in gh.queries)
    assert out["o/r0"]["sources"] == [{"source": "repo_search", "query": "topic:pyo3"}]


def test_merge_dedupes_case_insensitively_and_keeps_all_sources():
    a = {"Alice/Lib": {"full_name": "Alice/Lib", "sources": [{"source": "crates.io", "crate": "lib", "pyo3_req": "1"}]}}
    b = {"alice/lib": {"full_name": "alice/lib", "sources": [{"source": "repo_search", "query": "q"}]},
         "bob/x": {"full_name": "bob/x", "sources": [{"source": "user_list"}]}}
    m = discovery.merge_candidates(a, b)
    assert [c["full_name"] for c in m] == ["Alice/Lib", "bob/x"]
    assert {s["source"] for s in m[0]["sources"]} == {"crates.io", "repo_search"}


def test_extra_repos_file(tmp_path, cfg):
    f = tmp_path / "extra.txt"
    f.write_text("# c\nalice/lib\nhttps://github.com/bob/x.git  # inline\n\nnot a repo\n")
    assert discovery.read_extra_repos(cfg, f) == ["alice/lib", "bob/x"]
    make_cfg(cfg, extra_repos={"enabled": True, "file": str(f)})
    assert set(discovery.discover_extra_repos(cfg)) == {"alice/lib", "bob/x"}


def test_discover_all_respects_toggles(cfg, tmp_path):
    f = tmp_path / "e.txt"
    f.write_text("a/b\n")
    d = cfg["stage1"]["discovery"]
    for k in ("crates_io", "code_search", "repo_search"):
        d[k]["enabled"] = False
    d["extra_repos"] = {"enabled": True, "file": str(f)}
    # a disabled source must make no calls: passing None clients would crash otherwise
    assert [c["full_name"] for c in discovery.discover_all(cfg, None, None)] == ["a/b"]


def test_code_search_covers_cargo_and_pyproject_with_size_shards(cfg):
    seen = []

    class GH:
        def paginate(self, path, params, max_pages, list_key):
            seen.append(params["q"])
            return iter([{"repository": {"full_name": "x/y"}}])

    out = discovery.discover_code_search(cfg, GH())
    d = cfg["stage1"]["discovery"]["code_search"]
    assert len(seen) == (len(d["cargo_queries"]) + len(d["pyproject_queries"])) * len(d["size_buckets"])
    assert any("maturin" in q for q in seen) and any("dependencies.pyo3" in q for q in seen)
    assert out["x/y"]["sources"][0]["source"] == "code_search"


class Crates:
    def __init__(self, table):
        self.table, self.calls = table, []

    def get(self, path):
        self.calls.append(path)
        name = path.split("/")[1]
        if name in self.table:
            return {"status": 200, "data": {"crate": {"repository": self.table[name]}}}
        return {"status": 404, "data": None}


def test_published_detection(cfg):
    crates = Crates({"pub": "https://github.com/a/r", "other": "https://github.com/z/q"})
    rec = {"full_name": "A/R", "crate_names": ["pub", "unpub", "other"]}
    stage1_repos.check_published(cfg, crates, rec, known=set())
    assert rec["published_on_crates_io"] is True and rec["crates_io_crates"] == ["pub"]
    rec = {"full_name": "a/r", "crate_names": ["unpub", "other"]}  # 'other' belongs to a different repo
    stage1_repos.check_published(cfg, crates, rec, known=set())
    assert rec["published_on_crates_io"] is False
    rec = {"full_name": "a/r", "crate_names": ["k"]}
    crates.calls.clear()
    stage1_repos.check_published(cfg, crates, rec, known={"k"})
    assert rec["published_on_crates_io"] is True and crates.calls == []


def test_manifest_forms_are_detected(cfg):
    t = '[dependencies.pyo3]\nversion = "0.22"\n[target.\'cfg(unix)\'.dependencies]\npyo3 = { git = "https://x/y" }\n'
    assert stage1_repos.parse_cargo_pyo3(cfg, t, "pyo3") == ["0.22", "https://x/y"]
    assert stage1_repos.parse_cargo_pyo3(cfg, '[workspace.dependencies]\npyo3 = { git = "g" }', "pyo3") == ["g"]
    assert stage1_repos.parse_cargo_package('[package]\nname = "n"') == "n"


def test_doctor_discovery_checks(cfg, tmp_path):
    assert doctor.check_discovery(cfg)[0][0] == PASS
    for k in ("crates_io", "code_search", "repo_search", "extra_repos"):
        cfg["stage1"]["discovery"][k]["enabled"] = False
    assert doctor.check_discovery(cfg)[0][0] == FAIL
    cfg["stage1"]["discovery"]["extra_repos"] = {"enabled": True, "file": str(tmp_path / "missing.txt")}
    assert FAIL in [r[0] for r in doctor.check_discovery(cfg)]
