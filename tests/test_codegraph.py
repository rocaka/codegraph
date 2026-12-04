"""Behaviour tests on a tiny project that exercises each resolution rule."""
from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from codegraph import indexer
from codegraph.query import Graph

FILES = {
    "src/app/__init__.py": "",
    "src/app/protocols.py": """
        from typing import Protocol

        class Provider(Protocol):
            async def fetch(self, key: str) -> str: ...
    """,
    "src/app/providers.py": """
        def _clean(value):
            return value.strip()

        class RealProvider:
            async def fetch(self, key: str) -> str:
                return _clean(key)

        class OtherProvider:
            async def fetch(self, key: str) -> str:
                return key
    """,
    "src/app/service.py": """
        from fastapi import APIRouter
        from pydantic import BaseModel, field_validator

        from app.protocols import Provider

        router = APIRouter(prefix="/api/items")

        class Item(BaseModel):
            name: str

            @field_validator("name")
            @classmethod
            def strip_name(cls, value):
                return value.strip()

        class Service:
            def __init__(self, provider: Provider) -> None:
                self._provider = provider

            async def run(self, key: str) -> str:
                return await self._provider.fetch(key)

        def outer():
            def inner():
                return helper()
            return inner

        def helper():
            return 1

        def build() -> tuple[Service, int]:
            return Service(provider=None), 1

        @router.post("/{item_id}")
        async def create(item_id: str):
            return Item.model_validate({"name": item_id})
    """,
    "tests/test_service.py": """
        from app.service import build

        async def test_run():
            service, _ = build()
            await service.run("x")

        def test_http(client):
            client.post("/api/items/42")
    """,
}


@pytest.fixture(scope="module")
def graph(tmp_path_factory) -> Graph:
    root: Path = tmp_path_factory.mktemp("proj")
    for rel, text in FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text))
    return Graph(indexer.build(root))


def callers(g: Graph, did: str) -> set[str]:
    return {e.src for e in g.inc.get(did, [])}


def test_nested_function_is_the_caller_not_its_parent(graph):
    assert callers(graph, "app.service.helper") == {"app.service.outer.inner"}


def test_protocol_call_dispatches_to_every_implementer(graph):
    got = callers(graph, "app.providers.RealProvider.fetch")
    assert "app.service.Service.run" in got
    assert "app.service.Service.run" in callers(graph, "app.providers.OtherProvider.fetch")


def test_trace_crosses_protocol_boundary(graph):
    out = graph.trace("Service.run", "_clean", 6)
    assert "2 hop(s)" in out and "via protocol" in out


def test_tuple_unpacking_types_variables(graph):
    assert "tests.test_service.test_run" in callers(graph, "app.service.Service.run")


def test_http_client_call_reaches_route_handler(graph):
    assert "tests.test_service.test_http" in callers(graph, "app.service.create")
    assert graph.defs["app.service.create"].route == "POST /api/items/{item_id}"


def test_model_validator_is_reached_through_model_validate(graph):
    out = graph.tests_for("Item.strip_name", 6, 10)
    assert "test_http" in out


def test_output_states_exact_totals(graph):
    out = graph.callers("helper", 25, False)
    assert out.splitlines()[0].endswith("1 production caller(s), 0 in tests (hidden; --tests to list)")


def test_ambiguous_name_lists_candidates(graph):
    assert "ambiguous" in graph.callers("fetch", 25, False)


# ------------------------------------------------------- layout and CLI

import json
import re

from codegraph import cli, view
from codegraph.indexer import is_test_file


@pytest.mark.parametrize("rel,expected", [
    ("tests/test_a.py", True), ("pkg/tests/helpers.py", True), ("test_a.py", True),
    ("pkg/a_test.py", True), ("conftest.py", True), ("pkg/testing.py", False),
    ("src/app/contest.py", False),
])
def test_test_file_detection(rel, expected):
    assert is_test_file(rel) is expected


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text))


FLAT = {
    "mypkg/__init__.py": "",
    "mypkg/core.py": "def helper():\n    return 1\n\ndef run():\n    return helper()\n",
    "mypkg/test_core.py": "from mypkg.core import run\n\ndef test_run():\n    run()\n",
    ".venv/lib/x.py": "def helper():\n    pass\n",
    "venv2/pyvenv.cfg": "",
    "venv2/lib/y.py": "def helper():\n    pass\n",
    "docs/conf.py": "project = 'x'\n",
}


def test_flat_layout_is_detected_and_virtualenvs_skipped(tmp_path, capsys):
    _write(tmp_path, FLAT)
    assert cli.main(["--root", str(tmp_path), "callers", "helper"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("helper (mypkg/core.py:1): 1 production caller(s)")
    cli.main(["--root", str(tmp_path), "tests-for", "helper"])
    assert "1 test(s) in 1 file(s)" in capsys.readouterr().out


def test_paths_option_and_pyproject_limit_the_scan(tmp_path, capsys):
    _write(tmp_path, FLAT)
    cli.main(["--root", str(tmp_path), "--paths", "docs", "find", "helper"])
    assert capsys.readouterr().out.startswith("0 definition(s)")
    (tmp_path / "pyproject.toml").write_text('[tool.codegraph]\npaths = ["mypkg"]\n')
    cli.main(["--root", str(tmp_path), "find", "helper"])
    assert capsys.readouterr().out.startswith("1 definition(s)")


def test_index_rebuilds_when_a_file_is_deleted(tmp_path, capsys):
    _write(tmp_path, FLAT)
    cli.main(["--root", str(tmp_path), "find", "test_run"])
    assert capsys.readouterr().out.startswith("1 definition(s)")
    (tmp_path / "mypkg/test_core.py").unlink()
    cli.main(["--root", str(tmp_path), "find", "test_run"])
    assert capsys.readouterr().out.startswith("0 definition(s)")


def test_view_writes_self_contained_html(tmp_path, capsys):
    _write(tmp_path, FLAT)
    out = tmp_path / "v.html"
    cli.main(["--root", str(tmp_path), "view", "helper", "--out", str(out)])
    page = out.read_text()
    assert "<script src" not in page and "http" not in page.split("<script")[0].replace("http-equiv", "")
    data = json.loads(re.search(r'id="data">(.*?)</script>', page, re.S).group(1))
    names = [n[0] for n in data["nodes"]]
    assert names[data["focus"]] == "helper"
    assert any(names[s] == "run" and names[d] == "helper" for s, d, *_ in data["edges"])


def test_view_escapes_script_end_in_data(graph):
    graph.defs["app.service.helper"].signature = "def helper() -> '</script>'"
    page = view.render(graph, "app.service.helper", Path("/x"))
    assert page.count("</script>") == 2


def test_agent_instructions_print_without_an_index(tmp_path, capsys):
    assert cli.main(["--root", str(tmp_path), "agent-instructions"]) == 0
    assert "codegraph tests-for NAME" in capsys.readouterr().out
    assert not (tmp_path / ".codegraph").exists()


def test_map_embeds_metrics_and_opens_on_the_map(tmp_path, capsys):
    _write(tmp_path, FLAT)
    out = tmp_path / "m.html"
    cli.main(["--root", str(tmp_path), "map", "--out", str(out)])
    data = json.loads(re.search(r'id="data">(.*?)</script>', out.read_text(), re.S).group(1))
    assert data["mode"] == "map" and data["focus"] is None
    by = {n[0]: n for n in data["nodes"]}
    # helper: called by run (1 production function within 4 calls), reached by test_run
    assert by["helper"][8:11] == [1, 1, 1]
    assert by["run"][8:11] == [0, 1, 1]


def test_page_script_parses(tmp_path):
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    page = (Path(view.__file__).parent / "view.html").read_text()
    scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
    js = tmp_path / "page.js"
    js.write_text(scripts[-1])
    subprocess.run([node, "--check", str(js)], check=True)


# ------------------------------------------------------- live map

import io
import threading
import time
import urllib.request

from codegraph import live


def _fake_server(root: Path, port: int = 1) -> None:
    (root / ".codegraph").mkdir(parents=True, exist_ok=True)
    (root / ".codegraph" / "serve.json").write_text(json.dumps({"port": port, "pid": 0}))


def test_hook_maps_tool_calls_to_events(tmp_path):
    _write(tmp_path, FLAT)
    _fake_server(tmp_path)
    f = tmp_path / "mypkg/core.py"
    base = {"cwd": str(tmp_path), "hook_event_name": "PostToolUse"}
    root, ev = live.hook_event({**base, "tool_name": "Read", "tool_input": {"file_path": str(f), "offset": 4}})
    assert root == tmp_path and ev == {"type": "tool", "tool": "Read", "file": "mypkg/core.py", "line": 4}
    _, ev = live.hook_event({**base, "tool_name": "Edit",
                             "tool_input": {"file_path": str(f), "old_string": "x", "new_string": "return helper()"}})
    assert ev["line"] == 5
    _, ev = live.hook_event({**base, "tool_name": "Grep", "tool_input": {"pattern": "helper"}})
    assert ev["pattern"] == "helper"
    # codegraph posts its own event; other tools and folders without a server are ignored
    assert live.hook_event({**base, "tool_name": "Bash", "tool_input": {"command": "codegraph callers x"}}) is None
    assert live.hook_event({**base, "tool_name": "TodoWrite", "tool_input": {}}) is None
    assert live.hook_event({"cwd": "/", "tool_name": "Read", "tool_input": {"file_path": "/etc/hosts"}}) is None


def test_hook_is_silent_even_on_bad_input(tmp_path, capsys):
    assert live.run_hook(io.StringIO("not json")) == 0
    _write(tmp_path, FLAT)
    _fake_server(tmp_path, port=1)   # nothing listens there
    payload = {"cwd": str(tmp_path), "tool_name": "Read", "tool_input": {"file_path": str(tmp_path / "mypkg/core.py")}}
    assert live.run_hook(io.StringIO(json.dumps(payload))) == 0
    assert capsys.readouterr() == ("", "")


def test_hooks_install_merges_and_removes(tmp_path):
    cfg = tmp_path / ".claude" / "settings.local.json"
    cfg.parent.mkdir()
    cfg.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)"]},
                               "hooks": {"PostToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "fmt"}]}]}}))
    live.install_hooks(tmp_path)
    live.install_hooks(tmp_path)                       # idempotent
    got = json.loads(cfg.read_text())
    assert got["permissions"] == {"allow": ["Bash(ls)"]}
    cmds = [h["hooks"][0]["command"] for h in got["hooks"]["PostToolUse"]]
    assert cmds[0] == "fmt" and sum("codegraph hook" in c for c in cmds) == 1
    live.install_hooks(tmp_path, remove=True)
    got = json.loads(cfg.read_text())
    assert [h["hooks"][0]["command"] for h in got["hooks"]["PostToolUse"]] == ["fmt"]


def test_server_streams_events_and_rejects_cross_site_posts(tmp_path):
    _write(tmp_path, FLAT)
    g = Graph(indexer.build(tmp_path))
    t = threading.Thread(target=live.serve, daemon=True, kwargs=dict(
        root=tmp_path, port=18770, load=lambda: g, render=lambda gr: view.render(gr, None, tmp_path, "map", live=True),
        changed=lambda: False))
    t.start()
    for _ in range(50):
        if (tmp_path / ".codegraph" / "serve.json").exists():
            break
        time.sleep(0.05)
    port = json.loads((tmp_path / ".codegraph" / "serve.json").read_text())["port"]
    page = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
    assert '"live":true' in page
    stream = urllib.request.urlopen(f"http://127.0.0.1:{port}/events", timeout=5)
    hello = json.loads(stream.readline().decode().removeprefix("data: "))
    assert hello["type"] == "hello"
    stream.readline()
    assert live.post(tmp_path, {"type": "tool", "tool": "Read", "file": "mypkg/core.py"})
    ev = json.loads(stream.readline().decode().removeprefix("data: "))
    assert ev["file"] == "mypkg/core.py"
    # a browser on another site can't add the custom header without a preflight
    req = urllib.request.Request(f"http://127.0.0.1:{port}/event", data=b"{}", method="POST")
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req)
    assert err.value.code == 403
