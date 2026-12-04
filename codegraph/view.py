"""`codegraph view NAME`: a self-contained HTML call map.

The whole graph is embedded (compactly), so the page can re-focus on any
function without the CLI. The diagram shows callers to the left and callees to
the right of the focused function, a few levels out; the side panel lists the
tests that reach it and the pytest command to run them.
"""
from __future__ import annotations

import html
import json
from pathlib import Path

from .query import Graph


def _data(g: Graph, focus: str, root: Path) -> dict:
    ids = [d for d in g.defs if g.defs[d].kind != "module" or g.inc.get(d) or g.out.get(d)]
    pos = {d: i for i, d in enumerate(ids)}
    nodes = []
    for d in ids:
        x = g.defs[d]
        nodes.append([g.short(d), x.kind, x.file, x.line, x.signature, x.route or "",
                      1 if x.is_test else 0, x.module])
    edges = [[pos[e.src], pos[e.dst], e.kind, e.how, e.line]
             for e in g.ix.edges if e.src in pos and e.dst in pos]
    return {"root": str(root), "focus": pos[focus], "nodes": nodes, "edges": edges}


def render(g: Graph, focus: str, root: Path) -> str:
    data = json.dumps(_data(g, focus, root), separators=(",", ":")).replace("</", "<\\/")
    title = html.escape(f"codegraph: {g.short(focus)}")
    return PAGE.replace("__TITLE__", title).replace("__DATA__", data)


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root {
  --bg: #fbfbf9; --panel: #ffffff; --ink: #1d1d1b; --muted: #6b6b66; --line: #e4e3de;
  --node: #ffffff; --node-ink: #1d1d1b; --focus: #1f5fbf; --focus-ink: #ffffff;
  --route: #0f7b5f; --test: #8a5a00; --edge: #b9b8b1; --edge-hot: #1f5fbf; --guess: #c0392b;
  --chip: #f1f0ec;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #161615; --panel: #1e1e1c; --ink: #ecebe6; --muted: #9c9b95; --line: #33332f;
    --node: #23231f; --node-ink: #ecebe6; --focus: #5b8fe0; --focus-ink: #0d0d0c;
    --route: #4cc39f; --test: #e0b252; --edge: #4a4a45; --edge-hot: #7aa7ee; --guess: #e57366;
    --chip: #2a2a27;
  }
}
* { box-sizing: border-box; }
html, body { margin: 0; height: 100%; overflow: hidden; background: var(--bg); color: var(--ink);
  font: 13px/1.4 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; }
header { display: flex; gap: 14px; align-items: center; flex-wrap: wrap; padding: 10px 16px;
  border-bottom: 1px solid var(--line); background: var(--panel); }
header h1 { font-size: 14px; margin: 0; font-weight: 600; }
header label { color: var(--muted); display: flex; gap: 6px; align-items: center; }
input, select, button { font: inherit; color: var(--ink); background: var(--bg);
  border: 1px solid var(--line); border-radius: 6px; padding: 4px 8px; }
button { cursor: pointer; }
button:hover { border-color: var(--focus); }
#search { width: 280px; }
body { display: flex; flex-direction: column; }
main { flex: 1; min-height: 0; display: grid; grid-template-columns: 1fr clamp(260px, 30vw, 380px); }
#canvas { overflow: auto; position: relative; }
#side { border-left: 1px solid var(--line); background: var(--panel); overflow: auto; padding: 14px 16px; }
#side h2 { font-size: 13px; margin: 16px 0 6px; color: var(--muted); font-weight: 600;
  text-transform: uppercase; letter-spacing: .04em; }
#side h2:first-child { margin-top: 0; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
.sig { white-space: pre-wrap; word-break: break-word; background: var(--chip); padding: 6px 8px; border-radius: 6px; }
.row { padding: 3px 0; border-bottom: 1px solid var(--line); }
.row a, .link { color: var(--focus); text-decoration: none; cursor: pointer; }
.row a:hover, .link:hover { text-decoration: underline; }
.muted { color: var(--muted); }
.cmd { position: relative; }
.cmd button { position: absolute; top: 4px; right: 4px; padding: 1px 6px; font-size: 11px; }
details summary { cursor: pointer; padding: 3px 0; }
svg text { font: 12px ui-sans-serif, system-ui, sans-serif; fill: var(--node-ink); }
svg .node rect { fill: var(--node); stroke: var(--line); }
svg .node { cursor: pointer; }
svg .node:hover rect { stroke: var(--focus); }
svg .node.focus rect { fill: var(--focus); stroke: var(--focus); }
svg .node.focus text { fill: var(--focus-ink); font-weight: 600; }
svg .node.sel rect { stroke: var(--focus); stroke-width: 2; }
svg .node .sub { fill: var(--muted); font-size: 10.5px; }
svg .node.focus .sub { fill: var(--focus-ink); opacity: .8; }
svg .node.route rect { stroke: var(--route); }
svg .node.test rect { stroke: var(--test); stroke-dasharray: 3 2; }
svg .edge { fill: none; stroke: var(--edge); stroke-width: 1.2; }
svg .edge.dispatch { stroke-dasharray: 6 3; }
svg .edge.references { stroke-dasharray: 2 3; }
svg .edge.guess { stroke: var(--guess); }
svg .edge.hot { stroke: var(--edge-hot); stroke-width: 2; }
svg .colhead { fill: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .05em; }
svg .more rect { fill: none; stroke: var(--line); stroke-dasharray: 4 3; }
svg .more text { fill: var(--muted); }
.legend { display: flex; gap: 12px; color: var(--muted); font-size: 12px; flex-wrap: wrap; }
.legend span::before { content: ""; display: inline-block; width: 18px; height: 0; margin-right: 5px;
  vertical-align: middle; border-top: 2px solid var(--edge); }
.legend .l-dispatch::before { border-top-style: dashed; }
.legend .l-ref::before { border-top-style: dotted; }
.legend .l-guess::before { border-top-color: var(--guess); border-top-style: dotted; }
</style>
</head>
<body>
<header>
  <h1 id="title"></h1>
  <input id="search" list="names" placeholder="Focus on a function…" autocomplete="off">
  <datalist id="names"></datalist>
  <label>Callers <select id="up"></select></label>
  <label>Callees <select id="down"></select></label>
  <label><input type="checkbox" id="tests"> tests in diagram</label>
  <label><input type="checkbox" id="refs"> passed-as-value links</label>
  <button id="back" title="Previous focus">← Back</button>
  <div class="legend"><span>call</span><span class="l-dispatch">via Protocol</span>
    <span class="l-ref">passed as value</span><span class="l-guess">name guess</span></div>
</header>
<main>
  <div id="canvas"><svg id="svg"></svg></div>
  <aside id="side"></aside>
</main>
<script type="application/json" id="data">__DATA__</script>
<script>
const D = JSON.parse(document.getElementById("data").textContent);
const N = D.nodes.map((n, i) => ({i, name: n[0], kind: n[1], file: n[2], line: n[3], sig: n[4],
  route: n[5], test: !!n[6], module: n[7]}));
const E = D.edges.map(e => ({s: e[0], d: e[1], kind: e[2], how: e[3], line: e[4]}));
const inc = N.map(() => []), out = N.map(() => []);
for (const e of E) { out[e.s].push(e); inc[e.d].push(e); }
const isTestFile = f => /(^|\/)tests?\//.test(f) || /(^|\/)(test_[^/]*|[^/]*_test|conftest)\.py$/.test(f);

const $ = id => document.getElementById(id);
const state = {focus: D.focus, up: 2, down: 2, tests: false, refs: false, sel: null, hist: []};
for (const [id, def] of [["up", 2], ["down", 2]])
  for (let k = 0; k <= 6; k++) $(id).add(new Option(k, k, k === def, k === def));
const dl = $("names");
const byName = new Map();
for (const n of N) if (n.kind !== "module") {
  byName.set(n.name, n.i); const o = document.createElement("option"); o.value = n.name; dl.appendChild(o);
}

function kinds() { return state.refs ? ["calls", "dispatch", "constructs", "references"] : ["calls", "dispatch", "constructs"]; }
function walk(start, dir, depth, ks, skipTests) {
  const lvl = new Map([[start, 0]]); let frontier = [start];
  for (let d = 1; d <= depth && frontier.length; d++) {
    const next = [];
    for (const c of frontier) for (const e of (dir < 0 ? inc[c] : out[c])) {
      if (!ks.includes(e.kind)) continue;
      const o = dir < 0 ? e.s : e.d;
      if (lvl.has(o)) continue;
      if (skipTests && N[o].test) continue;
      lvl.set(o, d); next.push(o);
    }
    frontier = next;
  }
  return lvl;
}
const esc = s => String(s).replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const editorLink = n => "vscode://file" + (D.root.startsWith("/") ? "" : "/") + encodeURI(D.root.replace(/\\/g, "/") + "/" + n.file) + ":" + n.line;

const W = 230, H = 38, GAP = 10, COLGAP = 80, PAD = 24, CAP = 30;
function draw() {
  const ks = kinds(), f = state.focus;
  const back = walk(f, -1, state.up, ks, !state.tests), fwd = walk(f, 1, state.down, ks, true);
  const level = new Map();
  for (const [k, v] of back) level.set(k, -v);
  for (const [k, v] of fwd) if (!level.has(k)) level.set(k, v);
  const cols = new Map();
  for (const [k, v] of level) { if (!cols.has(v)) cols.set(v, []); cols.get(v).push(k); }
  const levels = [...cols.keys()].sort((a, b) => a - b);
  const posn = new Map(); let maxH = 0; const parts = [];
  levels.forEach((lv, ci) => {
    const ids = cols.get(lv).sort((a, b) => (N[a].file + N[a].line).localeCompare(N[b].file + N[b].line, undefined, {numeric: true}));
    const shown = ids.slice(0, CAP), x = PAD + ci * (W + COLGAP);
    const head = lv === 0 ? "focus" : lv < 0 ? `callers −${-lv}` : `callees +${lv}`;
    parts.push(`<text class="colhead" x="${x}" y="${PAD - 6}">${head} · ${ids.length}</text>`);
    shown.forEach((k, r) => posn.set(k, {x, y: PAD + 8 + r * (H + GAP)}));
    let y = PAD + 8 + shown.length * (H + GAP);
    if (ids.length > CAP) {
      parts.push(`<g class="more"><rect x="${x}" y="${y}" width="${W}" height="${H - 8}" rx="6"/>` +
        `<text x="${x + 10}" y="${y + 19}">+${ids.length - CAP} more (focus nearer to see them)</text></g>`);
      y += H;
    }
    maxH = Math.max(maxH, y);
  });
  const edgeSvg = [];
  for (const e of E) {
    if (!ks.includes(e.kind) || !posn.has(e.s) || !posn.has(e.d)) continue;
    const a = posn.get(e.s), b = posn.get(e.d);
    if (a.x === b.x) continue;  // calls within one column are listed in the side panel
    let d;
    if (b.x > a.x) { const x1 = a.x + W, y1 = a.y + H / 2, x2 = b.x, y2 = b.y + H / 2, m = (x1 + x2) / 2;
      d = `M${x1},${y1} C${m},${y1} ${m},${y2} ${x2},${y2}`; }
    else { const x1 = a.x, y1 = a.y + H / 2, x2 = b.x + W, y2 = b.y + H / 2, o = Math.max(40, Math.abs(y2 - y1) / 3);
      d = `M${x1},${y1} C${x1 - o},${y1} ${x2 + o},${y2} ${x2},${y2}`; }
    const cls = ["edge", e.kind, e.how === "name-match" ? "guess" : ""].join(" ");
    edgeSvg.push(`<path class="${cls}" data-s="${e.s}" data-d="${e.d}" d="${d}" marker-end="url(#arrow)"/>`);
  }
  const nodeSvg = [];
  for (const [k, p] of posn) {
    const n = N[k], cls = ["node", k === f ? "focus" : "", k === state.sel ? "sel" : "", n.route ? "route" : "", n.test ? "test" : ""].join(" ");
    const dot = n.name.lastIndexOf("."), fn = n.name.slice(dot + 1), owner = dot > 0 ? n.name.slice(0, dot) : "";
    const label = fn.length > 30 ? fn.slice(0, 29) + "…" : fn;
    const where = `${n.file.split("/").pop()}:${n.line}`;
    const room = 36 - where.length, o2 = owner.length > room ? owner.slice(0, Math.max(room - 1, 4)) + "…" : owner;
    const sub = n.route ? n.route : owner ? `${o2} · ${where}` : where;
    nodeSvg.push(`<g class="${cls}" data-i="${k}"><title>${esc(n.name)}\n${esc(n.file)}:${n.line}</title>` +
      `<rect x="${p.x}" y="${p.y}" width="${W}" height="${H}" rx="6"/>` +
      `<text x="${p.x + 10}" y="${p.y + 16}">${esc(label)}</text>` +
      `<text class="sub" x="${p.x + 10}" y="${p.y + 30}">${esc(sub.length > 38 ? "…" + sub.slice(-37) : sub)}</text></g>`);
  }
  const width = PAD * 2 + levels.length * (W + COLGAP) - COLGAP, height = maxH + PAD;
  const svg = $("svg");
  svg.setAttribute("width", width); svg.setAttribute("height", height);
  svg.innerHTML = `<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">` +
    `<path d="M0,0 L10,5 L0,10 z" fill="currentColor" style="color:var(--edge)"/></marker></defs>` +
    edgeSvg.join("") + parts.join("") + nodeSvg.join("");
  $("title").textContent = N[f].name;
  document.title = "codegraph: " + N[f].name;
  side();
  const fp = posn.get(f), cv = $("canvas");
  if (fp && !state.keepScroll) { cv.scrollLeft = Math.max(0, fp.x - cv.clientWidth / 2 + W / 2); cv.scrollTop = Math.max(0, fp.y - cv.clientHeight / 2); }
  state.keepScroll = false;
}

function pytestCmd(tests) {
  const files = [...new Set(tests.map(t => N[t].file))].sort();
  if (files.length > 3 || tests.length > 12) return "pytest " + files.join(" ");
  return "pytest " + tests.map(t => N[t].file + "::" + N[t].name.split(".").join("::")).join(" ");
}

function edgeRows(list, other, label) {
  if (!list.length) return "";
  return `<h2>${label} · ${list.length}</h2>` + list.slice(0, 60).map(e => {
    const o = N[other(e)], how = e.kind === "dispatch" ? " · via Protocol" : e.kind === "references" ? " · passed as value" : e.how === "name-match" ? " · name guess" : "";
    return `<div class="row"><a data-focus="${o.i}">${esc(o.name)}</a> <span class="muted">line ${e.line}${how}</span></div>`;
  }).join("") + (list.length > 60 ? `<div class="muted">… ${list.length - 60} more</div>` : "");
}

function side() {
  const k = state.sel ?? state.focus, n = N[k], ks = kinds();
  const reach = walk(k, -1, 6, ks, false);
  const tests = [...reach.keys()].filter(t => N[t].test && N[t].kind !== "class").sort((a, b) => (N[a].file + N[a].line).localeCompare(N[b].file + N[b].line, undefined, {numeric: true}));
  const byFile = new Map(); for (const t of tests) { if (!byFile.has(N[t].file)) byFile.set(N[t].file, []); byFile.get(N[t].file).push(t); }
  const cmd = tests.length ? pytestCmd(tests) : "";
  let h = `<h2>${k === state.focus ? "Focus" : "Selected"}</h2>` +
    `<div class="mono"><b>${esc(n.name)}</b></div>` +
    `<div class="muted">${esc(n.kind)}${n.route ? " · route " + esc(n.route) : ""}${n.test ? " · test" : ""}</div>` +
    `<div class="row"><a href="${editorLink(n)}">${esc(n.file)}:${n.line}</a> <span class="muted">(opens in VS Code)</span></div>` +
    (n.sig ? `<div class="sig mono">${esc(n.sig)}</div>` : "") +
    (k !== state.focus ? `<p><button data-focus="${k}">Focus on this</button></p>` : "");
  const callers = inc[k].filter(e => ks.includes(e.kind)).sort((a, b) => (N[a.s].test - N[b.s].test) || N[a.s].file.localeCompare(N[b.s].file) || a.line - b.line);
  h += edgeRows(callers.filter(e => !N[e.s].test), e => e.s, "Called by");
  h += edgeRows(callers.filter(e => N[e.s].test), e => e.s, "Called directly by tests");
  h += edgeRows(out[k].filter(e => ks.includes(e.kind)).sort((a, b) => a.line - b.line), e => e.d, "Calls");
  h += `<h2>Tests that reach it · ${tests.length} in ${byFile.size} file(s)</h2>`;
  if (tests.length) {
    h += `<div class="cmd"><div class="sig mono" id="cmd">${esc(cmd)}</div><button id="copy">Copy</button></div>`;
    for (const [file, ts] of byFile) h += `<details><summary class="mono">${esc(file)} <span class="muted">· ${ts.length}</span></summary>` +
      ts.map(t => `<div class="row mono"><a data-focus="${t}">${esc(N[t].name.split(".").pop())}</a> <span class="muted">${reach.get(t)} call(s) away</span></div>`).join("") + `</details>`;
  } else h += `<div class="muted">No test reaches it within 6 calls.</div>`;
  h += `<p class="muted">Static graph: calls through getattr, untyped parameters and monkeypatching are not seen.</p>`;
  $("side").innerHTML = h;
  const c = $("copy"); if (c) c.onclick = () => navigator.clipboard.writeText(cmd).then(() => { c.textContent = "Copied"; setTimeout(() => c.textContent = "Copy", 1200); });
}

function focusOn(k) { if (k === state.focus) return; state.hist.push(state.focus); state.focus = k; state.sel = null; draw(); }
document.addEventListener("click", ev => {
  const f = ev.target.closest("[data-focus]"); if (f) { ev.preventDefault(); focusOn(+f.dataset.focus); return; }
  const g = ev.target.closest(".node"); if (!g) return;
  const k = +g.dataset.i;
  if (ev.detail >= 2 || k === state.sel) focusOn(k); else { state.sel = k; state.keepScroll = true; draw(); }
});
$("svg").addEventListener("mouseover", ev => {
  const g = ev.target.closest(".node"); if (!g) return; const k = g.dataset.i;
  document.querySelectorAll(".edge").forEach(p => p.classList.toggle("hot", p.dataset.s === k || p.dataset.d === k));
});
$("svg").addEventListener("mouseleave", () => document.querySelectorAll(".edge.hot").forEach(p => p.classList.remove("hot")));
$("search").addEventListener("change", ev => { const k = byName.get(ev.target.value.trim()); if (k !== undefined) { focusOn(k); ev.target.value = ""; } });
$("up").onchange = ev => { state.up = +ev.target.value; draw(); };
$("down").onchange = ev => { state.down = +ev.target.value; draw(); };
$("tests").onchange = ev => { state.tests = ev.target.checked; draw(); };
$("refs").onchange = ev => { state.refs = ev.target.checked; draw(); };
$("back").onclick = () => { if (state.hist.length) { state.focus = state.hist.pop(); state.sel = null; draw(); } };
draw();
</script>
</body>
</html>
"""
