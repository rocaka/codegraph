# codegraph

A small, type-aware call graph for Python projects, built to give coding agents
short answers they can trust without re-checking with grep. Standard library
only; written from scratch (no Graphify code).

## Use

```bash
pip install git+https://github.com/rocaka/codegraph
cd PATH/TO/REPO
codegraph callers parse_date
codegraph trace OrderService.checkout _round_total
codegraph impact _round_total
codegraph tests-for PaymentClient.charge
codegraph view OrderService.checkout --open
```

Commands: `find`, `callers [--tests]`, `callees`, `impact [--depth] [--refs]`,
`tests-for [--depth] [--refs]`, `trace A B`, `subclasses`, `view`,
`agent-instructions`. Every answer starts with an exact total and says when
lines are hidden (`--limit`, default 25). Names can be bare (`parse_date`),
qualified (`Class.method`) or `path.py:Qual.name`. Use `--root DIR` to query
another folder.

### Which files are scanned

By default every `.py` file under the root, skipping hidden folders,
virtualenvs (any folder with `pyvenv.cfg`), `venv`, `env`, `build`, `dist`,
`site-packages`, `node_modules` and `migrations`. To narrow it, pass
`--paths src,tests` or add to `pyproject.toml`:

```toml
[tool.codegraph]
paths = ["src", "tests"]
```

Files under a `tests/` or `test/` folder, `test_*.py`, `*_test.py` and
`conftest.py` count as tests. The index lives in `.codegraph/` (which ignores
itself in git) and is rebuilt when a file is added, removed or changed, or the
settings change.

### Visual map

`codegraph view NAME` writes `.codegraph/view-NAME.html`, a single offline
page. It has callers on the left and callees on the right, with a depth
picker for each, plus the tests that reach the function and a copyable pytest
command. Calls through a Protocol, functions passed as values and name-only
guesses are drawn differently. Click a box to see its details, click it again
to focus on it, and search to jump to any function. File links open in VS Code.

### Using it with coding agents

Agents use the tool when the project tells them about it. Run
`codegraph agent-instructions` and paste the output into `CLAUDE.md` or
`AGENTS.md`.

## What it resolves

- Imports, relative imports, re-exports and `importlib.import_module("...")`.
- Nested functions as their own callers.
- `self.x.method()` and `param.method()` through annotations, constructor
  assignments and tuple-unpacked helper results.
- Calls on a `typing.Protocol` to every structural implementer.
- Test client calls (`client.post("/api/...")`) to route handlers, using the
  `APIRouter(prefix=...)` of the handler's module.
- Pydantic validators and properties when a model is built, including nested
  field models and `Model.model_validate(...)`.
- Functions passed as values (callbacks, graph nodes) as `references`. They are
  listed by `callers` and `trace`, but `impact` and `tests-for` walk only real
  calls unless you pass `--refs` (passing a function is not running it).

Edges record how they were resolved; the 14 name-only guesses are labelled
`(guess: name match)` in output.

## Not resolved

Calls through `getattr`, untyped parameters, recursion, framework callbacks
with no visible call, and monkeypatching. `tests-for` is a static
over-approximation: it lists every test that can reach the function.

## Results on a private FastAPI service (2026-12-04)

The test project has about 2,200 functions and classes and 950 tests, and uses
Protocols, pydantic and a LangGraph-style workflow.

| Check | codegraph | Graphify 0.9.126 | grep |
|---|---|---|---|
| Direct callers found (1,006 reference callers) | 99.4% | 93.0% | n/a |
| Callers outside the reference | 1 | 27 | n/a |
| A 4-hop call chain through a Protocol | found | not found | manual |
| Test files that run a function (590 functions, runtime key), default | 68.1% found, 55.4% precise | not tested | 15.8% found, 26.5% precise |
| Same, with `--refs` | 80.9% found, 43.8% precise | | |
| Answer size for the 8 graph questions | 232–1,534 chars | 2,000–19,000 chars (`affected`) | n/a |

The runtime key came from recording every project function each test calls,
in all threads, with `sys.monitoring`.

Agent token use (Explore subagents on Opus, one run each, every answer correct):

| Questions | Plain tools | codegraph | Change |
|---|---|---|---|
| 10 caller/trace questions | 412,094 | 393,403 | −4.5% |
| 4 "which tests to run" questions | 224,476 | 189,394 | −15.6% |
| All 14 | 636,570 | 582,797 | −8.4% |

About 38k tokens of each run is fixed agent overhead, so the saving on the
work itself is larger than these totals show.

## Tests

```bash
pytest
```
