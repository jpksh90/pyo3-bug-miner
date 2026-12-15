"""AST-based alias resolution (tree-sitter + tree-sitter-rust).

Every Rust file is parsed to a syntax tree; `type` aliases, `use` declarations (nested groups, renames, globs, `self`,
`pub use` re-exports) and tuple newtypes are recorded as symbols in a lexical scope tree (crate/module path, inline `mod`,
function and impl scopes), so same-named aliases in different scopes never merge. Type right-hand sides are walked
structurally (generic, scoped, reference, tuple types ...) and resolved to the canonical PyO3 names from `aliases.canonical`,
following `crate::`/`self::`/`super::` paths through the repository's module tree and falling back to name-based
resolution. Node kinds, field names and path conventions all come from `aliases.tree_sitter` in config.yaml.
"""
from __future__ import annotations

import importlib
import threading
from typing import Any, Iterable

from .common import get_logger

log = get_logger()


class AstUnavailable(RuntimeError):
    """tree-sitter or the configured grammar cannot be loaded."""


_local = threading.local()  # tree-sitter Parser objects are not thread-safe: one per thread


def _parser(module: str, function: str) -> Any:
    cache = _local.__dict__.setdefault("parsers", {})
    if (module, function) not in cache:
        cache[(module, function)] = _make_parser(module, function)
    return cache[(module, function)]


def _make_parser(module: str, function: str) -> Any:
    try:
        from tree_sitter import Language, Parser

        lang = Language(getattr(importlib.import_module(module), function)())
        return Parser(lang)
    except Exception as exc:  # ImportError, AttributeError, ABI mismatch ...
        raise AstUnavailable(f"tree-sitter grammar {module}.{function} unavailable: {exc}") from exc


def get_parser(cfg: dict[str, Any]) -> Any:
    t = cfg["aliases"]["tree_sitter"]
    return _parser(t["language_module"], t["language_function"])


def language(cfg: dict[str, Any]) -> Any:
    return get_parser(cfg).language


def module_scope(cfg: dict[str, Any], path: str) -> tuple[str, ...]:
    """Module path of a Rust file: (crate dir, *module names) derived from the file path and configured module roots."""
    t = cfg["aliases"]["tree_sitter"]
    parts = path.split("/")
    stem = parts[-1].rsplit(".", 1)[0]
    dirs = parts[:-1]
    root = next((i for i, d in enumerate(dirs) if d in t["module_roots"]), None)
    if root is None:
        crate, mods = "/".join(dirs), []
    else:
        crate, mods = "/".join(dirs[:root]), dirs[root + 1:]
    if root is not None and not mods and stem in t["crate_root_stems"]:
        return (crate,)
    if stem == t["mod_file_stem"]:
        return (crate, *mods)
    return (crate, *mods, stem)


class _Sym:
    __slots__ = ("kind", "refs", "path", "row")

    def __init__(self, kind: str, refs: list[list[str]], path: str, row: int):
        self.kind, self.refs, self.path, self.row = kind, refs, path, row


class AstAliasGraph:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        a = cfg["aliases"]
        self.t = a["tree_sitter"]
        self.k = self.t["kinds"]
        self.f = self.t["fields"]
        self.kw = self.t["path_keywords"]
        self.parser = get_parser(cfg)
        self.max_depth = a["max_depth"]
        self.ignore = set(a["ignore_names"])
        self.fallback = a["name_fallback"]
        self.canon: dict[str, dict[str, Any]] = {}
        for e in a["canonical"]:
            for n in e["names"]:
                self.canon[n] = {"keywords": set(e["keywords"]), "markers": set(e["markers"])}
        self.symbols: dict[tuple[tuple[str, ...], str], list[_Sym]] = {}
        self.globs: dict[tuple[str, ...], list[list[str]]] = {}
        self.parent: dict[tuple[str, ...], tuple[str, ...] | None] = {}
        self.scope_kind: dict[tuple[str, ...], str] = {}
        self.module_of: dict[tuple[str, ...], tuple[str, ...]] = {}
        self.by_name: dict[str, list[tuple[tuple[str, ...], str]]] = {}
        self._memo: dict[tuple[tuple[str, ...], str], dict[str, Any] | None] = {}

    # -- building -------------------------------------------------------------------------
    def add_file(self, path: str, source: str) -> bool:
        """Parse one file into the graph. Returns True when the tree is free of syntax errors."""
        tree = self.parser.parse(source.encode("utf-8", "replace"))
        mod = module_scope(self.cfg, path)
        if mod not in self.scope_kind:
            self.parent[mod], self.scope_kind[mod], self.module_of[mod] = None, "module", mod
        self._walk(tree.root_node, mod, path)
        return not tree.root_node.has_error

    def _text(self, node: Any) -> str:
        return node.text.decode("utf-8", "replace")

    def _new_scope(self, scope: tuple[str, ...], label: str, kind: str) -> tuple[str, ...]:
        child = scope + (label,)
        if child not in self.scope_kind:
            self.parent[child], self.scope_kind[child] = scope, kind
            self.module_of[child] = child if kind == "module" else self.module_of[scope]
        return child

    def _add(self, scope: tuple[str, ...], name: str, sym: _Sym) -> None:
        self.symbols.setdefault((scope, name), []).append(sym)
        self.by_name.setdefault(name, []).append((scope, name))

    def _walk(self, node: Any, scope: tuple[str, ...], path: str) -> None:
        k, f = self.k, self.f
        t = node.type
        if t in k["scope"]:
            kind = k["scope"][t]
            name_node = node.child_by_field_name(f["name"])
            label = self._text(name_node) if (kind == "module" and name_node is not None) else f"{kind}@{node.start_point[0]}"
            if kind == "module" and node.child_by_field_name(f["body"]) is None:
                return  # `mod foo;` lives in its own file, whose path gives the module
            scope = self._new_scope(scope, label, kind)
        elif t in k["type_alias"]:
            name, ty = node.child_by_field_name(f["name"]), node.child_by_field_name(f["type"])
            if name is not None and ty is not None:
                self._add(scope, self._text(name), _Sym("alias", self._type_refs(ty), path, node.start_point[0]))
        elif t in k["newtype"]:
            name, body = node.child_by_field_name(f["name"]), node.child_by_field_name(f["body"])
            if name is not None and body is not None and body.type in k["newtype_body"]:
                refs: list[list[str]] = []
                for c in body.named_children:
                    refs += self._type_refs(c)
                self._add(scope, self._text(name), _Sym("alias", refs, path, node.start_point[0]))
        elif t in k["use_declaration"]:
            arg = node.child_by_field_name(f["argument"])
            if arg is not None:
                self._use(arg, [], scope, path)
            return
        for c in node.named_children:
            self._walk(c, scope, path)

    def _segments(self, node: Any) -> list[str]:
        k, f = self.k, self.f
        if node.type in k["path"]:
            p, n = node.child_by_field_name(f["path"]), node.child_by_field_name(f["name"])
            return (self._segments(p) if p is not None else []) + ([self._text(n)] if n is not None else [])
        if node.type in k["name"]:
            return [self._text(node)]
        return []

    def _type_refs(self, node: Any) -> list[list[str]]:
        """Every named type mentioned in a type expression (generic args, references, tuples, slices ...)."""
        k = self.k
        if node.type in k["skip"]:
            return []
        if node.type in k["path"] or node.type in k["name"]:
            seg = self._segments(node)
            return [seg] if seg else []
        out: list[list[str]] = []
        for c in node.named_children:
            out += self._type_refs(c)
        return out

    def _use(self, node: Any, prefix: list[str], scope: tuple[str, ...], path: str) -> None:
        k, f = self.k, self.f
        t = node.type
        if t in k["use_as"]:
            p, al = node.child_by_field_name(f["path"]), node.child_by_field_name(f["alias"])
            if p is not None and al is not None and self._text(al) != "_":
                self._add(scope, self._text(al), _Sym("import", [prefix + self._segments(p)], path, node.start_point[0]))
        elif t in k["scoped_use_list"]:
            p, lst = node.child_by_field_name(f["path"]), node.child_by_field_name(f["list"])
            if lst is not None:
                self._use(lst, prefix + (self._segments(p) if p is not None else []), scope, path)
        elif t in k["use_list"]:
            for c in node.named_children:
                self._use(c, prefix, scope, path)
        elif t in k["use_wildcard"]:
            kids = node.named_children
            self.globs.setdefault(scope, []).append(prefix + (self._segments(kids[0]) if kids else []))
        else:
            seg = self._segments(node)
            if seg == [self.kw["self"]] and prefix:
                self._add(scope, prefix[-1], _Sym("import", [list(prefix)], path, node.start_point[0]))
            elif seg:
                self._add(scope, seg[-1], _Sym("import", [prefix + seg], path, node.start_point[0]))

    # -- resolution -----------------------------------------------------------------------
    def _chain(self, scope: tuple[str, ...]) -> Iterable[tuple[str, ...]]:
        cur: tuple[str, ...] | None = scope
        while cur is not None:
            yield cur
            cur = None if self.scope_kind[cur] == "module" else self.parent[cur]

    def _module(self, scope: tuple[str, ...], segs: list[str]) -> tuple[str, ...]:
        cur = self.module_of[scope]
        for s in segs:
            if s == self.kw["crate"]:
                cur = (cur[0],)
            elif s == self.kw["super"]:
                cur = cur[:-1] if len(cur) > 1 else cur
            elif s != self.kw["self"]:
                cur = cur + (s,)
        return cur

    def _leaf(self, name: str) -> dict[str, Any]:
        c = self.canon[name]
        return {"keywords": set(c["keywords"]), "markers": set(c["markers"]), "depth": 0, "via": {name}}

    def _sym(self, scope: tuple[str, ...], name: str, trail: frozenset) -> dict[str, Any] | None:
        key = (scope, name)
        if key in self._memo:
            return self._memo[key]
        if key in trail:
            return None  # cycle
        trail = trail | {key}
        results = []
        for s in self.symbols.get(key, []):
            for ref in s.refs:
                r = self._ref(scope, ref, trail)
                if r:
                    results.append((r, ref[-1], 0 if s.kind == "import" and ref[-1] == name else 1))
        if not results:
            return None
        depth = max(r["depth"] + step for r, _, step in results)
        if depth > self.max_depth:
            return None
        out = {"keywords": set().union(*(r["keywords"] for r, _, _ in results)), "markers": set().union(*(r["markers"] for r, _, _ in results)),
               "depth": depth, "via": {last for _, last, _ in results}}
        self._memo[key] = out
        return out

    def _lookup_name(self, scope: tuple[str, ...], name: str, trail: frozenset) -> dict[str, Any] | None:
        chain = list(self._chain(scope))
        for s in chain:
            if (s, name) in self.symbols:
                r = self._sym(s, name, trail)
                if r:
                    return r
        for s in chain:
            for g in self.globs.get(s, []):
                if g and g[0] in self.t["canonical_crates"]:
                    continue
                target = self._module(s, g) if g and g[0] in self.kw.values() else self._local_module(s, g)
                if target is not None and (target, name) in self.symbols:
                    r = self._sym(target, name, trail)
                    if r:
                        return r
        return None

    def _local_module(self, scope: tuple[str, ...], segs: list[str]) -> tuple[str, ...] | None:
        mod = self.module_of[scope]
        for base in (mod, (mod[0],)):
            cand = base + tuple(segs)
            if cand in self.scope_kind:
                return cand
        return None

    def _ref(self, scope: tuple[str, ...], segs: list[str], trail: frozenset) -> dict[str, Any] | None:
        if not segs:
            return None
        head, last = segs[0], segs[-1]
        if len(segs) == 1 and head not in self.kw.values():
            r = self._lookup_name(scope, head, trail)
            if r:
                return r
            if any((s, head) in self.symbols for s in self._chain(scope)):
                return None  # bound locally to something that is not a PyO3 type: no name-based fallback
            if head in self.canon:
                return self._leaf(head)
            return self._by_name(head, trail)
        if head == self.kw["self_type"]:
            for s in self._chain(scope):
                if self.scope_kind[s] == "impl" and (s, last) in self.symbols:
                    return self._sym(s, last, trail)
            return None
        if head not in self.kw.values():
            imp = next((self.symbols[(s, head)] for s in self._chain(scope) if (s, head) in self.symbols), None)
            if imp and imp[0].kind == "import" and imp[0].refs:
                segs = imp[0].refs[0] + segs[1:]  # `use pyo3::types; types::PyDict`
                head = segs[0]
        if head in self.t["canonical_crates"]:
            return self._leaf(last) if last in self.canon else None
        if head in self.kw.values():
            mod = self._module(scope, segs[:-1])
        else:
            mod = self._local_module(scope, segs[:-1])
        if mod is not None and (mod, last) in self.symbols:
            return self._sym(mod, last, trail)
        if mod is not None and last in self.canon and not self._is_repo_path(mod):
            return self._leaf(last)
        return self._by_name(last, trail)

    def _is_repo_path(self, mod: tuple[str, ...]) -> bool:
        return mod in self.scope_kind

    def _by_name(self, name: str, trail: frozenset) -> dict[str, Any] | None:
        if self.fallback != "unique":
            return None
        cands = self.by_name.get(name, [])
        if len(set(cands)) != 1:
            return None
        return self._sym(cands[0][0], name, trail)

    # -- export ---------------------------------------------------------------------------
    def resolve_in(self, scope: tuple[str, ...], name: str) -> dict[str, Any] | None:
        """Resolve a bare name as seen from a scope (used by tests and by the export)."""
        return self._lookup_name(scope, name, frozenset())

    def export(self) -> dict[str, dict[str, Any]]:
        """{alias name: entry}; entries keep per-scope resolutions so differently scoped aliases stay distinct."""
        out: dict[str, dict[str, Any]] = {}
        for (scope, name), syms in sorted(self.symbols.items()):
            if name in self.ignore or name in self.canon:
                continue
            r = self._sym(scope, name, frozenset())
            if not r:
                continue
            e = out.setdefault(name, {"keywords": set(), "markers": set(), "depth": r["depth"], "via": set(),
                                      "defined_in": syms[0].path, "scopes": []})
            e["keywords"] |= r["keywords"]
            e["markers"] |= r["markers"]
            e["via"] |= r["via"]
            e["depth"] = min(e["depth"], r["depth"])
            e["scopes"].append({"scope": "::".join(scope), "depth": r["depth"], "keywords": sorted(r["keywords"]),
                                "markers": sorted(r["markers"]), "defined_in": syms[0].path})
        return {n: {**e, "keywords": sorted(e["keywords"]), "markers": sorted(e["markers"]), "via": sorted(e["via"]), "engine": "tree_sitter"}
                for n, e in out.items()}


def binding_attribute_markers(cfg: dict[str, Any], source: str) -> list[str]:
    """Binding markers (config stage3.ast_binding.attribute_markers) for attributes found in a Rust fragment."""
    ab = cfg["stage3"]["ast_binding"]
    if not ab["enabled"] or not source:
        return []
    tree = get_parser(cfg).parse(source.encode("utf-8", "replace"))
    found: set[str] = set()
    stack = [tree.root_node]
    while stack:
        n = stack.pop()
        if n.type in ab["attribute_kinds"]:
            inner = [n]
            while inner:
                m = inner.pop()
                qualifier = m.next_sibling is not None and m.next_sibling.type == "::"  # `pyo3` in `pyo3::pyclass`
                if m.type in ab["identifier_kinds"] and not qualifier and m.text.decode("utf-8", "replace") in ab["attribute_markers"]:
                    found.add(ab["attribute_markers"][m.text.decode("utf-8", "replace")])
                inner.extend(m.children)
        else:
            stack.extend(n.children)
    return sorted(found)
