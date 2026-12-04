"""JavaScript / Vue resolution on a tiny project (needs Node.js)."""
from __future__ import annotations

import shutil
import textwrap
from pathlib import Path

import pytest

from codegraph import indexer
from codegraph.query import Graph

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js not installed")

FILES = {
    "package.json": '{"name": "web", "type": "module"}',
    "vite.config.js": """
        import path from 'path'
        export default { resolve: { alias: { '@': path.resolve(__dirname, 'src') } } }
    """,
    "src/utils/request.js": """
        const request = {
          get(url) { return fetch(url) },
          post(url, body) { return fetch(url, { method: 'POST', body }) },
        }
        export default request
    """,
    "src/api/user.js": """
        import request from '@/utils/request'
        const BASE = '/api/v2'
        export function getUser(id) {
          return request.get(`${BASE}/users/${id}`)
        }
        export const saveUser = (u) => request.post('/api/v2/users', u)
    """,
    "src/api/index.js": """
        export * from './user.js'
    """,
    "src/stores/user.js": """
        import { defineStore } from 'pinia'
        import { getUser } from '../api'
        import { useClock } from '../composables/clock'
        export const useUserStore = defineStore('user', () => {
          const { tick } = useClock()
          async function load(id) { tick(); return getUser(id) }
          const reset = () => load(0)
          return { load, reset, tick }
        })
    """,
    "src/composables/clock.js": """
        export function useClock() {
          function tick() { return Date.now() }
          return { tick }
        }
    """,
    "src/models/repo.js": """
        class Base { helper() { return 1 } }
        export class Repo extends Base {
          constructor() { super() }
          find() { return this.helper() }
        }
        export function makeRepo() { return new Repo() }
    """,
    "src/components/Avatar.vue": """
        <template><img :src="src" /></template>
        <script setup>
        defineProps({ src: String })
        </script>
    """,
    "src/components/user-card.vue": """
        <template>
          <div>
            <Avatar :src="url" />
            <span>{{ label() }}</span>
            <button @click="refresh">reload</button>
            <span v-if="ready">{{ fullName }}</span>
          </div>
        </template>
        <script setup>
        import { computed } from 'vue'
        import Avatar from './Avatar.vue'
        import { useUserStore } from '@/stores/user'
        import { makeRepo } from '@/models/repo'
        const store = useUserStore()
        const repo = makeRepo()
        const fullName = computed(() => repo.find())
        function label() { return 'x' }
        function refresh() { store.load(1) }
        </script>
    """,
    "src/components/Legacy.vue": """
        <template><button @click="save">save</button><UserCard /></template>
        <script>
        import UserCard from './user-card.vue'
        export default {
          components: { UserCard },
          methods: {
            save() { this.validate() },
            validate() { return true },
          },
        }
        </script>
    """,
    "src/router/index.js": """
        export const routes = [
          { path: '/users', component: () => import('@/components/user-card.vue'),
            children: [{ path: 'legacy', component: () => import('../components/Legacy.vue') }] },
        ]
    """,
    "tests/user.test.js": """
        import { test } from 'vitest'
        import { useUserStore } from '../src/stores/user.js'
        test('loads a user', async () => {
          const s = useUserStore()
          await s.load(1)
        })
    """,
    "tests/plain.test.js": """
        import assert from 'node:assert/strict'
        import { saveUser } from '../src/api/user.js'
        assert.ok(saveUser)
        saveUser({})
    """,
}


@pytest.fixture(scope="module")
def g(tmp_path_factory) -> Graph:
    root = tmp_path_factory.mktemp("web")
    for rel, body in FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(body).lstrip())
    ix = indexer.build(root)
    assert not ix.notes, ix.notes
    return Graph(ix)


def edge(g: Graph, src: str, dst: str, kind: str = "calls"):
    s, d = g.resolve(src), g.resolve(dst)
    assert len(s) == 1, (src, s)
    assert len(d) == 1, (dst, d)
    hits = [e for e in g.out.get(s[0], []) if e.dst == d[0] and e.kind == kind]
    return hits[0] if hits else None


def test_imports_aliases_and_reexports(g):
    assert edge(g, "useUserStore.load", "getUser").how == "import"     # via `export * from`
    assert edge(g, "getUser", "src/utils/request:request.get")          # `@/` alias + default export object


def test_store_and_composable_members(g):
    assert edge(g, "refresh", "useUserStore.load").how == "typed"       # const store = useUserStore()
    assert edge(g, "useUserStore.reset", "useUserStore.load")
    assert edge(g, "useUserStore.load", "useClock.tick")                # const { tick } = useClock()


def test_classes_this_and_inheritance(g):
    assert edge(g, "Repo.find", "Base.helper").how == "self"
    assert edge(g, "makeRepo", "Repo", "constructs")
    assert edge(g, "makeRepo", "Repo.constructor")
    assert edge(g, "fullName", "Repo.find").how == "typed"              # repo = makeRepo() returns new Repo()


def test_vue_templates(g):
    assert g.defs[g.resolve("UserCard")[0]].kind == "component"
    assert edge(g, "UserCard", "Avatar", "constructs").how == "template"
    assert edge(g, "UserCard", "UserCard.label")                       # {{ label() }}
    assert edge(g, "UserCard", "UserCard.refresh")                     # @click="refresh"
    assert edge(g, "UserCard", "UserCard.fullName")                    # computed read in template
    assert edge(g, "Legacy", "Legacy.save")                            # Options API method
    assert edge(g, "Legacy.save", "Legacy.validate").how == "self"     # this.validate()
    assert edge(g, "Legacy", "UserCard", "constructs")                 # components: { UserCard }


def test_routes_and_http(g):
    assert g.defs[g.resolve("UserCard")[0]].route == "PAGE /users"
    assert g.defs[g.resolve("Legacy")[0]].route == "PAGE /users/legacy"
    assert g.defs[g.resolve("getUser")[0]].http == ["GET /api/v2/users/{}"]
    assert g.defs[g.resolve("saveUser")[0]].http == ["POST /api/v2/users"]


def test_tests_for_finds_js_tests(g):
    out = g.tests_for("getUser", 6, 20)
    assert "loads a user" in out and "tests/user.test.js" in out
    out = g.tests_for("saveUser", 6, 20)
    assert "tests/plain.test.js" in out                                 # plain script test file
    assert "pytest" not in out


def test_impact_reaches_page_component(g):
    out = g.impact("getUser", 6, 50)
    assert "UserCard" in out and "PAGE /users" in out


def test_mixed_project_keeps_python(tmp_path):
    (tmp_path / "svc.py").write_text("def a():\n    b()\n\ndef b():\n    pass\n")
    (tmp_path / "web.js").write_text("export function x() { return y() }\nfunction y() {}\n")
    g = Graph(indexer.build(tmp_path))
    assert edge(g, "a", "b") and edge(g, "x", "y")


def test_test_file_detection_for_js():
    t = indexer.is_test_file
    assert t("tests/x.js") and t("src/a.test.ts") and t("src/__tests__/a.js") and t("b.spec.jsx")
    assert not t("src/latest.js") and not t("src/contest.vue")
