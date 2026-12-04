# codegraph

A small, type-aware call graph for Python projects, built to give coding agents
short answers they can trust without re-checking with grep. Standard library
only; written from scratch (no Graphify code).

## Use

```bash
pip install -e .
codegraph --root PATH/TO/REPO build
codegraph --root PATH/TO/REPO callers parse_date
codegraph --root PATH/TO/REPO trace OrderService.checkout _round_total
codegraph --root PATH/TO/REPO impact _round_total
codegraph --root PATH/TO/REPO tests-for PaymentClient.charge
```

Commands: `find`, `callers [--tests]`, `callees`, `impact [--depth]`,
`tests-for [--depth] [--refs]`, `trace A B`, `subclasses`. Every answer starts with an
exact total and says when lines are hidden (`--limit`, default 25). Names can
be bare (`parse_date`), qualified (`Class.method`) or `path.py:Qual.name`.
The index is stored in `REPO/.codegraph/` and rebuilt when any `.py` file under
`src/`, `tests/` or `scripts/` is newer.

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
