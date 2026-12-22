"""Gate for Trac /trac_mcp_server #313: no advertised tool ``inputSchema``
carries ``anyOf``, ``oneOf`` or ``allOf`` at its top level.

The Anthropic Messages API refuses a whole request when any tool in it has
such a schema ("input_schema does not support oneOf, allOf, or anyOf at the
top level"), so one offending tool breaks every call of a client that
forwards the full MCP tool list. #97's ``with_page_alias()`` added a
top-level ``anyOf`` to 13 ``wiki_*`` tools; this test holds every tool the
server advertises, so the class of bug cannot come back through another
alias or schema transform.

The tool list is the one ``tools/list`` serves: ``advertised_specs``, the
schema pipeline ``main()`` itself calls, built into the registry with no
filter, and listed through the MCP SDK's own ``tools/list`` request handler.
Both shapes of the pipeline are covered: with the ``instance`` parameter
(the default) and without it (http with OIDC per-user auth).
"""

import asyncio

import mcp.types as types
import pytest

from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.mcp import server as server_module
from trac_mcp_server.mcp.server import advertised_specs, build_registry
from trac_mcp_server.mcp.tools import ALL_SPECS
from trac_mcp_server.mcp.tools.registry import ToolSpec

COMBINATORS = ("anyOf", "oneOf", "allOf")


def _pipeline(with_instance: bool) -> list[ToolSpec]:
    if with_instance:
        config = ServerConfig()
    else:
        config = ServerConfig(
            transport="http",
            oidc_rpc_url="http://trac.example/login/rpc",
        )
    return advertised_specs(config, ["/trac_test"])


def _served_tools(specs: list[ToolSpec]) -> list[types.Tool]:
    """The tools ``tools/list`` answers with, over ``specs``, through the
    SDK's request handler (so whatever it does to a tool is included).

    The handler also refills the SDK server's tool cache, which its
    call_tool validates arguments against; the cache is put back with the
    registry, so a seeded schema cannot leak into a later test."""
    previous = server_module._registry
    previous_cache = dict(server_module.server._tool_cache)
    server_module.set_registry(
        build_registry(specs, None, ServerConfig())
    )
    try:
        handler = server_module.server.request_handlers[
            types.ListToolsRequest
        ]
        result = asyncio.run(
            handler(types.ListToolsRequest(method="tools/list"))
        )
    finally:
        server_module.set_registry(previous)
        server_module.server._tool_cache.clear()
        server_module.server._tool_cache.update(previous_cache)
    root = result.root
    assert isinstance(root, types.ListToolsResult)
    return root.tools


def _top_level_combinators(tools: list[types.Tool]) -> list[str]:
    """``tool: key`` for every top-level combinator, read off the wire form
    of each tool (by alias, as the client receives it)."""
    found = []
    for tool in tools:
        wire = tool.model_dump(by_alias=True, exclude_none=True)
        schema = wire.get("inputSchema") or {}
        found += [
            f"{tool.name}: {key}"
            for key in COMBINATORS
            if key in schema
        ]
    return found


def _seeded(base: list[ToolSpec], key: str) -> list[ToolSpec]:
    """``base`` with ``key`` added at the top of wiki_get's schema."""
    victim = next(s for s in base if s.tool.name == "wiki_get")
    schema = dict(victim.tool.input_schema)
    schema[key] = [{"required": ["page_name"]}, {"required": ["page"]}]
    seeded = ToolSpec(
        tool=victim.tool.model_copy(update={"input_schema": schema}),
        permissions=victim.permissions,
        handler=victim.handler,
    )
    return [seeded if s is victim else s for s in base]


@pytest.mark.parametrize(
    "with_instance", [True, False], ids=["instance", "no-instance"]
)
def test_no_served_schema_has_a_top_level_combinator(with_instance):
    specs = _pipeline(with_instance)
    tools = _served_tools(specs)
    # Every registered tool was served, so none escaped the check.
    assert sorted(t.name for t in tools) == sorted(
        s.tool.name for s in specs
    )
    assert len(tools) == len(ALL_SPECS) + 1
    assert _top_level_combinators(tools) == []


def test_the_two_pipeline_shapes_differ():
    """Only the default shape advertises ``instance``, so the two
    parametrised rows above really cover both."""
    assert all(
        "instance" in s.tool.input_schema["properties"]
        for s in _pipeline(with_instance=True)
    )
    assert not any(
        "instance" in s.tool.input_schema["properties"]
        for s in _pipeline(with_instance=False)
    )


@pytest.mark.parametrize("key", COMBINATORS)
def test_the_gate_fires_on_a_seeded_combinator(key):
    """Seeded-defect-first: a tool whose schema carries the combinator at
    the top level is reported, through the same served path."""
    specs = _seeded(_pipeline(with_instance=True), key)
    assert _top_level_combinators(_served_tools(specs)) == [
        f"wiki_get: {key}"
    ]


def test_served_tools_leaves_the_sdk_tool_cache_as_it_found_it():
    """A seeded listing must not leave its schema in the SDK server's tool
    cache, where a later in-process call_tool would validate against it."""
    cache = server_module.server._tool_cache
    sentinel = types.Tool(
        name="sentinel",
        input_schema={"type": "object", "properties": {}},
    )
    cache["sentinel"] = sentinel
    try:
        before = dict(cache)
        _served_tools(_seeded(_pipeline(with_instance=True), "allOf"))
        assert cache == before
    finally:
        cache.pop("sentinel", None)
