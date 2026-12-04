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
