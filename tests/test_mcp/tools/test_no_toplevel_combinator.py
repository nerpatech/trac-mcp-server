"""Gate for Trac /trac_mcp_server #313: no advertised tool ``inputSchema``
carries ``anyOf``, ``oneOf`` or ``allOf`` at its top level.

The Anthropic Messages API refuses a whole request when any tool in it has
such a schema ("input_schema does not support oneOf, allOf, or anyOf at the
top level"), so one offending tool breaks every call of a client that
forwards the full MCP tool list. #97's ``with_page_alias()`` added a
top-level ``anyOf`` to 13 ``wiki_*`` tools; this test holds every tool the
server advertises, so the class of bug cannot come back through another
alias or schema transform.

The tool list is the one ``tools/list`` serves: the schema pipeline
``server.py``'s startup applies (page alias, ``instance`` parameter, strict
schema) over ``[PING_SPEC] + ALL_SPECS``, built into the registry with no
filter, and listed through the MCP SDK's own ``tools/list`` request handler.
Both shapes of the pipeline are covered: with the ``instance`` parameter
(the default) and without it (http with OIDC per-user auth).
"""

import asyncio

import mcp.types as types
import pytest

from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.mcp import server as server_module
from trac_mcp_server.mcp.server import PING_SPEC, build_registry
from trac_mcp_server.mcp.tools import ALL_SPECS
from trac_mcp_server.mcp.tools.registry import (
    ToolSpec,
    with_instance_param,
    with_page_alias,
    with_strict_schema,
)

COMBINATORS = ("anyOf", "oneOf", "allOf")


def _pipeline(with_instance: bool) -> list[ToolSpec]:
    specs = with_page_alias([PING_SPEC] + ALL_SPECS)
    if with_instance:
        specs = with_instance_param(specs, ["/trac_test"])
    return with_strict_schema(specs)


def _served_tools(specs: list[ToolSpec]) -> list[types.Tool]:
    """The tools ``tools/list`` answers with, over ``specs``, through the
    SDK's request handler (so whatever it does to a tool is included)."""
    previous = server_module._registry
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


@pytest.mark.parametrize("key", COMBINATORS)
def test_the_gate_fires_on_a_seeded_combinator(key):
    """Seeded-defect-first: a tool whose schema carries the combinator at
    the top level is reported, through the same served path."""
    base = _pipeline(with_instance=True)
    victim = next(s for s in base if s.tool.name == "wiki_get")
    schema = dict(victim.tool.inputSchema)
    schema[key] = [{"required": ["page_name"]}, {"required": ["page"]}]
    seeded = ToolSpec(
        tool=victim.tool.model_copy(update={"inputSchema": schema}),
        permissions=victim.permissions,
        handler=victim.handler,
    )
    specs = [seeded if s is victim else s for s in base]
    assert _top_level_combinators(_served_tools(specs)) == [
        f"wiki_get: {key}"
    ]
