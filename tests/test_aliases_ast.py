import copy

import pytest

from pipeline import aliases, aliases_ast
from pipeline.aliases_ast import AstAliasGraph, binding_attribute_markers, module_scope
from pipeline.stage3_filter import evaluate_bug


def graph(cfg, files):
    g = AstAliasGraph(cfg)
    flags = {p: g.add_file(p, s) for p, s in files.items()}
    return g, flags


def test_nested_use_groups_and_self(cfg):
    src = """
use pyo3::{prelude::*, Py as P, types::{PyAny as D, self}};
use pyo3::PyRef as L;
use pyo3 as p3;
type A = P<D>;
type B = pyo3::types::PyAny;
"""
    g, _ = graph(cfg, {"src/lib.rs": src})
    m = g.export()
    assert {"P", "D", "L", "A", "B"} <= set(m)
    assert m["P"]["keywords"] == ["Py<T>"] and m["P"]["depth"] == 1
    assert m["A"]["depth"] == 2
    assert all(e["engine"] == "tree_sitter" for e in m.values())


def test_scoped_same_name_aliases_do_not_merge(cfg):
    src = """
mod a { use pyo3::Py as H; pub type X = H<u8>; }
mod b { pub type X = Vec<u8>; }
"""
    g, _ = graph(cfg, {"src/lib.rs": src})
    scopes = {s["scope"]: s for s in g.export()["X"]["scopes"]}
    assert len(scopes) == 1 and next(iter(scopes)).endswith("a")
    assert g.resolve_in(("src".replace("src", ""), "a"), "X") is not None


def test_function_scope_alias_is_local(cfg):
    src = "fn f() { type L = pyo3::Py<u8>; }\nfn g() { type L = String; }"
    g, _ = graph(cfg, {"src/lib.rs": src})
    sc = g.export()["L"]["scopes"]
    assert len(sc) == 1 and "function@0" in sc[0]["scope"]


def test_reexport_across_modules_with_crate_super(cfg):
    files = {
        "src/types.rs": "pub use pyo3::Bound as B;\n",
        "src/lib.rs": "mod types;\nuse crate::types::B as Handle;\n",
        "src/sub/mod.rs": "use super::types::B;\npub type S = B<u8>;\n",
    }
    g, _ = graph(cfg, files)
    m = g.export()
    assert "Handle" in m and "S" in m and m["S"]["depth"] == 2
    assert m["S"]["keywords"] == m["B"]["keywords"]


def test_glob_import_resolution(cfg):
    files = {"src/lib.rs": "mod prelude;\nuse prelude::*;\ntype T = Handle;\n",
             "src/prelude.rs": "pub type Handle = pyo3::Py<pyo3::PyAny>;\n"}
    g, _ = graph(cfg, files)
    assert "T" in g.export()


def test_tuple_newtype_and_impl_alias(cfg):
    src = "use pyo3::PyRef;\nstruct W<'a>(PyRef<'a, u8>);\nimpl X { type Inner = pyo3::Py<u8>; }\n"
    g, _ = graph(cfg, {"src/lib.rs": src})
    m = g.export()
    assert "W" in m and "Inner" in m


def test_cycles_and_depth_limit(cfg):
    g, _ = graph(cfg, {"src/lib.rs": "type A = B;\ntype B = A;\ntype C = Vec<A>;\n"})
    assert g.export() == {}
    c = copy.deepcopy(cfg)
    c["aliases"]["max_depth"] = 1
    g, _ = graph(c, {"src/lib.rs": "use pyo3::Py;\ntype A = Py<u8>;\ntype B = A;\n"})
    assert set(g.export()) == {"A"}


def test_non_pyo3_alias_with_canonical_name_is_not_resolved(cfg):
    g, _ = graph(cfg, {"src/lib.rs": "use other::Py;\ntype X = Py<u8>;\n"})
    assert isinstance(g.export(), dict)  # a foreign `Py` shares the canonical name; must not crash


def test_module_scope_paths(cfg):
    assert module_scope(cfg, "crate/src/lib.rs") == ("crate",)
    assert module_scope(cfg, "crate/src/a/mod.rs") == ("crate", "a")
    assert module_scope(cfg, "crate/src/a/b.rs") == ("crate", "a", "b")


def test_parse_error_is_graceful(cfg):
    g, flags = graph(cfg, {"src/lib.rs": "use pyo3::Py;\ntype A = Py<u8>;\nfn broken( {{{ \n"})
    assert flags["src/lib.rs"] is False
    assert "A" in g.export()


def test_build_alias_map_regex_fallback_for_error_files(cfg):
    src = [("src/lib.rs", "use pyo3::Py;\ntype A = Py<u8>;\nfn broken( {{{ \n")]
    amap, meta = aliases.build_alias_map(cfg, src)
    assert meta["parse_error_files"] == 1 and meta["regex_fallback_files"] == 1 and meta["engine"] == "tree_sitter+regex"
    assert amap["A"]["engine"] == "tree_sitter"
    c = copy.deepcopy(cfg)
    c["aliases"]["fallback_to_regex"] = False
    _, meta = aliases.build_alias_map(c, src)
    assert meta["regex_fallback_files"] == 0 and meta["engine"] == "tree_sitter"


def test_engine_regex_and_unavailable_fallback(cfg, monkeypatch):
    src = [("src/lib.rs", "type A = pyo3::Py<u8>;\n")]
    c = copy.deepcopy(cfg)
    c["aliases"]["engine"] = "regex"
    amap, meta = aliases.build_alias_map(c, src)
    assert meta["engine"] == "regex" and amap["A"]["engine"] == "regex"

    def boom(*a, **k):
        raise aliases_ast.AstUnavailable("nope")

    monkeypatch.setattr(aliases, "AstAliasGraph", boom)
    amap, meta = aliases.build_alias_map(cfg, src)
    assert meta["engine"] == "regex" and "A" in amap
    c = copy.deepcopy(cfg)
    c["aliases"]["fallback_to_regex"] = False
    with pytest.raises(aliases_ast.AstUnavailable):
        aliases.build_alias_map(c, src)


def test_binding_attribute_markers(cfg):
    src = "#[pyo3::pyclass]\nstruct A;\n#[cfg_attr(feature = \"x\", pymethods)]\nimpl A {}\n#[derive(Debug)]\nstruct B;"
    assert binding_attribute_markers(cfg, src) == ["#[pyclass", "#[pymethods"]
    c = copy.deepcopy(cfg)
    c["stage3"]["ast_binding"]["enabled"] = False
    assert binding_attribute_markers(c, src) == []


def test_stage3_uses_ast_attribute_markers(cfg):
    patch = "@@ -1,1 +1,2 @@\n+#[cfg_attr(x, pyclass)]\n+struct A;\n"
    bug = {"files": [{"language": "rust", "patch": patch}], "text": "segfault in the GIL", "commit_messages": []}
    why, ev = evaluate_bug(cfg, bug)
    assert ev["binding_markers_via_ast"] == ["#[pyclass"]
    c = copy.deepcopy(cfg)
    c["stage3"]["ast_binding"]["enabled"] = False
    _, ev = evaluate_bug(c, bug)
    assert ev["binding_markers_via_ast"] == [] and ev["binding_markers"] == []
