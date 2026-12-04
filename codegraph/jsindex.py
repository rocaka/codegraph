"""JavaScript, TypeScript and Vue support.

`js/scan.cjs` (run with Node, using a vendored copy of @babel/parser) reads
each file and reports its definitions, imports, exports, calls, values passed
around, template component tags, routes and HTTP calls. This module links
those facts across files into the same Def/Edge graph the Python indexer
builds:

- ES imports and re-exports (`export * from`, `export {a as b} from`), with
  path aliases from vite.config / jsconfig / tsconfig (`@/` -> `src/`);
- Vue single-file components: `<script setup>` and Options API members, calls
  and values used in the template, and child components rendered there
  (imported, registered with `components:` / `app.component`, or found by
  file name as auto-import plugins do);
- Pinia stores (`defineStore`), composables and factories: `const s = useX()`
  then `s.action()` resolves to the function defined inside `useX`;
- classes (`new X()`, `this.method()`, `extends`) and JSDoc `@param {Type}`;
- router routes (`{path, component}`) recorded on the page component;
- test files: `test()/it()` callbacks, or the whole file for plain scripts.

Calls on values whose type cannot be worked out are linked only when exactly
one project method has that name, and are marked as guesses.
"""
from __future__ import annotations

import hashlib
import json
import posixpath
import re
import shutil
import subprocess
from importlib import resources
from pathlib import Path

JS_EXTS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".cts", ".vue")
RESOLVE_EXTS = (".js", ".ts", ".vue", ".jsx", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".json")
SCAN_VERSION = 1

GLOBALS = {
    "console", "Math", "JSON", "Object", "Array", "Promise", "Number", "String", "Boolean", "Date",
    "RegExp", "Error", "Map", "Set", "WeakMap", "WeakSet", "Symbol", "Reflect", "Proxy", "Intl",
    "window", "document", "globalThis", "navigator", "location", "history", "localStorage",
    "sessionStorage", "process", "Buffer", "URL", "URLSearchParams", "performance", "crypto",
    "setTimeout", "clearTimeout", "setInterval", "clearInterval", "requestAnimationFrame",
    "fetch", "assert", "expect", "require", "module", "exports", "import", "self", "AbortController",
    "TextEncoder", "TextDecoder", "Blob", "File", "FileReader", "FormData", "Headers", "Event",
    "CustomEvent", "EventSource", "WebSocket", "Worker", "atob", "btoa", "structuredClone",
}
# method names too common on built-in values to guess from
BUILTIN_METHODS = set("""
push pop shift unshift slice splice map filter reduce reduceRight forEach find findIndex findLast
findLastIndex some every includes indexOf lastIndexOf join concat sort reverse keys values entries
get set has delete add clear then catch finally toString valueOf toJSON trim trimStart trimEnd split
replace replaceAll match matchAll test exec startsWith endsWith toLowerCase toUpperCase padStart
padEnd at flat flatMap fill assign freeze parse stringify call apply bind emit on off once dispatch
commit addEventListener removeEventListener querySelector querySelectorAll getAttribute setAttribute
appendChild removeChild remove focus blur click scrollTo scrollIntoView resolve reject all allSettled
race any next log warn error info debug format from of isArray now toFixed localeCompare charAt
charCodeAt substring substr getTime toISOString close open send write read end start stop abort
preventDefault stopPropagation getItem setItem removeItem json text blob arrayBuffer append
getBoundingClientRect contains toggle observe disconnect unobserve hasOwnProperty map
""".split())
VUE_DOLLAR = re.compile(r"^\$")


def node_path() -> str | None:
    return shutil.which("node")


def is_js(rel: str) -> bool:
    return rel.endswith(JS_EXTS) and not rel.endswith((".d.ts", ".d.mts", ".d.cts", ".min.js"))


def is_test_entry(rel: str) -> bool:
    """A file that is itself a test: x.test.js, x.spec.ts, __tests__/x.js."""
    name = rel.rsplit("/", 1)[-1]
    return bool(re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", name)) or "/__tests__/" in "/" + rel


def module_name(rel: str) -> str:
    for ext in JS_EXTS:
        if rel.endswith(ext):
            return rel[: -len(ext)]
    return rel


# ----------------------------------------------------------------- scanning

def _scanner_version() -> str:
    """Cached scans are reused only with the scanner that produced them."""
    src = resources.files("codegraph").joinpath("js/scan.cjs").read_bytes()
    return f"{SCAN_VERSION}-{hashlib.sha256(src).hexdigest()[:16]}"


def _scan(root: Path, rels: list[str], cache_file: Path | None) -> tuple[dict, list[str]]:
    notes: list[str] = []
    cache: dict = {}
    version = _scanner_version()
    if cache_file and cache_file.exists():
        try:
            cache = json.loads(cache_file.read_text())
            if cache.get("v") != version:
                cache = {}
        except ValueError:
            cache = {}
    old = cache.get("files", {})
    out, todo, digests = {}, [], {}
    for rel in rels:
        try:
            h = hashlib.sha256((root / rel).read_bytes()).hexdigest()
        except OSError:
            continue
        digests[rel] = h
        hit = old.get(rel)
        if hit and hit.get("sha") == h:
            out[rel] = hit["scan"]
        else:
            todo.append(rel)
    if todo:
        node = node_path()
        if not node:
            notes.append(f"Node.js not found: {len(todo)} JavaScript/Vue file(s) were not indexed.")
        else:
            script = resources.files("codegraph").joinpath("js/scan.cjs")
            with resources.as_file(script) as sp:
                for i in range(0, len(todo), 300):
                    chunk = todo[i:i + 300]
                    payload = {"root": str(root), "files": [{"rel": r, "test": is_test_entry(r)} for r in chunk]}
                    r = subprocess.run([node, str(sp)], input=json.dumps(payload), capture_output=True,
                                       text=True, timeout=900)
                    if r.returncode != 0:
                        notes.append("JavaScript scan failed: " + (r.stderr.strip().splitlines() or ["?"])[-1][:300])
                        continue
                    out.update(json.loads(r.stdout))
    bad = [r for r in rels if r in out and "error" in out[r]]
    if bad:
        notes.append(f"{len(bad)} JavaScript/Vue file(s) could not be parsed, e.g. {bad[0]}: {out[bad[0]]['error'][:120]}")
    if cache_file:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps({"v": version, "files": {
            r: {"sha": digests[r], "scan": out[r]} for r in out if r in digests and "error" not in out[r]}}))
    return {r: s for r, s in out.items() if "error" not in s}, notes


# ----------------------------------------------------------------- aliases

def _strip_json_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"(^|[^:\"'])//[^\n]*", r"\1", text)
    return re.sub(r",(\s*[}\]])", r"\1", text)


def path_aliases(root: Path) -> list[tuple[str, str]]:
    """(prefix, folder) pairs, longest prefix first."""
    al: dict[str, str] = {}
    for name in ("tsconfig.json", "jsconfig.json", "tsconfig.app.json"):
        f = root / name
        if not f.is_file():
            continue
        try:
            co = json.loads(_strip_json_comments(f.read_text())).get("compilerOptions", {})
        except ValueError:
            continue
        base = co.get("baseUrl", ".")
        for k, v in (co.get("paths") or {}).items():
            if v and isinstance(v, list):
                al.setdefault(k.rstrip("*"), posixpath.normpath(posixpath.join(base, v[0].rstrip("*"))) + "/")
    for name in ("vite.config.js", "vite.config.ts", "vite.config.mjs", "vue.config.js", "vitest.config.ts",
                 "vitest.config.js", "webpack.config.js", "nuxt.config.ts"):
        f = root / name
        if not f.is_file():
            continue
        text = f.read_text(errors="replace")
        for m in re.finditer(r"""['"]?([@~#][\w/-]*|\w+)['"]?\s*:\s*(?:path\.)?(?:resolve|join)\(\s*__dirname\s*,\s*['"]\.?/?([^'"]*)['"]""", text):
            al.setdefault(m.group(1).rstrip("/") + "/", m.group(2).strip("/") + "/")
        for m in re.finditer(r"""['"]?([@~#][\w/-]*)['"]?\s*:\s*fileURLToPath\(\s*new URL\(\s*['"]\.?/?([^'"]*)['"]""", text):
            al.setdefault(m.group(1).rstrip("/") + "/", m.group(2).strip("/") + "/")
    if not any(k in ("@/", "~/") for k in al) and (root / "src").is_dir():
        al.setdefault("@/", "src/")
        al.setdefault("~/", "src/")
    return sorted(al.items(), key=lambda kv: -len(kv[0]))


def _pascal(tag: str) -> str:
    return re.sub(r"(^|[-_])(\w)", lambda m: m.group(2).upper(), tag)


# ----------------------------------------------------------------- linking

class _Linker:
    def __init__(self, root: Path, scans: dict[str, dict], test_file):
        self.root = root
        self.scans = scans
        self.is_test_file = test_file
        self.aliases = path_aliases(root)
        self.rels = set(scans)
        mods: dict[str, str] = {}
        taken: dict[str, int] = {}
        for rel in sorted(scans):
            m = module_name(rel)
            taken[m] = taken.get(m, 0) + 1
        for rel in sorted(scans):
            m = module_name(rel)
            mods[rel] = m if taken[m] == 1 else rel
        self.mod = mods
        self.raw: dict[str, dict] = {}          # id -> raw def (+ rel)
        self.children: dict[str, dict[str, str]] = {}
        self.lexkids: dict[str, dict[str, str]] = {}
        self.top: dict[str, dict[str, str]] = {}
        self.comp_id: dict[str, str] = {}
        self.comp_by_name: dict[str, list[str]] = {}
        for rel, s in scans.items():
            mod = self.mod[rel]
            self.top[rel] = {}
            for d in s["defs"]:
                did = f"{mod}.{d['qual']}"
                d = dict(d, rel=rel, id=did, pid=f"{mod}.{d['parent']}" if d["parent"] else None)
                self.raw[did] = d
                name = d["name"]
                if d["pid"]:
                    self.children.setdefault(d["pid"], {}).setdefault(name, did)
                    if d.get("lex", True):
                        self.lexkids.setdefault(d["pid"], {}).setdefault(name, did)
                else:
                    self.top[rel].setdefault(name, did)
                if d["kind"] == "component":
                    self.comp_id[rel] = did
                    self.comp_by_name.setdefault(d["name"], []).append(did)
        self.method_index: dict[str, list[str]] = {}
        for did, d in self.raw.items():
            parent = self.raw.get(d["pid"]) if d["pid"] else None
            if (not d.get("lex", True) and d["kind"] == "method") or (
                    parent is not None and parent.get("store") and d["kind"] == "function"):
                self.method_index.setdefault(d["name"], []).append(did)
        self._exp_memo: dict = {}
        self._busy: set = set()
        self._cycle = False
        self.globals_reg: dict[str, tuple] = {}
        self.local_reg: dict[str, dict[str, tuple]] = {}
        for rel, s in scans.items():
            for r in s.get("registers", []):
                key = _pascal(r["tag"])
                if r.get("scope"):
                    self.local_reg.setdefault(f"{self.mod[rel]}.{r['scope']}", {})[key] = (rel, r)
                else:
                    self.globals_reg.setdefault(key, (rel, r))

    # ------------------------------------------------------------- modules
    def resolve_spec(self, frm: str, spec: str) -> str | None:
        spec = spec.split("?", 1)[0]
        if spec.startswith("."):
            base = posixpath.normpath(posixpath.join(posixpath.dirname(frm), spec))
        elif spec.startswith("/"):
            base = spec.lstrip("/")
        else:
            base = None
            for pre, tgt in self.aliases:
                if spec == pre.rstrip("/") or spec.startswith(pre):
                    base = posixpath.normpath(tgt + spec[len(pre):])
                    break
            if base is None:
                return None
        if base in self.rels:
            return base
        for ext in RESOLVE_EXTS:
            if base + ext in self.rels:
                return base + ext
        for ext in RESOLVE_EXTS:
            if f"{base}/index{ext}" in self.rels:
                return f"{base}/index{ext}"
        return None

    def resolve_export(self, rel: str, name: str, depth: int = 0):
        key = (rel, name)
        if key in self._exp_memo:
            return self._exp_memo[key]
        if key in self._busy:               # import cycle: unknown for now, don't cache dependents
            self._cycle = True
            return None
        self._busy.add(key)
        outer, self._cycle = self._cycle, False
        out = self._resolve_export(rel, name, depth)
        self._busy.discard(key)
        if not self._cycle:
            self._exp_memo[key] = out
        self._cycle = outer or self._cycle
        return out

    def _resolve_export(self, rel, name, depth):
        if rel not in self.scans:
            return None
        if depth > 24:
            self._cycle = True
            return None
        s = self.scans[rel]
        if name == "*":
            return ("ns", rel)
        if name == "default" and rel in self.comp_id:
            return self.comp_id[rel]
        if name in s["exports"]:
            local = s["exports"][name]
            if local is None:
                return None
            t, _ = self.lookup(rel, "<module>", local, depth + 1)
            return t
        for r in s["reexports"]:
            if r["exported"] == name:
                r2 = self.resolve_spec(rel, r["src"])
                return self.resolve_export(r2, r["name"], depth + 1) if r2 else None
        if name in self.top[rel]:
            return self.top[rel][name]
        if name != "default":
            for star in s["stars"]:
                r2 = self.resolve_spec(rel, star)
                t = self.resolve_export(r2, name, depth + 1) if r2 else None
                if t:
                    return t
        return None

    # ------------------------------------------------------------- scopes
    def _id(self, rel: str, qual: str) -> str:
        return f"{self.mod[rel]}.{qual}"

    def chain(self, rel: str, owner: str) -> list[str]:
        out = []
        cur = self._id(rel, owner) if owner != "<module>" else None
        while cur and cur in self.raw:
            out.append(cur)
            cur = self.raw[cur]["pid"]
        return out

    def lookup(self, rel, owner, name, depth=0, tpl=False):
        """(target, how) for a bare name used in `owner` of file `rel`."""
        s = self.scans[rel]
        vars_ = s["vars"]
        for scope in self.chain(rel, owner):
            hit = self.lexkids.get(scope, {}).get(name)
            if hit:
                return hit, "name"
            qual = scope[len(self.mod[rel]) + 1:]
            vt = vars_.get(qual, {}).get(name)
            if vt is not None:
                return self.eval(rel, qual, vt, depth + 1)[0], "typed"
            if tpl and self.raw[scope]["kind"] == "component":
                hit = self.children.get(scope, {}).get(name) or self.children.get(scope + ".setup", {}).get(name)
                if hit:
                    return hit, "name"
        if name in self.top[rel]:
            return self.top[rel][name], "name"
        vt = vars_.get("<module>", {}).get(name)
        if vt is not None:
            return self.eval(rel, "<module>", vt, depth + 1)[0], "typed"
        imp = s["imports"].get(name)
        if imp:
            r2 = self.resolve_spec(rel, imp["src"])
            if r2:
                return self.resolve_export(r2, imp["name"], depth + 1), "import"
        return None, None

    def external(self, rel, owner, x) -> bool:
        """True when the chain starts at a global or a package import."""
        while x and x[0] in ("m", "call", "new", "inst"):
            x = x[1]
        if not x or x[0] != "n":
            return False
        name = x[1]
        if name in GLOBALS:
            return True
        imp = self.scans[rel]["imports"].get(name)
        return bool(imp) and self.resolve_spec(rel, imp["src"]) is None

    def this_of(self, rel, owner):
        for scope in self.chain(rel, owner):
            d = self.raw[scope]
            if d["kind"] in ("class", "object", "component") or d.get("store"):
                return scope
        return None

    def member(self, t, key, depth=0):
        if t is None:
            return None
        if depth > 24:
            self._cycle = True
            return None
        if isinstance(t, tuple):
            return self.resolve_export(t[1], key, depth + 1) if t[0] == "ns" else None
        hit = self.children.get(t, {}).get(key)
        if hit:
            return hit
        d = self.raw.get(t)
        if not d:
            return None
        if d["kind"] == "class":
            for b in d.get("bases") or []:
                bt = self.eval(d["rel"], d["parent"] or "<module>", b, depth + 1)[0]
                hit = self.member(bt, key, depth + 1)
                if hit:
                    return hit
        if d.get("returns"):
            rt = self.eval(d["rel"], d["qual"], d["returns"], depth + 1)[0]
            if rt and rt != t:
                return self.member(rt, key, depth + 1)
        if d["kind"] == "component":
            hit = self.children.get(t + ".setup", {}).get(key)
            if hit:
                return hit
        # `const { a } = useOther()` inside a store or composable that returns `{ a }`
        vt = self.scans[d["rel"]]["vars"].get(d["qual"], {}).get(key)
        if vt is not None and d["kind"] in ("function", "component"):
            vt_t = self.eval(d["rel"], d["qual"], vt, depth + 1)[0]
            if isinstance(vt_t, str) and vt_t != t:
                return vt_t
        return None

    def eval(self, rel, owner, x, depth=0, tpl=False):
        """(target, how) for an expression tree."""
        if not x:
            return None, None
        if depth > 24:
            self._cycle = True
            return None, None
        k = x[0]
        if k == "n":
            if tpl and VUE_DOLLAR.match(x[1]):
                return None, None
            return self.lookup(rel, owner, x[1], depth, tpl)
        if k == "this":
            return self.this_of(rel, owner), "self"
        if k == "m":
            t, how = self.eval(rel, owner, x[1], depth + 1, tpl)
            return self.member(t, x[2], depth + 1), how
        if k in ("call", "new", "inst"):
            t, how = self.eval(rel, owner, x[1], depth + 1, tpl)
            if k == "call" and isinstance(t, str) and self.raw.get(t, {}).get("returns"):
                d = self.raw[t]
                rt = self.eval(d["rel"], d["qual"], d["returns"], depth + 1)[0]
                if rt:
                    return rt, how
            return t, how
        if k == "imp":
            r2 = self.resolve_spec(rel, x[1])
            if not r2:
                return None, None
            return (self.comp_id.get(r2) or ("ns", r2)), "import"
        return None, None

    # ------------------------------------------------------------- build
    def link(self):
        edges: dict[tuple, tuple] = {}
        module_owner: dict[str, str] = {}
        http: dict[str, list[str]] = {}
        routes: dict[str, list[str]] = {}

        def owner_id(rel, owner):
            if owner == "<module>":
                mid = f"{self.mod[rel]}.<module>"
                module_owner[mid] = rel
                return mid
            return self._id(rel, owner)

        def add(src, dst, kind, how, line):
            if not isinstance(dst, str) or dst not in self.raw or src == dst:
                return
            key = (src, dst, kind)
            if key not in edges:
                edges[key] = (src, dst, kind, how or "name", line)

        def add_call(src, t, how, line, new=False):
            d = self.raw.get(t) if isinstance(t, str) else None
            if not d:
                return False
            if d["kind"] == "class":
                add(src, t, "constructs", how, line)
                ctor = self.member(t, "constructor")
                if ctor:
                    add(src, ctor, "calls", how, line)
            elif d["kind"] == "component":
                add(src, t, "constructs", how, line)
            elif d["kind"] == "object":
                return False
            else:
                add(src, t, "calls", how, line)
            return True

        def visible(src_rel, t):
            return not self.is_test_file(self.raw[t]["rel"]) or self.raw[t]["rel"] == src_rel

        for rel, s in self.scans.items():
            for c in s["calls"]:
                src = owner_id(rel, c["owner"])
                x = c["x"]
                tpl = bool(c.get("tpl"))
                t, how = self.eval(rel, c["owner"], x[1] if x[0] == "new" else x, 0, tpl)
                if how == "typed" and x[0] == "m" and x[1] == ["this"]:
                    how = "self"
                if add_call(src, t, how, c["line"]):
                    continue
                if t is None and x[0] == "m" and x[2] not in BUILTIN_METHODS and not x[2].startswith(("$", "_")):
                    base_t, _ = self.eval(rel, c["owner"], x[1], 0, tpl)
                    if base_t is None and not self.external(rel, c["owner"], x[1]):
                        cands = [m for m in self.method_index.get(x[2], []) if visible(rel, m)]
                        if len(cands) == 1:
                            add(src, cands[0], "calls", "name-match", c["line"])
            for r in s["refs"]:
                src = owner_id(rel, r["owner"])
                t, how = self.eval(rel, r["owner"], r["x"], 0, bool(r.get("tpl")))
                if not isinstance(t, str) or t not in self.raw:
                    continue
                d = self.raw[t]
                if r.get("tpl") and d.get("computed"):
                    add(src, t, "calls", how, r["line"])
                elif d["kind"] in ("function", "method") or (d["kind"] == "component" and r["x"][0] == "imp"):
                    add(src, t, "references", how, r["line"])
            for tg in s["tags"]:
                src = owner_id(rel, tg["owner"])
                t, how = None, "template"
                if tg.get("ref"):
                    t = self.eval(rel, tg["owner"], ["n", tg["ref"].split(".")[0]], 0, True)[0]
                    for part in tg["ref"].split(".")[1:]:
                        t = self.member(t, part)
                else:
                    tag = tg["tag"]
                    for nm in dict.fromkeys([tag, _pascal(tag)]):
                        if "." in nm:
                            parts = nm.split(".")
                            t = self.lookup(rel, tg["owner"], parts[0], 0, True)[0]
                            for p in parts[1:]:
                                t = self.member(t, p)
                        else:
                            t = self.lookup(rel, tg["owner"], nm, 0, True)[0]
                        if t:
                            break
                    if not t:
                        p = _pascal(tag)
                        reg = self.local_reg.get(src, {}).get(p) or self.globals_reg.get(p)
                        if reg:
                            rrel, rr = reg
                            t = self.eval(rrel, rr.get("scope") or "<module>", rr["ref"])[0]
                        if not t:
                            cands = self.comp_by_name.get(p, [])
                            if len(cands) == 1:
                                t, how = cands[0], "auto"
                add_call(src, t, how, tg["line"])
            for h in s["http"]:
                src = owner_id(rel, h["owner"])
                http.setdefault(src, [])
                sig = f"{h['method']} {h['url']}"
                if sig not in http[src]:
                    http[src].append(sig)
            for rt in s["routes"]:
                t = self.eval(rel, rt["owner"], rt["x"])[0]
                if isinstance(t, str) and t in self.raw:
                    routes.setdefault(t, [])
                    if rt["path"] not in routes[t]:
                        routes[t].append(rt["path"])
                    add(owner_id(rel, rt["owner"]), t, "references", "import", rt["line"])
        # a call and a reference between the same pair: keep the call
        strong = {(a, b) for (a, b, k) in edges if k != "references"}
        out_edges = [e for (a, b, k), e in edges.items() if k != "references" or (a, b) not in strong]
        return out_edges, module_owner, http, routes


def build_js(root: Path, rels: list[str], cache_file: Path | None, Def, Edge, is_test_file):
    """Returns (defs, edges, notes) for the given JS/TS/Vue files."""
    scans, notes = _scan(root, rels, cache_file)
    if not scans:
        return {}, [], notes
    L = _Linker(root, scans, is_test_file)
    raw_edges, module_owner, http, routes = L.link()
    defs = {}
    for did, d in L.raw.items():
        bases = []
        for b in d.get("bases") or []:
            t = L.eval(d["rel"], d["parent"] or "<module>", b)[0]
            bases.append(t if isinstance(t, str) else ".".join(str(p) for p in b if isinstance(p, str) and p not in ("n", "m")))
        kids = L.children.get(did, {})
        defs[did] = Def(
            id=did, name=d["name"], kind=d["kind"], file=d["rel"], line=d["line"], end=d["end"],
            parent=d["pid"], module=L.mod[d["rel"]], is_test=bool(d.get("test")),
            bases=bases, methods=[n for n, k in kids.items() if L.raw[k]["kind"] == "method"],
            route=("PAGE " + ", ".join(routes[did])) if did in routes else None,
            signature=d.get("sig", ""), http=http.get(did, []),
        )
    used = {e[0] for e in raw_edges}
    for rel, s in scans.items():
        mid = f"{L.mod[rel]}.<module>"
        if s.get("testEntry") or mid in used or mid in http:
            defs[mid] = Def(id=mid, name="<module>", kind="module", file=rel, line=1, end=1, parent=None,
                            module=L.mod[rel], is_test=bool(s.get("testEntry")),
                            signature="test file" if s.get("testEntry") else "module level",
                            http=http.get(mid, []))
    edges = [Edge(src=a, dst=b, kind=k, how=h, line=ln) for a, b, k, h, ln in raw_edges if a in defs and b in defs]
    errs = sum(s.get("errors", 0) for s in scans.values())
    if errs:
        notes.append(f"{errs} JavaScript syntax error(s) recovered while parsing.")
    return defs, edges, notes
