"""codegraph CLI: build and query a Python call graph.

  codegraph [--root DIR] build
  codegraph find NAME
  codegraph callers NAME [--tests]
  codegraph callees NAME
  codegraph impact NAME [--depth N]
  codegraph tests-for NAME [--depth N]
  codegraph trace FROM TO
  codegraph subclasses NAME

The index lives in DIR/.codegraph/index.json and is rebuilt automatically
when any scanned .py file is newer than it.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import indexer
from .query import Graph


def _index_path(root: Path) -> Path:
    return root / ".codegraph" / "index.json"


def _stale(root: Path, idx: Path) -> bool:
    if not idx.exists():
        return True
    built = idx.stat().st_mtime
    return any(p.stat().st_mtime > built for p in indexer._iter_files(root))


def load(root: Path, force: bool = False) -> tuple[Graph, str]:
    idx = _index_path(root)
    note = ""
    if force or _stale(root, idx):
        t = time.time()
        ix = indexer.build(root, root / ".codegraph" / "files.json")
        idx.parent.mkdir(parents=True, exist_ok=True)
        idx.write_text(json.dumps(ix.to_json()))
        note = f"(index rebuilt: {len(ix.defs)} defs, {len(ix.edges)} edges, {time.time() - t:.1f}s)"
    else:
        ix = indexer.Index.from_json(json.loads(idx.read_text()))
    return Graph(ix), note


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="codegraph")
    ap.add_argument("--root", default=".")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--limit", type=int, default=25, help="max lines listed")
    sub = ap.add_subparsers(dest="cmd", required=True)
    _add = sub.add_parser
    sub.add_parser = lambda *x, **k: _add(*x, parents=[common], **k)
    sub.add_parser("build")
    for c in ("find", "callees", "subclasses"):
        sub.add_parser(c).add_argument("name")
    p = sub.add_parser("callers")
    p.add_argument("name")
    p.add_argument("--tests", action="store_true")
    for c in ("impact", "tests-for"):
        p = sub.add_parser(c)
        p.add_argument("name")
        p.add_argument("--depth", type=int, default=4 if c == "impact" else 6)
        p.add_argument("--refs", action="store_true",
                       help="also walk through functions passed as values (wider, less precise)")
    p = sub.add_parser("trace")
    p.add_argument("src")
    p.add_argument("dst")
    p.add_argument("--depth", type=int, default=8)
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    g, note = load(root, force=a.cmd == "build")
    g.follow_refs = getattr(a, "refs", False)
    if a.cmd == "build":
        print(note)
        return 0
    out = {
        "find": lambda: g.find(a.name, a.limit),
        "callers": lambda: g.callers(a.name, a.limit, a.tests),
        "callees": lambda: g.callees(a.name, a.limit),
        "impact": lambda: g.impact(a.name, a.depth, a.limit),
        "tests-for": lambda: g.tests_for(a.name, a.depth, a.limit),
        "trace": lambda: g.trace(a.src, a.dst, a.depth),
        "subclasses": lambda: g.subclasses(a.name, a.limit),
    }[a.cmd]()
    print(out)
    if note:
        print(note, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
