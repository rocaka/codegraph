"""Queries over an Index, rendered as compact text for coding agents.

Every answer states its exact total and how many lines are shown, so an agent
never has to guess whether a list was cut off.
"""
from __future__ import annotations

import json
from collections import deque
from pathlib import Path

from .indexer import Def, Index, is_test_file

CALL_KINDS = {"calls", "dispatch", "constructs"}
WALK_KINDS = CALL_KINDS | {"references"}


class Graph:
    def __init__(self, ix: Index):
        self.ix = ix
        self.follow_refs = False  # passing a function is not running it
        self.defs = ix.defs
        self.out: dict[str, list] = {}
        self.inc: dict[str, list] = {}
        for e in ix.edges:
            self.out.setdefault(e.src, []).append(e)
            self.inc.setdefault(e.dst, []).append(e)

    # ---------------------------------------------------------------- lookup
    def resolve(self, name: str) -> list[str]:
        """Accept a full id, a qualified tail (Class.method) or a bare name."""
        name = name.strip().rstrip("()")
        if name in self.defs:
            return [name]
        if ":" in name:  # path.py:Qual.name
            path, qual = name.split(":", 1)
            return [d.id for d in self.defs.values()
                    if (d.file.endswith(path) or d.module.endswith(path)) and d.id.endswith("." + qual)]
        hits = [d.id for d in self.defs.values() if d.id.endswith("." + name)]
        return hits

    def _one(self, name: str) -> tuple[str | None, str | None]:
        hits = self.resolve(name)
        if len(hits) == 1:
            return hits[0], None
        if not hits:
            return None, f"No definition matches '{name}'."
        lines = [f"'{name}' is ambiguous ({len(hits)} matches); pass one of:"]
        lines += [f"  {self.short(h)}  {self.loc(h)}" for h in hits[:20]]
        return None, "\n".join(lines)

    def short(self, did: str) -> str:
        d = self.defs[did]
        return did[len(d.module) + 1:] if did.startswith(d.module + ".") else did

    def loc(self, did: str, line: int | None = None) -> str:
        d = self.defs[did]
        return f"{d.file}:{line or d.line}"

    def owner_ctx(self, did: str) -> str:
        """Readable caller label: Qual.name plus a marker for tests/routes."""
        d = self.defs[did]
        tag = ""
        if d.route:
            tag = f"  [route {d.route}]"
        elif d.is_test:
            tag = "  [test]"
        return f"{self.short(did)}{tag}"

    # --------------------------------------------------------------- queries
    def find(self, name: str, limit: int) -> str:
        hits = self.resolve(name)
        if not hits:
            low = name.lower()
            hits = [d.id for d in self.defs.values() if low in d.name.lower()]
        lines = [f"{len(hits)} definition(s) for '{name}'" + (f", showing {limit}" if len(hits) > limit else "")]
        for h in hits[:limit]:
            d = self.defs[h]
            lines.append(f"  {self.loc(h)}  {d.kind} {self.short(h)}  {d.signature}")
        return "\n".join(lines)

    def callers(self, name: str, limit: int, include_tests: bool, kinds=CALL_KINDS) -> str:
        did, err = self._one(name)
        if err:
            return err
        es = [e for e in self.inc.get(did, []) if e.kind in kinds or e.kind == "references"]
        prod = [e for e in es if not is_test_file(self.defs[e.src].file)]
        tests = [e for e in es if is_test_file(self.defs[e.src].file)]
        shown = prod + (tests if include_tests else [])
        head = (f"{self.short(did)} ({self.loc(did)}): {len(prod)} production caller(s), "
                f"{len(tests)} in tests" + ("" if include_tests else " (hidden; --tests to list)"))
        lines = [head]
        for e in sorted(shown, key=lambda e: (self.defs[e.src].file, e.line))[:limit]:
            lines.append(f"  {self.loc(e.src, e.line)}  {self.owner_ctx(e.src)}{self._how(e)}")
        if len(shown) > limit:
            lines.append(f"  ... {len(shown) - limit} more (raise --limit)")
        return "\n".join(lines)

    def callees(self, name: str, limit: int) -> str:
        did, err = self._one(name)
        if err:
            return err
        es = sorted(self.out.get(did, []), key=lambda e: e.line)
        lines = [f"{self.short(did)} ({self.loc(did)}) calls {len(es)} project symbol(s)"]
        for e in es[:limit]:
            lines.append(f"  line {e.line}: {self.short(e.dst)}  {self.loc(e.dst)}{self._how(e)}")
        if len(es) > limit:
            lines.append(f"  ... {len(es) - limit} more")
        return "\n".join(lines)

    @staticmethod
    def _how(e) -> str:
        if e.kind == "dispatch":
            return "  (via protocol)"
        if e.kind == "references":
            return "  (passed as value)"
        if e.how == "name-match":
            return "  (guess: name match)"
        return ""

    def _reverse_walk(self, did: str, depth: int, kinds=None):
        kinds = kinds or (WALK_KINDS if self.follow_refs else CALL_KINDS)
        seen = {did: (0, None)}
        q = deque([did])
        while q:
            cur = q.popleft()
            dist = seen[cur][0]
            if dist >= depth:
                continue
            for e in self.inc.get(cur, []):
                if e.kind in kinds and e.src not in seen:
                    seen[e.src] = (dist + 1, e)
                    q.append(e.src)
            # a method's callers also reach it through the protocol method it implements
        return seen

    def impact(self, name: str, depth: int, limit: int) -> str:
        did, err = self._one(name)
        if err:
            return err
        seen = self._reverse_walk(did, depth)
        seen.pop(did)
        prod = {k: v for k, v in seen.items() if not is_test_file(self.defs[k].file)}
        tests = sorted(k for k in seen if self.defs[k].is_test and self.defs[k].kind != "class")
        routes = sorted(k for k in prod if self.defs[k].route)
        files = sorted({self.defs[k].file for k in prod})
        lines = [f"Impact of {self.short(did)} ({self.loc(did)}), up to {depth} levels:",
                 f"  {len(prod)} production function(s) in {len(files)} file(s); "
                 f"{len(routes)} route(s) or page(s); {len(tests)} test(s)"]
        if routes:
            lines.append("  Routes: " + "; ".join(f"{self.defs[r].route} ({self.loc(r)})" for r in routes))
        by_depth = sorted(prod.items(), key=lambda kv: (kv[1][0], self.defs[kv[0]].file))
        lines.append("  Affected (level, where, via):")
        for k, (dist, e) in by_depth[:limit]:
            via = self.short(e.dst) if e else ""
            lines.append(f"    {dist} {self.loc(k, e.line if e else None)}  {self.short(k)} -> {via}{self._how(e) if e else ''}")
        if len(by_depth) > limit:
            lines.append(f"    ... {len(by_depth) - limit} more (raise --limit)")
        if tests:
            lines += ["  Run: " + c for c in self._run_cmds(tests)]
        return "\n".join(lines)

    def tests_for(self, name: str, depth: int, limit: int) -> str:
        did, err = self._one(name)
        if err:
            return err
        seen = self._reverse_walk(did, depth)
        tests = sorted((v[0], k) for k, v in seen.items()
                       if self.defs[k].is_test and self.defs[k].kind != "class")
        files = sorted({self.defs[k].file for _, k in tests})
        lines = [f"{len(tests)} test(s) in {len(files)} file(s) reach {self.short(did)} within {depth} calls"]
        for dist, k in tests[:limit]:
            lines.append(f"  {dist} {self.loc(k)}  {self.short(k)}")
        if len(tests) > limit:
            lines.append(f"  ... {len(tests) - limit} more")
        if tests:
            lines += ["Run: " + c for c in self._run_cmds([k for _, k in tests])]
        return "\n".join(lines)

    def _run_cmds(self, test_ids: list[str]) -> list[str]:
        py = [t for t in test_ids if self.defs[t].file.endswith(".py")]
        js = [t for t in test_ids if not self.defs[t].file.endswith(".py")]
        out = [self._pytest_cmd(py)] if py else []
        if js:
            out.append(self._js_cmd(js))
        return out

    def _js_cmd(self, test_ids: list[str]) -> str:
        files = sorted({self.defs[t].file for t in test_ids})
        runner = None
        try:
            pkg = json.loads((Path(self.ix.root) / "package.json").read_text())
            deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
            runner = next((r for r in ("vitest", "jest", "mocha") if r in deps), None)
        except (OSError, ValueError):
            pass
        if runner == "vitest":
            return "npx vitest run " + " ".join(files)
        if runner in ("jest", "mocha"):
            return f"npx {runner} " + " ".join(files)
        return "test files: " + " ".join(files)

    def _pytest_cmd(self, test_ids: list[str]) -> str:
        files = sorted({self.defs[t].file for t in test_ids})
        if len(files) > 3 or len(test_ids) > 12:
            return "pytest " + " ".join(files)
        nodes = []
        for t in test_ids:
            d = self.defs[t]
            parts = [self.defs[p].name for p in self._ancestors(t) if self.defs[p].kind == "class"]
            nodes.append(f"{d.file}::" + "::".join([*parts, d.name]))
        return "pytest " + " ".join(nodes)

    def _ancestors(self, did: str) -> list[str]:
        out, cur = [], self.defs[did].parent
        while cur:
            out.insert(0, cur)
            cur = self.defs[cur].parent
        return out

    def trace(self, a: str, b: str, depth: int) -> str:
        src, err = self._one(a)
        if err:
            return err
        dst, err = self._one(b)
        if err:
            return err
        prev = {src: None}
        q = deque([(src, 0)])
        while q:
            cur, dist = q.popleft()
            if cur == dst:
                break
            if dist >= depth:
                continue
            for e in self.out.get(cur, []):
                if e.kind in WALK_KINDS and e.dst not in prev:
                    prev[e.dst] = e
                    q.append((e.dst, dist + 1))
        if dst not in prev:
            return f"No call path from {self.short(src)} to {self.short(dst)} within {depth} hops."
        chain, cur = [], dst
        while prev[cur] is not None:
            chain.insert(0, prev[cur])
            cur = prev[cur].src
        lines = [f"{len(chain)} hop(s) from {self.short(src)} to {self.short(dst)}:"]
        for e in chain:
            lines.append(f"  {self.short(e.src)} -> {self.short(e.dst)}  at {self.loc(e.src, e.line)}{self._how(e)}")
        return "\n".join(lines)

    def subclasses(self, name: str, limit: int) -> str:
        did, err = self._one(name)
        if err:
            return err
        kids: dict[str, list[str]] = {}
        for d in self.defs.values():
            for b in d.bases:
                kids.setdefault(b, []).append(d.id)
        out, todo = [], [(did, 0)]
        while todo:
            cur, lvl = todo.pop(0)
            for k in sorted(kids.get(cur, [])):
                out.append((lvl + 1, k))
                todo.append((k, lvl + 1))
        lines = [f"{len(out)} subclass(es) of {self.short(did)} ({self.loc(did)})"]
        lines += [f"  {'  ' * (lvl - 1)}{self.short(k)}  {self.loc(k)}" for lvl, k in out[:limit]]
        if self.defs[did].is_protocol:
            impl = sorted({e.dst.rsplit('.', 1)[0] for m in self.defs[did].methods
                           for e in self.out.get(f"{did}.{m}", []) if e.kind == "dispatch"})
            lines.append(f"Protocol: {len(impl)} structural implementer(s)")
            lines += [f"  {self.short(i)}  {self.loc(i)}" for i in impl[:limit]]
        return "\n".join(lines)
