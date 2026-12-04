"""`codegraph map` and `codegraph view NAME`: one self-contained HTML page.

The whole graph is embedded (compactly) with a few per-function metrics, so
the page works offline and can move anywhere in the project:

- Map: every module as a force-directed web, grouped by package, with heat
  overlays (blast radius, test reach, untested code) and zoom down to single
  functions.
- Focus: callers to the left and callees to the right of one function.
- Path: the call chain between two functions, animated on the map.
"""
from __future__ import annotations

import html
import json
from collections import deque
from importlib import resources
from pathlib import Path

from .indexer import is_test_file
from .query import CALL_KINDS, Graph

BLAST_DEPTH = 4
TEST_DEPTH = 6


def _metrics(g: Graph, ids: list[str]) -> dict[str, tuple[int, int, int]]:
    """Per definition: (blast radius, tests that reach it, direct callers).

    Blast radius counts production functions that can reach it within 4 calls;
    tests counts test functions within 6 calls (the CLI's defaults)."""
    rev: dict[str, list[str]] = {}
    for e in g.ix.edges:
        if e.kind in CALL_KINDS:
            rev.setdefault(e.dst, []).append(e.src)
    prod = {d: not is_test_file(x.file) and x.kind != "module" for d, x in g.defs.items()}
    test = {d: x.is_test and x.kind != "class" for d, x in g.defs.items()}
    out = {}
    for did in ids:
        seen = {did: 0}
        q = deque([did])
        blast = tests = 0
        while q:
            cur = q.popleft()
            dist = seen[cur]
            if dist >= TEST_DEPTH:
                continue
            for src in rev.get(cur, ()):
                if src in seen:
                    continue
                seen[src] = dist + 1
                q.append(src)
                if test[src]:
                    tests += 1
                elif prod[src] and dist + 1 <= BLAST_DEPTH:
                    blast += 1
        callers = len({s for s in rev.get(did, ())})
        out[did] = (blast, tests, callers)
    return out


def _data(g: Graph, focus: str | None, root: Path, mode: str, live: bool = False) -> dict:
    ids = [d for d in g.defs if g.defs[d].kind != "module" or g.inc.get(d) or g.out.get(d)]
    pos = {d: i for i, d in enumerate(ids)}
    met = _metrics(g, ids)
    nodes = []
    for d in ids:
        x = g.defs[d]
        nodes.append([g.short(d), x.kind, x.file, x.line, x.signature, x.route or "",
                      1 if x.is_test else 0, x.module, *met[d], x.end, "; ".join(x.http)])
    edges = [[pos[e.src], pos[e.dst], e.kind, e.how, e.line]
             for e in g.ix.edges if e.src in pos and e.dst in pos]
    return {"root": str(root), "project": root.name, "mode": mode, "live": live,
            "focus": pos[focus] if focus else None, "nodes": nodes, "edges": edges,
            "depths": {"blast": BLAST_DEPTH, "tests": TEST_DEPTH}}


def render(g: Graph, focus: str | None, root: Path, mode: str = "focus", live: bool = False) -> str:
    data = json.dumps(_data(g, focus, root, mode, live), separators=(",", ":")).replace("</", "<\\/")
    title = html.escape(f"codegraph: {g.short(focus) if focus else root.name}")
    page = resources.files("codegraph").joinpath("view.html").read_text(encoding="utf-8")
    return page.replace("__TITLE__", title).replace("__DATA__", data)
