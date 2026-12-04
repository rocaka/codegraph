'use strict';
// codegraph JS/TS/Vue scanner.
//
// Reads {"root": ..., "files": [rel, ...]} on stdin and writes, for every file,
// the facts the Python side needs to link a call graph: definitions, imports,
// exports, calls (as small expression trees), values passed around, component
// tags used in templates, routes and HTTP calls. It resolves nothing across
// files; codegraph/jsindex.py does that.
//
// Expression trees ("x" below) are JSON arrays:
//   ["n", name]        a name           ["this"]          `this`
//   ["m", x, prop]     x.prop           ["call", x]       result of calling x
//   ["new", x]         new x(...)       ["imp", source]   import('source')
const fs = require('fs');
const path = require('path');
const parser = require('./babel-parser.cjs');

const TEST_CALLS = new Set(['test', 'it', 'describe', 'suite', 'context', 'specify']);
const SUITE_CALLS = new Set(['describe', 'suite', 'context']);
const WRAPPERS = new Set(['computed', 'useCallback', 'useMemo', 'debounce', 'throttle', 'memoize',
  'defineAsyncComponent', 'markRaw', 'readonly', 'useDebounceFn', 'useThrottleFn', 'once']);
const HTTP_VERBS = new Set(['get', 'post', 'put', 'delete', 'patch', 'head', 'request']);
const VUE_BUILTIN_TAGS = new Set(['template', 'slot', 'component', 'transition', 'transition-group',
  'keep-alive', 'teleport', 'suspense', 'router-view', 'router-link', 'RouterView', 'RouterLink',
  'Transition', 'TransitionGroup', 'KeepAlive', 'Teleport', 'Suspense', 'Component', 'Slot']);
const OPTION_GROUPS = new Set(['methods', 'computed', 'watch', 'actions', 'getters']);

function lineAt(src, idx) {
  let n = 1;
  for (let i = 0; i < idx; i++) if (src.charCodeAt(i) === 10) n++;
  return n;
}

function plugins(lang) {
  if (lang === 'ts') return ['typescript', 'decorators-legacy'];
  if (lang === 'tsx') return ['typescript', 'jsx', 'decorators-legacy'];
  return ['jsx', 'decorators-legacy'];
}

function langOf(rel, attrs) {
  const m = /\blang\s*=\s*["']?(\w+)/.exec(attrs || '');
  if (m) return m[1] === 'tsx' ? 'tsx' : m[1] === 'ts' ? 'ts' : m[1] === 'jsx' ? 'js' : 'js';
  if (/\.(ts|mts|cts)$/.test(rel)) return 'ts';
  if (/\.tsx$/.test(rel)) return 'tsx';
  return 'js';
}

// ------------------------------------------------------------------ SFC split

function splitSfc(src) {
  const blocks = [];
  const open = /<(template|script|style)(\s[^>]*)?>/gi;
  let i = 0;
  for (;;) {
    open.lastIndex = i;
    const m = open.exec(src);
    if (!m) break;
    const tag = m[1].toLowerCase(), start = m.index + m[0].length;
    if (m[0].endsWith('/>')) { i = start; continue; }
    let end = -1;
    if (tag === 'template') {
      const t = /<template(\s[^>]*)?>|<\/template\s*>/gi;
      t.lastIndex = start;
      let depth = 1, mm;
      while ((mm = t.exec(src))) {
        if (mm[0][1] === '/') { if (--depth === 0) { end = mm.index; i = t.lastIndex; break; } }
        else if (!mm[0].endsWith('/>')) depth++;
      }
    } else {
      const close = src.toLowerCase().indexOf('</' + tag, start);
      if (close >= 0) { end = close; i = src.indexOf('>', close) + 1 || src.length; }
    }
    if (end < 0) break;
    blocks.push({tag, attrs: m[2] || '', content: src.slice(start, end), start, line: lineAt(src, start)});
  }
  return blocks;
}

// ------------------------------------------------------------------ helpers

function propName(p) {
  const k = p.key;
  if (!k) return null;
  if (p.computed && k.type !== 'StringLiteral') return null;
  if (k.type === 'Identifier') return k.name;
  if (k.type === 'StringLiteral') return k.value;
  if (k.type === 'NumericLiteral') return String(k.value);
  if (k.type === 'PrivateName') return '#' + k.id.name;
  return null;
}

const isFn = n => n && (n.type === 'FunctionExpression' || n.type === 'ArrowFunctionExpression' ||
  n.type === 'FunctionDeclaration' || n.type === 'ObjectMethod' || n.type === 'ClassMethod' ||
  n.type === 'ClassPrivateMethod');

function unwrap(n) {
  while (n && (n.type === 'TSAsExpression' || n.type === 'TSSatisfiesExpression' || n.type === 'TSNonNullExpression' ||
    n.type === 'ParenthesizedExpression' || n.type === 'TypeCastExpression' || n.type === 'AwaitExpression' ||
    n.type === 'TSTypeAssertion')) n = n.expression || n.argument;
  return n;
}

// expression -> tree (see header); null when it is not a plain chain
function expr(n) {
  n = unwrap(n);
  if (!n) return null;
  switch (n.type) {
    case 'Identifier': return ['n', n.name];
    case 'ThisExpression': return ['this'];
    case 'MemberExpression': case 'OptionalMemberExpression': {
      const o = expr(n.object);
      if (!o) return null;
      if (!n.computed) return n.property.type === 'Identifier' ? ['m', o, n.property.name] :
        n.property.type === 'PrivateName' ? ['m', o, '#' + n.property.id.name] : null;
      if (n.property.type === 'StringLiteral') return ['m', o, n.property.value];
      return null;
    }
    case 'CallExpression': case 'OptionalCallExpression': {
      if (n.callee.type === 'Import') {
        const a = n.arguments[0];
        return a && a.type === 'StringLiteral' ? ['imp', a.value] : null;
      }
      const c = expr(n.callee);
      return c ? ['call', c] : null;
    }
    case 'NewExpression': { const c = expr(n.callee); return c ? ['new', c] : null; }
    default: return null;
  }
}

function params(fn) {
  return (fn.params || []).map(p => {
    if (p.type === 'TSParameterProperty') p = p.parameter;
    if (p.type === 'Identifier') return p.name;
    if (p.type === 'AssignmentPattern' && p.left.type === 'Identifier') return p.left.name + '=';
    if (p.type === 'RestElement' && p.argument.type === 'Identifier') return '...' + p.argument.name;
    if (p.type === 'ObjectPattern') return '{' + p.properties.map(q => q.type === 'RestElement' ? '...' : (propName(q) || '?')).join(', ') + '}';
    if (p.type === 'ArrayPattern') return '[...]';
    return '?';
  });
}

// "@param {Type} name" and "@returns {Type}" from a JSDoc block
function jsdoc(node) {
  const out = {params: {}, returns: null};
  const cs = node && node.leadingComments;
  if (!cs) return out;
  const c = cs[cs.length - 1];
  if (c.type !== 'CommentBlock' || !c.value.startsWith('*')) return out;
  const simple = t => { const m = /^\s*([A-Za-z_$][\w$.]*)\s*(\|\s*(null|undefined))?\s*$/.exec(t); return m ? m[1] : null; };
  for (const m of c.value.matchAll(/@(?:param|arg|argument)\s+\{([^}]*)\}\s+\[?([A-Za-z_$][\w$]*)/g)) {
    const t = simple(m[1]); if (t) out.params[m[2]] = t;
  }
  const r = /@returns?\s+\{([^}]*)\}/.exec(c.value);
  if (r) out.returns = simple(r[1]);
  return out;
}

function tplUrl(n, consts) {
  n = unwrap(n);
  if (!n) return null;
  if (n.type === 'StringLiteral') return n.value;
  if (n.type === 'Identifier') return consts[n.name] !== undefined ? consts[n.name] : null;
  if (n.type === 'TemplateLiteral') {
    let s = '';
    n.quasis.forEach((q, i) => {
      s += q.value.cooked != null ? q.value.cooked : q.value.raw;
      const e = n.expressions[i];
      if (e) s += (e.type === 'Identifier' && typeof consts[e.name] === 'string') ? consts[e.name] : '{}';
    });
    return s;
  }
  if (n.type === 'BinaryExpression' && n.operator === '+') {
    const a = tplUrl(n.left, consts), b = tplUrl(n.right, consts);
    return (a ?? '{}') + (b ?? '{}');
  }
  return null;
}

const looksUrl = u => typeof u === 'string' && /^(\/|https?:\/\/|\{\}\/)/.test(u) && !/\s/.test(u);

// ------------------------------------------------------------------ scanner

function scanFile(rel, src, isTest) {
  const R = {defs: [], imports: {}, exports: {}, reexports: [], stars: [], calls: [], refs: [],
    vars: {}, http: [], tags: [], routes: [], registers: [], component: null, testEntry: false, errors: 0};
  const consts = {};
  const quals = new Set();
  const byQual = new Map();
  const routeStack = [];
  let lineBase = 0;            // added to template-relative lines

  function def(name, kind, node, parent, extra) {
    let qual = parent ? parent + '.' + name : name;
    if (quals.has(qual)) qual = qual + '~' + node.loc.start.line;
    quals.add(qual);
    const d = Object.assign({qual, name, kind, line: node.loc.start.line, end: node.loc.end.line,
      parent: parent || null, lex: true}, extra || {});
    R.defs.push(d);
    byQual.set(qual, d);
    return d;
  }

  function setVar(scope, name, x) {
    if (!x) return;
    (R.vars[scope || '<module>'] ||= {})[name] = x;
  }

  function fnSig(name, fn) {
    const s = (fn.async ? 'async ' : '') + name + '(' + params(fn).join(', ') + ')';
    return s.length > 120 ? s.slice(0, 117) + '...' : s;
  }

  // a function-valued thing becomes a definition; its body is scanned with it as owner
  function defineFn(name, fn, owner, kind, extra) {
    const d = def(name, kind || 'function', fn, owner === '<module>' ? null : owner,
      Object.assign({sig: fnSig(name, fn)}, extra || {}));
    const doc = jsdoc(fn._docFrom || fn);
    for (const [p, t] of Object.entries(doc.params)) setVar(d.qual, p, ['inst', ['n', t]]);
    if (doc.returns) d.returns = ['inst', ['n', doc.returns]];
    for (const p of fn.params || []) visit(p, d.qual);
    visitBody(fn, d.qual);
    return d;
  }

  function visitBody(fn, owner) {
    const b = fn.body;
    if (!b) return;
    if (b.type === 'BlockStatement') for (const s of b.body) visit(s, owner);
    else returned(b, owner);
  }

  // what a function returns: an object of methods becomes its members (factories,
  // composables); a plain value (`return store`, `return new X()`) its return type
  function returned(arg, owner) {
    const a = unwrap(arg);
    const d = byQual.get(owner);
    if (a && d && a.type === 'ObjectExpression' && hasMethods(a)) { objectMembers(a, owner, false); return; }
    if (a && d && !d.returns && !isFn(a)) {
      const t = typeOf(a);
      if (t && t[0] !== 'imp') d.returns = t;
    }
    if (a && (a.type === 'Identifier' || a.type === 'MemberExpression')) valueRef(a, owner);
    visit(arg, owner);
  }

  function defineClass(name, node, owner) {
    const d = def(name, 'class', node, owner === '<module>' ? null : owner,
      {sig: 'class ' + name, bases: node.superClass ? [expr(node.superClass)].filter(Boolean) : []});
    if (node.superClass) visit(node.superClass, owner);
    for (const m of node.body.body) {
      const mn = propName(m) || (m.key && m.key.type === 'Identifier' ? m.key.name : null);
      if (!mn) continue;
      if (m.type === 'ClassMethod' || m.type === 'ClassPrivateMethod') {
        defineFn(m.kind === 'constructor' ? 'constructor' : mn, m, d.qual, 'method', {lex: false});
      } else if ((m.type === 'ClassProperty' || m.type === 'ClassPrivateProperty') && isFn(m.value)) {
        m.value._docFrom = m;
        defineFn(mn, m.value, d.qual, 'method', {lex: false});
      } else if (m.value) visit(m.value, d.qual);
    }
    return d;
  }

  // an object literal of methods: `export const api = { get() {} }`, Options API, stores
  function defineObject(name, obj, owner, kind) {
    const d = def(name, kind || 'object', obj, owner === '<module>' ? null : owner, {sig: name + ' = {...}'});
    objectMembers(obj, d.qual);
    return d;
  }

  function objectMembers(obj, qual, lexical, computed) {
    for (const p of obj.properties) {
      if (p.type === 'SpreadElement') { visit(p.argument, qual); continue; }
      const pn = propName(p);
      const ex = {lex: !!lexical, computed: !!computed || p.kind === 'get'};
      if (p.type === 'ObjectMethod') {
        if (pn && !quals.has(qual + '.' + pn)) defineFn(pn, p, qual, 'method', ex);
        else visitBody(p, qual);
        continue;
      }
      if (!pn) { visit(p.value, qual); continue; }
      const v = unwrap(p.value);
      if (isFn(v)) { v._docFrom = p; defineFn(pn, v, qual, 'method', ex); }
      else if (v && v.type === 'ObjectExpression' && OPTION_GROUPS.has(pn))
        objectMembers(v, qual, lexical, pn === 'computed' || pn === 'getters');
      else if (v && v.type === 'ObjectExpression' && (pn === 'computed' || ex.computed) && hasMethods(v))
        defineObject(pn, v, qual);
      else if (v && v.type === 'ObjectExpression' && pn === 'components') {
        for (const q of v.properties) {
          const tag = propName(q), x = q.value ? expr(q.value) : null;
          if (tag && x) R.registers.push({tag, ref: x, scope: qual, line: q.loc.start.line});
        }
      } else {
        valueRef(p.value, qual);
        visit(p.value, qual);
      }
    }
  }

  function defineStore(name, call, owner) {
    const d = def(name, 'function', call, owner === '<module>' ? null : owner, {sig: name + '()', store: true});
    for (const a of call.arguments) {
      const v = unwrap(a);
      if (v.type === 'ObjectExpression') {
        for (const p of v.properties) {
          const pn = propName(p);
          const pv = p.value && unwrap(p.value);
          if ((pn === 'actions' || pn === 'getters') && pv && pv.type === 'ObjectExpression') objectMembers(pv, d.qual, false, pn === 'getters');
          else if (pn === 'state' || pn === 'id') { if (p.value) visit(p.value, d.qual); }
          else if (p.type === 'ObjectMethod') visitBody(p, d.qual);
          else if (p.value) visit(p.value, d.qual);
        }
      } else if (isFn(v)) {                 // setup store: its inner functions are the actions
        for (const p of v.params) visit(p, d.qual);
        visitBody(v, d.qual);
      } else visit(v, d.qual);
    }
    return d;
  }

  function valueRef(n, owner) {
    const x = expr(n);
    if (x && (x[0] === 'n' || x[0] === 'm' || x[0] === 'imp')) R.refs.push({owner, x, line: n.loc ? n.loc.start.line + lineBase : 0});
  }

  function recordHttp(node, owner) {
    const c = unwrap(node.callee);
    const args = node.arguments;
    let method = null, url = null;
    const cfgObj = o => {
      if (!o || o.type !== 'ObjectExpression') return;
      for (const p of o.properties) {
        const pn = propName(p);
        if (pn === 'url' && !url) url = tplUrl(p.value, consts);
        if (pn === 'method' && p.value && p.value.type === 'StringLiteral') method = p.value.value.toUpperCase();
      }
    };
    if (c.type === 'Identifier' && c.name === 'fetch') {
      url = tplUrl(args[0], consts); method = 'GET'; cfgObj(unwrap(args[1]));
    } else if ((c.type === 'MemberExpression' || c.type === 'OptionalMemberExpression') && !c.computed &&
               c.property.type === 'Identifier' && HTTP_VERBS.has(c.property.name)) {
      if (c.property.name === 'request') cfgObj(unwrap(args[0]));
      else { url = tplUrl(args[0], consts); method = c.property.name.toUpperCase(); }
      // `map.get('/x')` and friends: only keep URL-looking first arguments
    } else if (c.type === 'Identifier' && /^(axios|request|http|fetcher|service|api|client)$/i.test(c.name)) {
      if (args[0] && unwrap(args[0]).type === 'ObjectExpression') cfgObj(unwrap(args[0]));
      else { url = tplUrl(args[0], consts); cfgObj(unwrap(args[1])); }
      method = method || 'GET';
    }
    if (looksUrl(url)) R.http.push({owner, method: method || 'GET', url: url.split('?')[0], line: node.loc.start.line});
  }

  function testCall(node, owner) {
    const c = unwrap(node.callee);
    let base = c;
    while (base && (base.type === 'MemberExpression' || base.type === 'CallExpression')) base = base.type === 'CallExpression' ? base.callee : base.object;
    if (!base || base.type !== 'Identifier' || !TEST_CALLS.has(base.name)) return false;
    const fn = node.arguments.find(a => isFn(unwrap(a)));
    if (!fn) return false;
    const t = node.arguments[0];
    let title = t && (t.type === 'StringLiteral' ? t.value : t.type === 'TemplateLiteral' ? t.quasis.map(q => q.value.raw).join('*') : null);
    if (!title) title = base.name + '@' + node.loc.start.line;
    title = title.replace(/[.\s]+/g, ' ').trim().slice(0, 80) || base.name;
    for (const a of node.arguments) if (a !== fn && !isFn(unwrap(a))) visit(a, owner);
    if (SUITE_CALLS.has(base.name)) {
      const d = def(title, 'class', node, owner === '<module>' ? null : owner, {sig: base.name + " '" + title + "'", test: true});
      visitBody(unwrap(fn), d.qual);
    } else defineFn(title, unwrap(fn), owner, 'function', {test: true, sig: base.name + " '" + title + "'"});
    return true;
  }

  function routeObject(obj, owner) {
    let p = null, comp = null, name = null;
    for (const q of obj.properties) {
      const pn = propName(q);
      if (!q.value) continue;
      if (pn === 'path' && q.value.type === 'StringLiteral') p = q.value.value;
      if (pn === 'name' && q.value.type === 'StringLiteral') name = q.value.value;
      if (pn === 'component') {
        const v = unwrap(q.value);
        comp = isFn(v) ? expr(v.body && v.body.type !== 'BlockStatement' ? v.body : null) : expr(v);
      }
    }
    if (p === null) return null;
    const parent = routeStack.length ? routeStack[routeStack.length - 1] : '';
    const full = p.startsWith('/') ? p : (parent.replace(/\/$/, '') + '/' + p).replace(/\/+/g, '/');
    if (comp) R.routes.push({path: full || '/', name, x: comp, owner, line: obj.loc.start.line});
    return full;
  }

  // ----------------------------------------------------------- generic walk
  function visit(n, owner) {
    if (!n || typeof n.type !== 'string') return;
    switch (n.type) {
      case 'ImportDeclaration': {
        if (n.importKind === 'type') return;
        const s = n.source.value;
        for (const sp of n.specifiers) {
          if (sp.importKind === 'type') continue;
          R.imports[sp.local.name] = {src: s, name: sp.type === 'ImportDefaultSpecifier' ? 'default' :
            sp.type === 'ImportNamespaceSpecifier' ? '*' : (sp.imported.name ?? sp.imported.value)};
        }
        return;
      }
      case 'ExportNamedDeclaration': {
        if (n.exportKind === 'type') return;
        if (n.declaration) {
          const d = n.declaration;
          if (d.id && d.id.name) R.exports[d.id.name] = d.id.name;
          if (d.declarations) for (const v of d.declarations) if (v.id.type === 'Identifier') R.exports[v.id.name] = v.id.name;
          if (!d.leadingComments && n.leadingComments) d.leadingComments = n.leadingComments;
          visit(d, owner);
        }
        for (const sp of n.specifiers || []) {
          const ex = sp.exported.name ?? sp.exported.value;
          if (n.source) R.reexports.push({exported: ex, src: n.source.value,
            name: sp.type === 'ExportNamespaceSpecifier' ? '*' : sp.type === 'ExportDefaultSpecifier' ? 'default' : (sp.local.name ?? sp.local.value)});
          else R.exports[ex] = sp.local.name;
        }
        return;
      }
      case 'ExportAllDeclaration':
        R.stars.push(n.source.value);
        return;
      case 'ExportDefaultDeclaration': {
        const d = unwrap(n.declaration);
        if ((d.type === 'FunctionDeclaration' || d.type === 'ClassDeclaration') && d.id) {
          R.exports.default = d.id.name; visit(d, owner); return;
        }
        if (d.type === 'Identifier') { R.exports.default = d.name; return; }
        if (R.component) {                    // Options API component
          let o = d;
          if (o.type === 'CallExpression' && o.arguments[0]) o = unwrap(o.arguments[0]);
          if (o.type === 'ObjectExpression') { objectMembers(o, R.component); return; }
          visit(d, R.component); return;
        }
        if (isFn(d)) { defineFn('default', d, owner); R.exports.default = 'default'; return; }
        if (d.type === 'ClassExpression') { defineClass('default', d, owner); R.exports.default = 'default'; return; }
        if (d.type === 'ObjectExpression') { defineObject('default', d, owner); R.exports.default = 'default'; return; }
        if (d.type === 'CallExpression' && d.arguments.length === 1 && unwrap(d.arguments[0]).type === 'ObjectExpression'
            && /^(defineComponent|defineConfig|Object\.freeze)$/.test(callee(d))) {
          defineObject('default', unwrap(d.arguments[0]), owner); R.exports.default = 'default'; return;
        }
        R.exports.default = null;
        valueRef(d, owner);
        visit(d, owner);
        return;
      }
      case 'FunctionDeclaration':
        if (n.id) defineFn(n.id.name, n, owner);
        else visitBody(n, owner);
        return;
      case 'ClassDeclaration':
        if (n.id) defineClass(n.id.name, n, owner);
        return;
      case 'VariableDeclaration':
        for (const v of n.declarations) {
          if (!v.leadingComments && n.leadingComments) v.leadingComments = n.leadingComments;
          declarator(v, owner);
        }
        return;
      case 'CallExpression': case 'OptionalCallExpression': case 'NewExpression': {
        if (n.type !== 'NewExpression' && R.isTest && testCall(n, owner)) return;
        const x = expr(n.type === 'NewExpression' ? n : n.callee);
        if (n.type === 'NewExpression') { if (x) R.calls.push({owner, x, line: n.loc.start.line + lineBase, new: true}); }
        else if (x && x[0] !== 'imp') R.calls.push({owner, x, line: n.loc.start.line + lineBase});
        if (n.callee.type === 'Import') { valueRef(n, owner); }
        else recordHttp(n, owner);
        const cn = callee(n);
        if (/(^|\.)component$/.test(cn) && n.arguments.length >= 2 && n.arguments[0].type === 'StringLiteral') {
          const x2 = expr(n.arguments[1]);
          if (x2) R.registers.push({tag: n.arguments[0].value, ref: x2, scope: null, line: n.loc.start.line});
        }
        if (n.callee.type !== 'Import') visit(n.callee, owner);
        for (const a of n.arguments) {
          valueRef(a, owner);
          visit(a, owner);
        }
        return;
      }
      case 'ObjectExpression': {
        const full = routeObject(n, owner);
        if (full !== null) routeStack.push(full);
        for (const p of n.properties) {
          if (p.type === 'ObjectMethod') { visitBody(p, owner); continue; }
          if (p.type === 'SpreadElement') { visit(p.argument, owner); continue; }
          if (p.computed) visit(p.key, owner);
          const v = unwrap(p.value);
          if (!v) continue;
          if (propName(p) === 'component' && isFn(v)) { valueRef(v.body, owner); continue; }
          valueRef(p.value, owner);
          visit(p.value, owner);
        }
        if (full !== null) routeStack.pop();
        return;
      }
      case 'ArrayExpression':
        for (const e of n.elements) if (e) { valueRef(e, owner); visit(e, owner); }
        return;
      case 'ClassExpression':
        defineClass(n.id ? n.id.name : 'class@' + n.loc.start.line, n, owner);
        return;
      case 'FunctionExpression': case 'ArrowFunctionExpression':
        for (const p of n.params) visit(p, owner);
        visitBody(n, owner);
        return;
      case 'ReturnStatement':
        if (n.argument) returned(n.argument, owner);
        return;
      case 'AssignmentExpression': {
        const l = expr(n.left);
        const r = unwrap(n.right);
        if (l && l[0] === 'n' && r) setVar(owner, l[1], typeOf(r));
        valueRef(n.right, owner);
        visit(n.left, owner);
        visit(n.right, owner);
        return;
      }
      case 'JSXElement': {
        const nm = n.openingElement.name;
        const tag = nm.type === 'JSXIdentifier' ? nm.name : nm.type === 'JSXMemberExpression' ? jsxName(nm) : null;
        if (tag && /^[A-Z]/.test(tag)) R.tags.push({owner, tag, line: n.loc.start.line});
        for (const a of n.openingElement.attributes) {
          if (a.type === 'JSXAttribute' && a.value && a.value.type === 'JSXExpressionContainer') {
            valueRef(a.value.expression, owner); visit(a.value.expression, owner);
          } else if (a.type === 'JSXSpreadAttribute') visit(a.argument, owner);
        }
        for (const c of n.children) visit(c, owner);
        return;
      }
      case 'TSInterfaceDeclaration': case 'TSTypeAliasDeclaration': case 'TSDeclareFunction':
      case 'TSModuleDeclaration': case 'TSEnumDeclaration':
        return;
    }
    for (const k in n) {
      if (k === 'loc' || k === 'leadingComments' || k === 'trailingComments' || k === 'innerComments' ||
          k === 'extra' || k === 'typeAnnotation' || k === 'returnType' || k === 'typeParameters' || k === '_docFrom') continue;
      const v = n[k];
      if (Array.isArray(v)) { for (const c of v) if (c && typeof c.type === 'string') visit(c, owner); }
      else if (v && typeof v.type === 'string') visit(v, owner);
    }
  }

  function jsxName(nm) {
    return nm.type === 'JSXIdentifier' ? nm.name : jsxName(nm.object) + '.' + nm.property.name;
  }

  function callee(n) {
    const parts = [];
    let c = unwrap(n.callee);
    while (c && (c.type === 'MemberExpression' || c.type === 'OptionalMemberExpression') && !c.computed) {
      parts.unshift(c.property.name); c = c.object;
    }
    if (c && c.type === 'Identifier') parts.unshift(c.name);
    return parts.join('.');
  }

  function typeOf(v) {
    v = unwrap(v);
    if (!v) return null;
    if (v.type === 'NewExpression') { const c = expr(v.callee); return c ? ['inst', c] : null; }
    const x = expr(v);
    return x;
  }

  function declarator(v, owner) {
    const init = v.init && unwrap(v.init);
    if (v.id.type === 'Identifier') {
      const name = v.id.name;
      if (init && (init.type === 'StringLiteral' || init.type === 'TemplateLiteral') && owner === '<module>') {
        const u = tplUrl(init, consts);
        if (u !== null) consts[name] = u;
      }
      if (init && isFn(init)) { init._docFrom = v; defineFn(name, init, owner); return; }
      if (init && init.type === 'ClassExpression') { defineClass(name, init, owner); return; }
      if (init && init.type === 'ObjectExpression' && !routeLike(init) && hasMethods(init)) { defineObject(name, init, owner); return; }
      if (init && (init.type === 'CallExpression') && callee(init) === 'defineStore') { defineStore(name, init, owner); return; }
      if (init && init.type === 'CallExpression' && WRAPPERS.has(callee(init).split('.').pop())) {
        const fn = init.arguments.map(unwrap).find(isFn);
        if (fn) {
          fn._docFrom = v;
          defineFn(name, fn, owner, 'function', {computed: /computed|useMemo/.test(callee(init))});
          for (const a of init.arguments) if (unwrap(a) !== fn) visit(a, owner);
          return;
        }
        const ob = init.arguments.map(unwrap).find(a => a.type === 'ObjectExpression');   // computed({get, set})
        if (ob && callee(init) === 'computed') { defineObject(name, ob, owner); return; }
      }
      setVar(owner, name, typeOf(init));
    } else if (v.id.type === 'ObjectPattern' && init) {
      const base = typeOf(init);
      for (const p of v.id.properties) {
        if (p.type !== 'ObjectProperty') continue;
        const key = propName(p);
        let local = p.value;
        if (local.type === 'AssignmentPattern') local = local.left;
        if (key && local.type === 'Identifier' && base) setVar(owner, local.name, ['m', base, key]);
      }
    }
    if (init) {
      valueRef(init, owner);
      visit(init, owner);
    }
  }

  function hasMethods(o) {
    return o.properties.some(p => p.type === 'ObjectMethod' || (p.value && isFn(unwrap(p.value))) ||
      (p.value && unwrap(p.value).type === 'ObjectExpression' && OPTION_GROUPS.has(propName(p))));
  }

  function routeLike(o) {
    return o.properties.some(p => propName(p) === 'path') && o.properties.some(p => propName(p) === 'component');
  }

  // ----------------------------------------------------------- Vue templates
  function scanTemplate(tpl, owner) {
    const s = tpl.content, base = tpl.start, full = tpl.full;
    const lineOf = i => lineAt(full, base + i);
    const exprAt = (code, i, mode) => {
      code = code.trim();
      if (!code) return;
      let ast = null;
      const opts = {plugins: plugins(R.lang), errorRecovery: true};
      try { ast = parser.parseExpression(code, opts); }
      catch (_) {
        try { ast = parser.parse(code, Object.assign({sourceType: 'module', allowReturnOutsideFunction: true}, opts)); }
        catch (e) { R.errors++; return; }
      }
      const ln = lineOf(i);
      const saved = lineBase;
      lineBase = ln - 1;
      if (mode === 'handler') {
        const e = ast.type === 'File' && ast.program.body.length === 1 && ast.program.body[0].type === 'ExpressionStatement'
          ? ast.program.body[0].expression : ast;
        const x = expr(e);
        if (x && (x[0] === 'n' || x[0] === 'm')) R.calls.push({owner, x, line: ln, tpl: true});
      } else if (mode === 'bind') {
        const x = expr(ast);
        if (x && (x[0] === 'n' || x[0] === 'm')) R.refs.push({owner, x, line: ln, tpl: true});
      }
      tplVisit(ast, owner);
      lineBase = saved;
    };
    // identifiers read in a template expression: computed values and helpers it uses
    const tplVisit = (ast, o) => {
      const walk = (n, parentKey, parent) => {
        if (!n || typeof n.type !== 'string') return;
        if (n.type === 'Identifier' && parentKey !== 'property' && parentKey !== 'key' && parentKey !== 'callee') {
          if (!(parent && (parent.type === 'MemberExpression' || parent.type === 'OptionalMemberExpression') && parentKey === 'property'))
            R.refs.push({owner: o, x: ['n', n.name], line: (n.loc ? n.loc.start.line : 1) + lineBase, tpl: true});
        }
        if (n.type === 'CallExpression' || n.type === 'OptionalCallExpression' || n.type === 'NewExpression') {
          const x = expr(n.type === 'NewExpression' ? n : n.callee);
          if (x) R.calls.push({owner: o, x, line: (n.loc ? n.loc.start.line : 1) + lineBase, new: n.type === 'NewExpression', tpl: true});
          if (n.callee.type === 'MemberExpression' || n.callee.type === 'OptionalMemberExpression') walk(n.callee.object, 'object', n.callee);
          for (const a of n.arguments) walk(a, 'arguments', n);
          return;
        }
        if (isFn(n)) { walk(n.body, 'body', n); return; }
        for (const k in n) {
          if (k === 'loc' || k === 'extra' || k === 'leadingComments' || k === 'trailingComments' || k === 'innerComments') continue;
          const v = n[k];
          if (Array.isArray(v)) { for (const c of v) walk(c, k, n); }
          else if (v && typeof v.type === 'string') walk(v, k, n);
        }
      };
      walk(ast.type === 'File' ? ast.program : ast, null, null);
    };

    let i = 0;
    const len = s.length;
    while (i < len) {
      if (s.startsWith('<!--', i)) { const e = s.indexOf('-->', i + 4); i = e < 0 ? len : e + 3; continue; }
      if (s[i] === '<' && /[A-Za-z]/.test(s[i + 1] || '')) {
        let j = i + 1;
        while (j < len && /[\w.:-]/.test(s[j])) j++;
        const tag = s.slice(i + 1, j), tagAt = i;
        // attributes
        for (;;) {
          while (j < len && /\s/.test(s[j])) j++;
          if (j >= len) break;
          if (s[j] === '>') { j++; break; }
          if (s[j] === '/' && s[j + 1] === '>') { j += 2; break; }
          let k = j;
          while (k < len && !/[\s=>]/.test(s[k]) && !(s[k] === '/' && s[k + 1] === '>')) k++;
          const an = s.slice(j, k);
          if (k === j) { j++; continue; }
          j = k;
          while (j < len && /\s/.test(s[j])) j++;
          let val = null, valAt = j;
          if (s[j] === '=') {
            j++;
            while (j < len && /\s/.test(s[j])) j++;
            if (s[j] === '"' || s[j] === "'") {
              const q = s[j]; const e = s.indexOf(q, j + 1);
              valAt = j + 1; val = s.slice(j + 1, e < 0 ? len : e); j = e < 0 ? len : e + 1;
            } else {
              valAt = j; let e = j;
              while (e < len && !/[\s>]/.test(s[e])) e++;
              val = s.slice(j, e); j = e;
            }
          }
          if (val === null) continue;
          if (an.startsWith('@') || an.startsWith('v-on:')) exprAt(val, valAt, 'handler');
          else if (an.startsWith(':') || an.startsWith('v-bind:') || an === 'v-if' || an === 'v-else-if' ||
                   an === 'v-show' || an === 'v-model' || an.startsWith('v-model:') || an === 'v-html' || an === 'v-text') {
            if (an === ':is' || an === 'v-bind:is') {
              const x = /^\s*['"]/.test(val) ? null : val.trim();
              if (x && /^[\w$.]+$/.test(x)) R.tags.push({owner, tag: null, ref: x, line: lineOf(valAt)});
            }
            exprAt(val, valAt, 'bind');
          } else if (an === 'v-for') {
            const m = /^\s*(?:\(([^)]*)\)|([\w$]+))\s+(?:in|of)\s+([\s\S]+)$/.exec(val);
            if (m) exprAt(m[3], valAt + val.indexOf(m[3]), 'bind');
          } else if (/^(v-[\w-]+)$/.test(an) && !/^v-(slot|else|pre|cloak|once|memo)$/.test(an)) {
            exprAt(val, valAt, 'bind');      // custom directive value
          }
        }
        if (!VUE_BUILTIN_TAGS.has(tag) && (/[A-Z]/.test(tag[0]) || tag.includes('-')))
          R.tags.push({owner, tag, line: lineOf(tagAt)});
        if (/^(script|style)$/i.test(tag)) { const e = s.toLowerCase().indexOf('</' + tag.toLowerCase(), j); j = e < 0 ? len : e; }
        i = j;
        continue;
      }
      if (s[i] === '<') { const e = s.indexOf('>', i); i = e < 0 ? len : e + 1; continue; }
      if (s.startsWith('{{', i)) {
        const e = s.indexOf('}}', i + 2);
        if (e < 0) break;
        exprAt(s.slice(i + 2, e), i + 2, 'expr');
        i = e + 2;
        continue;
      }
      i++;
    }
  }

  // ----------------------------------------------------------- per file kind
  function parseScript(code, lang, startLine) {
    return parser.parse(code, {sourceType: 'module', plugins: plugins(lang), errorRecovery: true,
      startLine, allowReturnOutsideFunction: true, allowImportExportEverywhere: true,
      allowAwaitOutsideFunction: true, allowUndeclaredExports: true});
  }

  R.isTest = isTest;
  if (rel.endsWith('.vue')) {
    const blocks = splitSfc(src);
    const stem = path.basename(rel, '.vue');
    let comp = stem === 'index' ? path.basename(path.dirname(rel)) : stem;
    comp = comp.replace(/(^|[-_])(\w)/g, (_, __, c) => c.toUpperCase());
    R.component = comp;
    R.lang = 'js';
    const nLines = lineAt(src, src.length);
    const cd = def(comp, 'component', {loc: {start: {line: 1}, end: {line: nLines}}}, null, {sig: '<' + comp + '>', lex: true});
    quals.add(cd.qual);
    for (const b of blocks.filter(b => b.tag === 'script')) {
      const lang = langOf(rel, b.attrs);
      R.lang = lang;
      const setup = /\bsetup\b/.test(b.attrs);
      const ast = parseScript(b.content, lang, b.line);
      R.errors += (ast.errors || []).length;
      // pre-pass: module-level string constants for URL templates
      for (const s of ast.program.body) visit(s, setup ? comp : '<module>');
    }
    for (const b of blocks.filter(b => b.tag === 'template')) {
      b.full = src;
      scanTemplate(b, comp);
    }
  } else {
    const lang = langOf(rel, '');
    R.lang = lang;
    const ast = parseScript(src, lang, 1);
    R.errors += (ast.errors || []).length;
    for (const s of ast.program.body) visit(s, '<module>');
    if (isTest && !R.defs.some(d => d.test)) R.testEntry = true;
  }
  delete R.isTest;
  delete R.lang;
  return R;
}

// ------------------------------------------------------------------ main
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = {};
for (const f of input.files) {
  const rel = f.rel;
  try {
    out[rel] = scanFile(rel, fs.readFileSync(path.join(input.root, rel), 'utf8'), !!f.test);
  } catch (e) {
    out[rel] = {error: String((e && e.message) || e).slice(0, 300)};
  }
}
process.stdout.write(JSON.stringify(out));
