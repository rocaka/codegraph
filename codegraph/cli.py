"""codegraph CLI: build and query a call graph (Python, JavaScript, TypeScript, Vue).

  codegraph [--root DIR] build
  codegraph find NAME
  codegraph callers NAME [--tests]
  codegraph callees NAME
  codegraph impact NAME [--depth N]
  codegraph tests-for NAME [--depth N]
  codegraph trace FROM TO
  codegraph subclasses NAME
  codegraph map [--open]
  codegraph view NAME [--open]
  codegraph agent-instructions
  codegraph serve [--open]      live map
  codegraph hooks [--remove]    add the live-map hook for Claude Code

The index lives in DIR/.codegraph/index.json and is rebuilt automatically
when any scanned source file is newer than it.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import indexer, live, view
from .query import Graph


def _index_path(root: Path) -> Path:
    return root / ".codegraph" / "index.json"


def _paths(root: Path, cli_paths: str | None) -> list[str] | None:
    if cli_paths:
        return [x.strip() for x in cli_paths.split(",") if x.strip()]
    return indexer.configured_paths(root)


def _stale(root: Path, idx: Path, paths: list[str] | None, files: list[Path]) -> bool:
    if not idx.exists():
        return True
    built = idx.stat().st_mtime
    if any(p.stat().st_mtime > built for p in files):
        return True
    meta = idx.with_name("meta.json")
    if not meta.exists():
        return True
    m = json.loads(meta.read_text())
    return (m.get("version") != indexer.INDEX_VERSION or m.get("paths") != paths
            or m.get("files") != [p.relative_to(root).as_posix() for p in files])


def load(root: Path, force: bool = False, cli_paths: str | None = None) -> tuple[Graph, str]:
    idx = _index_path(root)
    paths = _paths(root, cli_paths)
    files = list(indexer._iter_files(root, paths))
    note = ""
    if force or _stale(root, idx, paths, files):
        t = time.time()
        ix = indexer.build(root, root / ".codegraph" / "files.json", paths)
        idx.parent.mkdir(parents=True, exist_ok=True)
        idx.write_text(json.dumps(ix.to_json()))
        idx.with_name("meta.json").write_text(json.dumps({
            "version": indexer.INDEX_VERSION, "paths": paths,
            "files": [p.relative_to(root).as_posix() for p in files]}))
        gi = idx.parent / ".gitignore"
        if not gi.exists():
            gi.write_text("*\n")
        note = (f"(index rebuilt: {len(files)} files, {len(ix.defs)} defs, {len(ix.edges)} edges, "
                f"{time.time() - t:.1f}s)")
        for n in ix.notes:
            note += "\n" + n
        if not files:
            note += "\nNo source files found. Pass --paths or set [tool.codegraph] paths in pyproject.toml."
    else:
        ix = indexer.Index.from_json(json.loads(idx.read_text()))
    return Graph(ix), note


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="codegraph")
    ap.add_argument("--root", default=".")
    ap.add_argument("--paths", help="comma-separated folders/files to scan (default: "
                    "[tool.codegraph] paths in pyproject.toml, else the whole root)")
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
    p = sub.add_parser("map", help="write the interactive project map (HTML)")
    p.add_argument("--out", help="output file (default .codegraph/map.html)")
    p.add_argument("--open", action="store_true", help="open it in the browser")
    p = sub.add_parser("view", help="write the HTML page focused on one function")
    p.add_argument("name")
    p.add_argument("--out", help="output file (default .codegraph/view-NAME.html)")
    p.add_argument("--open", action="store_true", help="open it in the browser")
    sub.add_parser("agent-instructions", help="print a CLAUDE.md / AGENTS.md snippet")
    p = sub.add_parser("serve", help="serve the live map; shows queries and agent activity as they happen")
    p.add_argument("--port", type=int, default=8770)
    p.add_argument("--open", action="store_true", help="open it in the browser")
    sub.add_parser("hook", help="Claude Code PostToolUse hook (reads the tool call on stdin)")
    p = sub.add_parser("hooks", help="add the live-map hook to .claude/settings.local.json")
    p.add_argument("--remove", action="store_true")
    p = sub.add_parser("trace")
    p.add_argument("src")
    p.add_argument("dst")
    p.add_argument("--depth", type=int, default=8)
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    if a.cmd == "agent-instructions":
        print(AGENT_SNIPPET)
        return 0
    if a.cmd == "hook":
        return live.run_hook()
    if a.cmd == "hooks":
        print(live.install_hooks(root, remove=a.remove))
        return 0
    if a.cmd == "serve":
        idx, paths = _index_path(root), _paths(root, a.paths)
        return live.serve(
            root, a.port,
            load=lambda: load(root, cli_paths=a.paths)[0],
            render=lambda g: view.render(g, None, root, "map", live=True),
            changed=lambda: _stale(root, idx, paths, list(indexer._iter_files(root, paths))),
            open_browser=a.open)
    g, note = load(root, force=a.cmd == "build", cli_paths=a.paths)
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
        "view": lambda: _view(g, root, a),
        "map": lambda: _view(g, root, a),
    }[a.cmd]()
    print(out)
    if note:
        print(note, file=sys.stderr)
    _announce(g, root, a)
    return 0


def _announce(g: Graph, root: Path, a) -> None:
    """Tell a running `codegraph serve` what was just asked (no-op otherwise)."""
    if a.cmd in ("build", "map", "view") or not (root / ".codegraph" / "serve.json").exists():
        return
    names = [getattr(a, k) for k in ("name", "src", "dst") if getattr(a, k, None)]
    targets = []
    for n in names:
        hits = g.resolve(n)
        targets.append(g.short(hits[0]) if len(hits) == 1 else None)
    live.post(root, {"type": "query", "cmd": a.cmd, "args": names, "targets": targets,
                     "depth": getattr(a, "depth", None), "refs": getattr(a, "refs", False)})


def _view(g: Graph, root: Path, a) -> str:
    did = None
    if a.cmd == "view":
        did, err = g._one(a.name)
        if err:
            return err
        default = root / ".codegraph" / f"view-{g.defs[did].name}.html"
    else:
        default = root / ".codegraph" / "map.html"
    out = Path(a.out) if a.out else default
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(view.render(g, did, root, "focus" if did else "map"), encoding="utf-8")
    if a.open:
        import webbrowser
        webbrowser.open(out.resolve().as_uri())
    return f"Wrote {out}"


AGENT_SNIPPET = """\
## Code navigation (codegraph)

This repo has `codegraph`, a call graph of the code (Python, JavaScript,
TypeScript, Vue). Prefer it to grep when the question is about who calls what:

- `codegraph callers NAME [--tests]`: direct callers, with exact totals.
- `codegraph trace FROM TO`: the call path between two functions, including
  calls through Protocols.
- `codegraph impact NAME`: what a change to NAME can affect (functions, API
  routes, pages, tests).
- `codegraph tests-for NAME`: the tests that can reach NAME, plus a command to
  run them. Run these after changing NAME instead of guessing.

NAME can be `func`, `Class.method`, `useStore.action`, a Vue component name, or
`path:Qual.name`. Answers list exact totals; `--limit N` shows more lines. The
graph is static: calls through getattr, untyped parameters, `obj[key]()`,
event buses and monkeypatching are not seen, so confirm in the source before
deleting or renaming anything."""


if __name__ == "__main__":
    sys.exit(main())
