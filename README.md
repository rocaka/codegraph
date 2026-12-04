# codegraph

A small, type-aware call graph for Python and JavaScript / TypeScript / Vue
projects, built to give coding agents short answers they can trust without
re-checking with grep. Python support is standard library only; JS/Vue support
needs Node.js and ships its own copy of `@babel/parser` (MIT), so nothing is
installed into your project. Written from scratch (no Graphify code).

## Use

```bash
pip install git+https://github.com/rocaka/codegraph
cd PATH/TO/REPO
codegraph callers parse_date
codegraph trace OrderService.checkout _round_total
codegraph impact _round_total
codegraph tests-for PaymentClient.charge
codegraph map --open
```

Commands: `find`, `callers [--tests]`, `callees`, `impact [--depth] [--refs]`,
`tests-for [--depth] [--refs]`, `trace A B`, `subclasses`, `map`, `view`,
`serve`, `hooks`, `agent-instructions`. Every answer starts with an exact total and says when
lines are hidden (`--limit`, default 25). Names can be bare (`parse_date`),
qualified (`Class.method`, `useCartStore.checkout`) or `path:Qual.name`
(`app/svc.py:Cart.total`, `src/api/user:getUser`). Use `--root DIR` to query
another folder.

### Which files are scanned

By default every `.py`, `.js`, `.mjs`, `.cjs`, `.jsx`, `.ts`, `.tsx` and `.vue`
file under the root (not `.d.ts` or `.min.js`), skipping hidden folders,
virtualenvs (any folder with `pyvenv.cfg`), `venv`, `env`, `build`, `dist`,
`coverage`, `site-packages`, `node_modules` and `migrations`. To narrow it, pass
`--paths src,tests` or add to `pyproject.toml`:

```toml
[tool.codegraph]
paths = ["src", "tests"]
```

Files under a `tests/`, `test/` or `__tests__/` folder, `test_*.py`,
`*_test.py`, `conftest.py` and `*.test.*` / `*.spec.*` count as tests. In JS,
each `test()`/`it()` callback is a test; a test file without them (a plain
script of asserts) is one test as a whole. The index lives in `.codegraph/` (which ignores
itself in git) and is rebuilt when a file is added, removed or changed, or the
settings change.

### Visual map

`codegraph map --open` writes `.codegraph/map.html`, a single offline page
(no CDN, no server) with three modes:

- **Map:** every module as a force-directed web, grouped and coloured by
  package, with link thickness showing how many calls cross between modules.
  Scroll to zoom: past a threshold, modules open up into their functions. Drag
  to pan, or use the minimap. Hover to light up callers and callees; click to
  select, double-click to open the focus view.
- **Colour by:** package, **blast radius** (production functions that can
  reach it within 4 calls), **test reach** (tests that reach it within 6
  calls), or **untested code** (functions no test reaches, with a red arc
  showing each module's untested share). The side panel opens with the
  riskiest untested functions and the most depended-on ones.
- **Focus:** callers on the left and callees on the right, with a depth picker
  for each. Boxes glide to their new places when you refocus.
- **Path:** pick two functions (or use "Path from here" / "Path to here") and
  the shortest call chain is drawn on the map as an animated line, including
  hops through a Protocol, with each hop's file and line in the side panel.

**Effects** (`e` toggles; off by default if your system asks for reduced motion):

- **Night theme** (`t` cycles light / dark / night; the live map starts in
  night): glowing nodes on a starfield, brighter the more callers they have.
- **Calls flow:** particles travel along every link from caller to callee;
  hover a module or function to see only its flows.
- **Smooth zoom:** modules gradually open into their functions as you zoom.
- **Ripples:** "Impact ripple" and "Test ripple" (side panel) send a wave out
  from a function one call level at a time, lighting each caller or test as
  it is reached. `codegraph impact` and `tests-for` trigger it on the live map.
- **Path comet:** a traced path is run by a comet that flares at each
  Protocol hop.
- **Untested embers:** in "Untested code" colouring, untested functions
  smoulder.

`codegraph view NAME` writes the same page opened on one function's focus
view. Keys: `/` search, `1` `2` `3` modes, `t` light/dark, `+` `-` `0` zoom,
`Esc` clear. File links open in VS Code. The data is embedded, so on a project
of about 2,200 functions the page is about 700 KB.

### Live map: watch the agent work

```bash
codegraph serve --open     # live map on http://127.0.0.1:8770/
codegraph hooks            # once per repo: tells Claude Code to report its tool calls
```

While `serve` runs, the map updates as things happen:

- A **Claude cursor** glides to each file and function the agent reads,
  leaving a fading trail; edited functions blink; reads, edits and queries
  send out pulses.
- Every `codegraph` query lights up its answer: callers, callees, the tests
  `tests-for` found, or the path from `trace`, drawn and framed on the map.
- An **activity feed** lists the last steps; click one to jump there. The
  camera follows the agent until you pan (press `f` or "Follow" to resume).
- After an edit, the index rebuilds and the page reloads in place, keeping its
  zoom and layout.
- The cursor is a comet with a tail; edits throw sparks.
- **Session replay:** the timeline at the bottom has a tick for every step
  (blue reads, orange edits, white queries). Drag to scrub, ▶ to play the
  session back as a time-lapse at 1×, 3× or 8×, "● Live" to return. The
  server keeps the last 500 events, so a reloaded page still has them.

`codegraph hooks` adds a PostToolUse hook to `.claude/settings.local.json`
(personal, not committed); `codegraph hooks --remove` takes it out. The hook
prints nothing, so it adds **no tokens** to the agent's context, and it takes
about 70 ms per tool call. It does nothing when no server is running. The
server listens on 127.0.0.1 only and accepts events only with a custom header,
so other websites can't post to it.

### Using it with coding agents

Agents use the tool when the project tells them about it. Run
`codegraph agent-instructions` and paste the output into `CLAUDE.md` or
`AGENTS.md`.

## What it resolves

Python:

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

JavaScript, TypeScript and Vue:

- ES imports, `export * from` and `export {a as b} from` chains, `index.js`
  folders, and path aliases from `vite.config`, `jsconfig.json` or
  `tsconfig.json` (`@/` defaults to `src/`).
- Vue single-file components: `<script setup>` and Options API members
  (`methods`, `computed`, `this.x()`), calls and computed values used in the
  template, and child components rendered there. A child is found through its
  import, `components: {...}`, `app.component(...)` or, as auto-import plugins
  do, a unique `.vue` file with that name.
- Pinia stores (options and setup style), composables and factories:
  `const store = useCart()` then `store.checkout()`, or `const { tick } = useClock()`,
  resolve to the function defined inside. A function's return value is tracked
  (`return new Repo()`, `return store`).
- Classes: `new X()`, `this.method()`, `extends`, and JSDoc
  `@param {Type} name` / `@returns {Type}`.
- Router entries (`{path, component}`, nested `children`) mark the page
  component with `PAGE /path`; `impact` lists the pages a change reaches.
- HTTP calls (`axios.get`, `request.post`, `fetch`, `{url, method}`) are
  recorded on the calling function, e.g. `GET /api/v2/users/{}`.
- JSX components in `.jsx`/`.tsx`.

Edges record how they were resolved; name-only guesses are labelled
`(guess: name match)` in output.

## Not resolved

Python: calls through `getattr`, untyped parameters, recursion, framework
callbacks with no visible call, and monkeypatching. JavaScript: calls on
untyped parameters (unless a project method with that name is unique),
computed property names (`obj[key]()`), event-bus `emit`/`on` pairs,
components from UI libraries, and test mocks. TypeScript types are not
used yet beyond JSDoc-style names. `tests-for` is a static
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

## Results on a private Vue 3 frontend (2026-12-04)

About 31k lines: 69 `.vue` single-file components and 252 JavaScript files,
using Pinia setup stores, composables, vue-router and axios.

| Check | Result |
|---|---|
| Index build (321 files, cold / cached scan) | 0.8 s / 0.2 s |
| Definitions and edges | 1,617 and 2,899 |
| Calls on project symbols that resolve (built-in methods like `.map` excluded) | 99.6% (5,044 of 5,065) |
| Template component tags resolved | all project components; only UI-library tags (`van-*`) left |

Test selection on this project has not yet been checked against a runtime key
the way the Python numbers above were.

## Tests

```bash
pytest
```
