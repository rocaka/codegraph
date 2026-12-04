"""Build a call graph for a project: Python with the standard-library ast module,
JavaScript / TypeScript / Vue through jsindex.py (needs Node.js).

Python resolution:

Resolution goes beyond plain name matching:
- nested functions are their own nodes, so an outer function is never reported
  as the caller of something its inner function calls;
- `self.x.method()` and `param.method()` are resolved through type annotations
  on parameters, attributes and constructor assignments;
- calls on a `typing.Protocol` dispatch to every class that structurally
  implements it (has all of the protocol's methods), so impact walks cross
  dependency-injection boundaries;
- functions passed as values (callbacks, graph nodes) become `references` edges.

Each edge records how it was resolved, so callers can tell exact edges from
guesses.
"""
from __future__ import annotations

import ast
import hashlib
import re
import json
from dataclasses import dataclass, field, asdict
from pathlib import Path

INDEX_VERSION = 3
SKIP_PARTS = {"venv", "env", "node_modules", "__pycache__", "site-packages", "build", "dist",
              "graphify-out", "migrations", "coverage", "bower_components", "jspm_packages"}


def is_test_file(rel: str) -> bool:
    """Test code: files under tests/, test/ or __tests__/, test_x.py, x_test.py,
    conftest.py, x.test.js and x.spec.ts (any JS/TS extension)."""
    parts = rel.split("/")
    name = parts[-1]
    return (any(p in ("tests", "test", "__tests__") for p in parts[:-1]) or
            (name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"))
            or bool(re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", name)))


def configured_paths(root: Path) -> list[str] | None:
    """[tool.codegraph] paths = [...] in pyproject.toml, if set."""
    py = root / "pyproject.toml"
    if not py.is_file():
        return None
    import tomllib
    try:
        cfg = tomllib.loads(py.read_text()).get("tool", {}).get("codegraph", {})
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None
    paths = cfg.get("paths")
    return [str(x) for x in paths] if isinstance(paths, list) and paths else None


@dataclass
class Def:
    id: str            # module.Qual.name, unique
    name: str
    kind: str          # function | method | class
    file: str
    line: int
    end: int
    parent: str | None  # enclosing def id (class or function)
    module: str
    is_test: bool = False
    is_protocol: bool = False
    bases: list[str] = field(default_factory=list)     # resolved base ids or raw names
    methods: list[str] = field(default_factory=list)   # method names (classes only)
    route: str | None = None                          # "POST /turn" for API handlers
    signature: str = ""
    http: list[str] = field(default_factory=list)     # "GET /api/x" requests it sends (JS)


@dataclass
class Edge:
    src: str
    dst: str
    kind: str   # calls | dispatch | references | constructs
    how: str    # name | import | self | typed | protocol | name-match
    line: int


# ----------------------------------------------------------------- helpers

def _module_name(rel: Path) -> str:
    parts = list(rel.with_suffix("").parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _ann_names(node: ast.AST | None) -> list[str]:
    """Return candidate type names (dotted) from an annotation, unwrapping
    Optional, unions, quotes and common generic containers' first argument."""
    if node is None:
        return []
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            return _ann_names(ast.parse(node.value, mode="eval").body)
        except SyntaxError:
            return []
    if isinstance(node, ast.Name):
        return [] if node.id == "None" else [node.id]
    if isinstance(node, ast.Attribute):
        d = _dotted(node)
        return [d] if d else []
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _ann_names(node.left) + _ann_names(node.right)
    if isinstance(node, ast.Subscript):
        outer = _dotted(node.value) or ""
        tail = outer.rsplit(".", 1)[-1]
        sl = node.slice
        if tail in {"Optional", "Annotated", "Final", "ClassVar"}:
            first = sl.elts[0] if isinstance(sl, ast.Tuple) else sl
            return _ann_names(first)
        if tail == "Union":
            elts = sl.elts if isinstance(sl, ast.Tuple) else [sl]
            return [n for e in elts for n in _ann_names(e)]
        return []
    return []


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _url_pattern(arg: ast.AST) -> str | None:
    """Regex for a URL literal or f-string used in a test client call."""
    import re
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("/"):
        return re.escape(arg.value.split("?")[0])
    if isinstance(arg, ast.JoinedStr):
        out = ""
        for v in arg.values:
            if isinstance(v, ast.Constant):
                out += re.escape(str(v.value).split("?")[0])
                if "?" in str(v.value):
                    return out
            else:
                out += "[^/]+"
        return out if out.startswith("/") or out.startswith("\\/") else None
    return None


def _route_of(fn: ast.AST) -> str | None:
    for d in getattr(fn, "decorator_list", []):
        if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in {
            "get", "post", "put", "delete", "patch"
        }:
            path = d.args[0].value if d.args and isinstance(d.args[0], ast.Constant) else ""
            owner = _dotted(d.func.value) or ""
            return f"{d.func.attr.upper()} {path} @{owner}"
    return None


def _signature(fn: ast.AST) -> str:
    if isinstance(fn, ast.ClassDef):
        return "class " + fn.name
    try:
        args = ast.unparse(fn.args)
    except Exception:
        args = "..."
    prefix = "async def " if isinstance(fn, ast.AsyncFunctionDef) else "def "
    sig = f"{prefix}{fn.name}({args})"
    return sig if len(sig) <= 120 else sig[:117] + "..."


# ------------------------------------------------------------ per-file scan

class _FileScan(ast.NodeVisitor):
    """Collect definitions, imports, typed variables and raw call sites."""

    def __init__(self, rel: str, module: str, is_pkg: bool):
        self.rel, self.module, self.is_pkg = rel, module, is_pkg
        self.defs: list[dict] = []
        self.imports: dict[str, str] = {}       # alias -> dotted target
        self.calls: list[dict] = []             # raw call sites
        self.refs: list[dict] = []              # function names used as values
        self.var_types: dict[str, dict[str, list[str]]] = {}   # def id -> var -> type names
        self.attr_types: dict[str, dict[str, list[str]]] = {}  # class id -> attr -> type names
        self.returns: dict[str, list[str]] = {}               # def id -> return type names
        self.module_returns: dict[str, str] = {}              # def id -> module it returns
        self.tuple_returns: dict[str, list[list[str]]] = {}   # def id -> element types
        self.router_prefix: dict[str, str] = {}               # router var -> URL prefix
        self.http_calls: list[dict] = []                      # client.post("/x") sites
        self.state_assigns: dict[str, tuple[list[str], str]] = {}  # app.state.X -> (types, owner)
        self._stack: list[dict] = []

    # -- scope helpers
    def _cur(self):
        return self._stack[-1] if self._stack else None

    def _cur_func(self):
        for s in reversed(self._stack):
            if s["kind"] != "class":
                return s
        return None

    def _cur_class(self):
        """The class whose method we are directly inside (for `self`)."""
        if len(self._stack) >= 2 and self._stack[-1]["kind"] == "method":
            return self._stack[-2]
        for s in reversed(self._stack):
            if s["kind"] == "class":
                return s
        return None

    # -- imports
    def _resolve_rel(self, module: str | None, level: int) -> str:
        if not level:
            return module or ""
        base = self.module.split(".")
        if not self.is_pkg:
            base = base[:-1]
        base = base[: len(base) - (level - 1)] if level > 1 else base
        return ".".join([*base, module] if module else base)

    def visit_Import(self, node):
        for a in node.names:
            self.imports[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        mod = self._resolve_rel(node.module, node.level)
        for a in node.names:
            if a.name != "*":
                self.imports[a.asname or a.name] = f"{mod}.{a.name}"
        self.generic_visit(node)

    # -- definitions
    def _enter(self, node, kind):
        parent = self._cur()
        pid = parent["id"] if parent else None
        did = f"{pid}.{node.name}" if pid else f"{self.module}.{node.name}"
        d = {
            "id": did, "name": node.name, "kind": kind, "file": self.rel,
            "line": node.lineno, "end": getattr(node, "end_lineno", node.lineno),
            "parent": pid, "module": self.module,
            "signature": _signature(node), "route": _route_of(node),
        }
        if kind != "class":
            a = node.args
            d["params"] = [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs if x.arg not in ("self", "cls")]
        d["decorators"] = [(_dotted(x.func if isinstance(x, ast.Call) else x) or "").rsplit(".", 1)[-1]
                           for x in node.decorator_list]
        if kind == "class":
            d["field_types"] = sorted({_dotted(n) for b in node.body if isinstance(b, ast.AnnAssign)
                                       for n in ast.walk(b.annotation)
                                       if isinstance(n, (ast.Name, ast.Attribute)) and _dotted(n)})
            d["raw_bases"] = [_dotted(b) for b in node.bases if _dotted(b)]
            d["methods"] = [b.name for b in node.body if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef))]
        self.defs.append(d)
        self._stack.append(d)
        return d

    def visit_ClassDef(self, node):
        d = self._enter(node, "class")
        # class-level annotations become attribute types (dataclass/pydantic fields)
        attrs = self.attr_types.setdefault(d["id"], {})
        for b in node.body:
            if isinstance(b, ast.AnnAssign) and isinstance(b.target, ast.Name):
                attrs[b.target.id] = _ann_names(b.annotation)
        for deco in node.decorator_list:
            self.visit(deco)
        for b in node.body:
            self.visit(b)
        self._stack.pop()

    def _visit_func(self, node):
        parent = self._cur()
        kind = "method" if parent and parent["kind"] == "class" else "function"
        for deco in node.decorator_list:
            self.visit(deco)
        d = self._enter(node, kind)
        types = self.var_types.setdefault(d["id"], {})
        all_args = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
        for a in all_args:
            if a.annotation is not None:
                types[a.arg] = _ann_names(a.annotation)
        self.returns[d["id"]] = _ann_names(node.returns)
        r = node.returns
        if (isinstance(r, ast.Subscript) and (_dotted(r.value) or "").rsplit(".", 1)[-1] in {"tuple", "Tuple"}
                and isinstance(r.slice, ast.Tuple)):
            self.tuple_returns[d["id"]] = [_ann_names(e) for e in r.slice.elts]
        for b in node.body:
            self.visit(b)
        for dflt in node.args.defaults + [x for x in node.args.kw_defaults if x]:
            self.visit(dflt)
        self._stack.pop()

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    # -- typed assignments
    def _record_assign(self, target, value_types: list[str], ann: list[str] | None = None):
        types = ann or value_types
        if not types:
            return
        fn = self._cur_func()
        if isinstance(target, ast.Name) and fn:
            self.var_types.setdefault(fn["id"], {})[target.id] = types
        elif (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Attribute)
              and target.value.attr == "state"):
            owner = fn["id"] if fn else f"{self.module}.<module>"
            self.state_assigns[target.attr] = (types, owner)
        elif (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
              and target.value.id == "self"):
            cls = self._cur_class()
            if cls:
                self.attr_types.setdefault(cls["id"], {})[target.attr] = types

    @staticmethod
    def _import_module_target(value) -> str | None:
        if (isinstance(value, ast.Call) and (_dotted(value.func) or "").endswith("import_module")
                and value.args and isinstance(value.args[0], ast.Constant)
                and isinstance(value.args[0].value, str)):
            return value.args[0].value
        return None

    def _value_types(self, value) -> list[str]:
        """Types we can read straight off an expression: `Cls(...)`, a typed
        name, or `param` whose annotation we know (resolved later)."""
        if isinstance(value, ast.Call):
            d = _dotted(value.func)
            return [f"@call:{d}"] if d else []
        if isinstance(value, ast.Name):
            return [f"@var:{value.id}"]
        if isinstance(value, ast.BoolOp):  # `x or Default()`
            out = []
            for v in value.values:
                out += self._value_types(v)
            return out
        if isinstance(value, ast.Await):
            return self._value_types(value.value)
        return []

    def visit_Assign(self, node):
        mod = self._import_module_target(node.value)
        if mod:
            for t in node.targets:
                if isinstance(t, ast.Name):
                    fn = self._cur_func()
                    if fn:
                        self.var_types.setdefault(fn["id"], {})[t.id] = [f"@mod:{mod}"]
                    else:
                        self.imports[t.id] = mod
        if (isinstance(node.value, ast.Call) and (_dotted(node.value.func) or "").endswith("APIRouter")):
            for kw in node.value.keywords:
                if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            self.router_prefix[t.id] = kw.value.value
        vt = self._value_types(node.value)
        for t in node.targets:
            if isinstance(t, ast.Tuple) and isinstance(node.value, ast.Call):
                d = _dotted(node.value.func)
                if d:
                    for i, el in enumerate(t.elts):
                        self._record_assign(el, [f"@callidx:{i}:{d}"])
                continue
            self._record_assign(t, vt)
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        self._record_assign(node.target, self._value_types(node.value) if node.value else [],
                            _ann_names(node.annotation))
        self.generic_visit(node)

    def visit_With(self, node):
        for item in node.items:
            if item.optional_vars is not None:
                self._record_assign(item.optional_vars, self._value_types(item.context_expr))
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    def visit_Return(self, node):
        mod = self._import_module_target(node.value) if node.value else None
        fn = self._cur_func()
        if fn and isinstance(node.value, ast.Tuple) and fn["id"] not in self.tuple_returns:
            self.tuple_returns[fn["id"]] = [self._value_types(e) for e in node.value.elts]
        if mod and fn:
            self.module_returns[fn["id"]] = mod
        self.generic_visit(node)

    # -- calls and references
    def visit_Call(self, node):
        fn = self._cur_func()
        owner = fn["id"] if fn else (self._cur()["id"] if self._cur() else f"{self.module}.<module>")
        self.calls.append({"owner": owner, "func": node.func, "line": node.lineno})
        f = node.func
        if (isinstance(f, ast.Attribute) and f.attr in {"get", "post", "put", "delete", "patch"}
                and node.args and is_test_file(self.rel)):
            pat = _url_pattern(node.args[0])
            if pat:
                self.http_calls.append({"owner": owner, "method": f.attr.upper(), "pattern": pat,
                                        "line": node.lineno})
        # functions passed as arguments are references (callbacks, graph nodes)
        for a in list(node.args) + [k.value for k in node.keywords]:
            if isinstance(a, (ast.Name, ast.Attribute)):
                self.refs.append({"owner": owner, "expr": a, "line": a.lineno})
        self.generic_visit(node)


# --------------------------------------------------------------- resolution

class Index:
    def __init__(self, root: Path):
        self.root = root
        self.defs: dict[str, Def] = {}
        self.edges: list[Edge] = []
        self.notes: list[str] = []

    # public helpers used by query.py
    def to_json(self) -> dict:
        return {"version": INDEX_VERSION, "root": str(self.root),
                "defs": [asdict(d) for d in self.defs.values()],
                "edges": [asdict(e) for e in self.edges]}

    @classmethod
    def from_json(cls, data: dict) -> "Index":
        ix = cls(Path(data["root"]))
        ix.defs = {d["id"]: Def(**d) for d in data["defs"]}
        ix.edges = [Edge(**e) for e in data["edges"]]
        return ix


def _skip_dir(d: Path) -> bool:
    return d.name.startswith(".") or d.name in SKIP_PARTS or (d / "pyvenv.cfg").exists()


def _source(name: str) -> bool:
    from .jsindex import is_js
    return name.endswith(".py") or is_js(name)


def _iter_files(root: Path, paths: list[str] | None = None):
    """Every .py, .js/.ts/.vue (and friends) file under the given paths
    (default: the whole root), skipping hidden folders, virtualenvs,
    node_modules, build output and caches."""
    import os
    root = root.resolve()
    tops = [root / x for x in paths] if paths else [root]
    seen = set()
    for top in tops:
        if top.is_file() and _source(top.name):
            if top not in seen:
                seen.add(top)
                yield top
            continue
        if not top.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(top):
            here = Path(dirpath)
            dirnames[:] = sorted(n for n in dirnames if not _skip_dir(here / n))
            for f in sorted(filenames):
                if _source(f):
                    p = here / f
                    if p not in seen:
                        seen.add(p)
                        yield p


def build(root: Path, cache_path: Path | None = None, paths: list[str] | None = None) -> Index:
    root = root.resolve()
    scans: list[_FileScan] = []
    new_cache: dict = {}
    js_files: list[str] = []
    for p in _iter_files(root, paths):
        rel = p.relative_to(root)
        if p.suffix != ".py":
            js_files.append(rel.as_posix())
            continue
        raw = p.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        try:
            tree = ast.parse(raw.decode("utf-8-sig"), filename=str(rel))
        except SyntaxError:
            continue
        s = _FileScan(rel.as_posix(), _module_name(rel), rel.name == "__init__.py")
        s.visit(tree)
        scans.append(s)
        new_cache[rel.as_posix()] = digest
    ix = _resolve(root, scans)
    if js_files:
        from .jsindex import build_js
        defs, edges, notes = build_js(root, js_files, cache_path.with_name("js-scan.json") if cache_path else None,
                                      Def, Edge, is_test_file)
        ix.defs.update(defs)
        ix.edges += edges
        ix.notes += notes
    if cache_path:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(new_cache))
    return ix


def _resolve(root: Path, scans: list[_FileScan]) -> Index:
    ix = Index(root)
    raw_defs = {}
    for s in scans:
        for d in s.defs:
            raw_defs[d["id"]] = (d, s)
    modules = {s.module: s for s in scans}

    def lookup_dotted(name: str, s: _FileScan, scope_chain: list[str]) -> str | None:
        """Resolve a (possibly dotted) name used inside scope_chain of file s
        to a def id."""
        head, _, rest = name.partition(".")
        target = None
        for scope in scope_chain:                       # enclosing functions/classes
            cand = f"{scope}.{head}"
            if cand in raw_defs:
                target = cand
                break
        if target is None:
            if f"{s.module}.{head}" in raw_defs:
                target = f"{s.module}.{head}"
            elif head in s.imports:
                target = s.imports[head]
            else:
                return None
        full = f"{target}.{rest}" if rest else target
        # follow re-exports: pkg.Name imported into pkg/__init__.py
        for _ in range(5):
            if full in raw_defs:
                return full
            mod, _, last = full.rpartition(".")
            m = modules.get(mod)
            if m and last in m.imports:
                full = m.imports[last]
                continue
            break
        return full if full in raw_defs else (full if full in modules else None)

    def scope_chain(owner: str) -> list[str]:
        chain, cur = [], owner
        while cur in raw_defs:
            chain.append(cur)
            cur = raw_defs[cur][0]["parent"]
        return chain

    # classes: resolved bases and protocol flag
    class_bases: dict[str, list[str]] = {}
    for did, (d, s) in raw_defs.items():
        if d["kind"] == "class":
            bases = []
            for b in d.get("raw_bases", []):
                r = lookup_dotted(b, s, scope_chain(d["parent"]) if d["parent"] else [])
                bases.append(r or b)
            class_bases[did] = bases

    def is_protocol(cid: str, seen=None) -> bool:
        seen = seen or set()
        if cid in seen:
            return False
        seen.add(cid)
        return any(b.rsplit(".", 1)[-1] == "Protocol" or (b in class_bases and is_protocol(b, seen))
                   for b in class_bases.get(cid, []))

    def mro(cid: str) -> list[str]:
        out, todo = [], [cid]
        while todo:
            c = todo.pop(0)
            if c in out or c not in raw_defs:
                continue
            out.append(c)
            todo += class_bases.get(c, [])
        return out

    def find_method(cid: str, name: str) -> str | None:
        for c in mro(cid):
            m = f"{c}.{name}"
            if m in raw_defs:
                return m
        return None

    protocols = {c for c in class_bases if is_protocol(c)}
    concrete = [c for c in class_bases if c not in protocols]
    implementers: dict[str, list[str]] = {}
    for p in protocols:
        need = set(raw_defs[p][0].get("methods", []))
        if not need:
            continue
        impl = []
        for c in concrete:
            if p in mro(c):
                impl.append(c)
                continue
            have = {m for k in mro(c) for m in raw_defs[k][0].get("methods", [])}
            if not need <= have:
                continue
            # structural match must also agree on parameter names, so that two
            # unrelated `generate(...)` methods are not treated as one interface
            ok = True
            for m in need:
                want = set(raw_defs[f"{p}.{m}"][0].get("params", []))
                got = set(raw_defs[find_method(c, m)][0].get("params", []))
                if not want <= got:
                    ok = False
                    break
            if ok:
                impl.append(c)
        implementers[p] = impl

    def visible(owner: str, target: str) -> bool:
        """Test doubles only stand in for calls made from their own file."""
        tf = raw_defs[target][0]["file"]
        if not is_test_file(tf):
            return True
        of = raw_defs[owner][0]["file"] if owner in raw_defs else ""
        return of == tf

    state_map = {k: (t, o, sc) for sc in scans if not is_test_file(sc.rel)
                 for k, (t, o) in sc.state_assigns.items()}

    # type resolution: type names -> class ids
    def types_to_classes(names: list[str], s: _FileScan, owner: str, depth=0) -> list[str]:
        out = []
        if depth > 4:
            return out
        for n in names:
            if n.startswith("@call:"):
                tgt = lookup_dotted(n[6:], s, scope_chain(owner))
                if tgt in class_bases:
                    out.append(tgt)
                elif tgt in raw_defs:  # factory function: use return annotation
                    ts, fs = raw_defs[tgt]
                    out += types_to_classes(fs.returns.get(tgt, []), fs, tgt, depth + 1)
            elif n.startswith("@var:"):
                out += var_type(n[5:], s, owner, depth + 1)
            elif n.startswith("@callidx:"):
                _, idx, d = n.split(":", 2)
                tgt = lookup_dotted(d, s, scope_chain(owner))
                if tgt in raw_defs:
                    fs = raw_defs[tgt][1]
                    els = fs.tuple_returns.get(tgt, [])
                    if int(idx) < len(els):
                        out += types_to_classes(els[int(idx)], fs, tgt, depth + 1)
            else:
                tgt = lookup_dotted(n, s, scope_chain(owner))
                if tgt in class_bases:
                    out.append(tgt)
        return out

    def var_type(var: str, s: _FileScan, owner: str, depth=0) -> list[str]:
        for scope in scope_chain(owner):
            t = s.var_types.get(scope, {}).get(var)
            if t:
                return types_to_classes(t, s, scope, depth)
        return []

    def attr_type(cid: str, attr: str, depth=0) -> list[str]:
        for c in mro(cid):
            d, s = raw_defs[c]
            t = s.attr_types.get(c, {}).get(attr)
            if t:
                # attribute assigned from a parameter: the param's annotation lives
                # on the method that did the assignment; search the class's methods
                out = []
                for n in t:
                    if n.startswith("@var:"):
                        for m in d.get("methods", []):
                            out += var_type(n[5:], s, f"{c}.{m}", depth + 1)
                    else:
                        out += types_to_classes([n], s, c, depth + 1)
                if out:
                    return out
        return []

    def enclosing_class(owner: str) -> str | None:
        cur = owner
        while cur in raw_defs:
            d = raw_defs[cur][0]
            if d["kind"] == "method":
                return d["parent"]
            cur = d["parent"]
        return None

    def expr_types(expr: ast.AST, s: _FileScan, owner: str) -> list[str]:
        if isinstance(expr, ast.Name):
            if expr.id == "self":
                c = enclosing_class(owner)
                return [c] if c else []
            t = var_type(expr.id, s, owner)
            if t:
                return t
            tgt = lookup_dotted(expr.id, s, scope_chain(owner))
            return [tgt] if tgt in class_bases else []
        if isinstance(expr, ast.Attribute):
            if isinstance(expr.value, ast.Attribute) and expr.value.attr == "state" and expr.attr in state_map:
                types, sowner, sscan = state_map[expr.attr]
                return types_to_classes(types, sscan, sowner)
            out = []
            for c in expr_types(expr.value, s, owner):
                out += attr_type(c, expr.attr)
            return out
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Name) and expr.func.id == "super":
                c = enclosing_class(owner)
                return class_bases.get(c, []) if c else []
            d = _dotted(expr.func)
            return types_to_classes([f"@call:{d}"], s, owner) if d else []
        return []

    all_scans = {sc.module: sc for sc in scans}

    def module_of(expr: ast.AST, s: _FileScan, owner: str) -> str | None:
        """Module an expression evaluates to via importlib.import_module."""
        if isinstance(expr, ast.Name):
            for scope in scope_chain(owner):
                for t in s.var_types.get(scope, {}).get(expr.id, []):
                    if t.startswith("@mod:"):
                        return t[5:]
            return None
        if isinstance(expr, ast.Call):
            d = _dotted(expr.func)
            tgt = lookup_dotted(d, s, scope_chain(owner)) if d else None
            if tgt in raw_defs:
                return raw_defs[tgt][1].module_returns.get(tgt)
        return None

    method_index: dict[str, list[str]] = {}
    for did, (d, _) in raw_defs.items():
        if d["kind"] == "method":
            method_index.setdefault(d["name"], []).append(did)

    edges: dict[tuple, Edge] = {}

    module_owners: dict[str, _FileScan] = {}

    def add(src, dst, kind, how, line):
        if dst == src or dst not in raw_defs:
            return
        if src not in raw_defs:
            if not src.endswith(".<module>"):
                return
            module_owners[src] = cur_scan[0]
        key = (src, dst, kind)
        if key not in edges:
            edges[key] = Edge(src, dst, kind, how, line)

    def add_call_target(owner, tgt, how, line):
        if tgt in class_bases:
            add(owner, tgt, "constructs", how, line)
            init = find_method(tgt, "__init__")
            if init:
                add(owner, init, "calls", how, line)
        else:
            add(owner, tgt, "calls", how, line)

    cur_scan = [None]
    for s in scans:
        cur_scan[0] = s
        for c in s.calls:
            owner, func, line = c["owner"], c["func"], c["line"]
            chain = scope_chain(owner)
            if isinstance(func, ast.Name):
                tgt = lookup_dotted(func.id, s, chain)
                if tgt:
                    add_call_target(owner, tgt, "import" if func.id in s.imports else "name", line)
                continue
            if not isinstance(func, ast.Attribute):
                continue
            # module.attr or imported Class.attr
            d = _dotted(func)
            if d and d.split(".")[0] != "self":
                tgt = lookup_dotted(d, s, chain)
                if tgt and tgt in raw_defs:
                    add_call_target(owner, tgt, "import", line)
                    continue
                cls = lookup_dotted(d.rsplit(".", 1)[0], s, chain) if "." in d else None
                if cls in class_bases and not find_method(cls, func.attr):
                    # inherited framework classmethod, e.g. Model.model_validate(...)
                    add(owner, cls, "constructs", "typed", line)
                    continue
            mod = module_of(func.value, s, owner)
            if mod:
                tgt = lookup_dotted(f"{mod}.{func.attr}", s, []) or (
                    f"{mod}.{func.attr}" if f"{mod}.{func.attr}" in raw_defs else None)
                if tgt:
                    add_call_target(owner, tgt, "import", line)
                    continue
            types = expr_types(func.value, s, owner)
            resolved = False
            for t in types:
                m = find_method(t, func.attr)
                if m:
                    how = "self" if isinstance(func.value, ast.Name) and func.value.id == "self" else "typed"
                    add(owner, m, "calls", how, line)
                    resolved = True
                if t in implementers:
                    for impl in implementers[t]:
                        im = find_method(impl, func.attr)
                        if im and visible(owner, im):
                            add(owner, im, "dispatch", "protocol", line)
                            resolved = True
            if not resolved and not types:
                cands = [c for c in method_index.get(func.attr, []) if visible(owner, c)]
                if len(cands) == 1 and not func.attr.startswith("__"):
                    add(owner, cands[0], "calls", "name-match", line)
        for r in s.refs:
            owner, expr = r["owner"], r["expr"]
            d = _dotted(expr)
            if not d:
                continue
            tgt = None
            if d.startswith("self."):
                c = enclosing_class(owner)
                tgt = find_method(c, d.split(".", 1)[1]) if c and d.count(".") == 1 else None
            else:
                tgt = lookup_dotted(d, s, scope_chain(owner))
            if tgt in raw_defs and raw_defs[tgt][0]["kind"] != "class":
                add(owner, tgt, "references", "name", r["line"])

    # implicit calls: building a model runs its validators/properties and
    # builds the models of its fields
    implicit = {"field_validator", "model_validator", "validator", "root_validator",
                "computed_field", "property", "cached_property", "field_serializer",
                "model_serializer", "__post_init__"}
    for did, (d, s) in raw_defs.items():
        if d["kind"] == "method" and (implicit & set(d.get("decorators", [])) or d["name"] in {"__post_init__", "model_post_init"}):
            add(d["parent"], did, "calls", "implicit", d["line"])
        if d["kind"] == "class":
            for ft in d.get("field_types", []):
                tgt = lookup_dotted(ft, s, scope_chain(d["parent"]) if d["parent"] else [])
                if tgt in class_bases and tgt != did:
                    add(did, tgt, "constructs", "implicit", d["line"])

    # HTTP test calls -> route handlers (prefix from the module's APIRouter)
    import re as _re
    routes = []
    for did, (d, s) in raw_defs.items():
        r = d.get("route")
        if r:
            method, path, owner = (r.split(" ", 2) + ["", ""])[:3]
            prefix = s.router_prefix.get(owner.lstrip("@"), "")
            full = prefix + path
            d["route"] = f"{method} {full}"
            rx = _re.sub(r"\\{[^}]+\\}", "[^/]+", _re.escape(full))
            routes.append((method, _re.compile(rx + "/?$"), did))
    for s in scans:
        for h in s.http_calls:
            for method, rx, did in routes:
                if method == h["method"] and rx.fullmatch(_re.sub(r"\[\^/\]\+", "x", h["pattern"]).replace("\\", "")) :
                    add(h["owner"], did, "calls", "http", h["line"])

    # protocol method -> implementer method dispatch, so walks through a
    # protocol node also reach implementations
    for p, impls in implementers.items():
        for m in raw_defs[p][0].get("methods", []):
            pm = f"{p}.{m}"
            for impl in impls:
                im = find_method(impl, m)
                if im and im != pm and visible(pm, im):
                    add(pm, im, "dispatch", "protocol", raw_defs[pm][0]["line"])

    for did, (d, s) in raw_defs.items():
        ix.defs[did] = Def(
            id=did, name=d["name"], kind=d["kind"], file=d["file"], line=d["line"], end=d["end"],
            parent=d["parent"], module=d["module"],
            is_test=is_test_file(d["file"]) and (d["name"].startswith("test") or d["kind"] == "class"),
            is_protocol=did in protocols, bases=class_bases.get(did, []),
            methods=d.get("methods", []), route=d.get("route"), signature=d["signature"],
        )
    for mid, s in module_owners.items():
        ix.defs[mid] = Def(id=mid, name="<module>", kind="module", file=s.rel, line=1, end=1,
                           parent=None, module=s.module, is_test=False, signature="module level")
    ix.edges = list(edges.values())
    return ix
