"""What a client receives for each request (Trac /trac_mcp_server #343).

The expected messages are the ones the ``mcp`` 1.26 server answered,
captured before the move to 2.x. Where 2.x answers differently and we
leave it so, the expectation says ``1.26:`` with the old answer.
"""

import pytest

from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.mcp import server as server_module

from .wire_harness import (
    free_port,
    http_request,
    open_session,
    rpc,
    running_app,
    served_globals,
)

PING_TEXT = (
    "Trac MCP server connected successfully. API version: [1, 2, 0]\n"
    "write_gate: true"
)


@pytest.fixture(scope="module")
def wire():
    with served_globals():
        with running_app(
            ServerConfig(
                transport="http", host="127.0.0.1", port=free_port()
            )
        ) as port:
            answer, session = open_session(port)

            def send(method, params=None):
                status, _, payload = http_request(
                    port, rpc(method, params), session
                )
                assert status == 200, (status, payload)
                return payload

            send.initialize = answer
            yield send


def _result(result):
    return {"jsonrpc": "2.0", "id": 1, "result": result}


def _error(code, message, **extra):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {"code": code, "message": message, **extra},
    }


def _tool_error(text):
    return _result(
        {
            "content": [{"type": "text", "text": text}],
            "isError": True,
        }
    )


def _invalid_params():
    return _error(-32602, "Invalid request parameters", data="")


def test_initialize(wire):
    assert wire.initialize == {
        "jsonrpc": "2.0",
        "id": 0,
        "result": {
            "protocolVersion": "2025-11-25",
            # 1.26 also sent "experimental": {}.
            "capabilities": {
                "resources": {
                    "subscribe": False,
                    "listChanged": False,
                },
                "tools": {"listChanged": False},
                # 1.26 had no extensions (Trac #340).
                "extensions": {
                    "io.modelcontextprotocol/skills": {
                        "directoryRead": True
                    }
                },
            },
            "serverInfo": {
                "name": "trac-mcp-server",
                "version": server_module._SERVER_VERSION,
            },
        },
    }


def test_tools_list(wire):
    answer = wire("tools/list")
    assert set(answer["result"]) == {"tools"}
    tools = {tool["name"]: tool for tool in answer["result"]["tools"]}
    assert len(tools) == len(answer["result"]["tools"])
    for tool in tools.values():
        assert set(tool) == {
            "name",
            "description",
            "inputSchema",
            "annotations",
        }
        assert set(tool["annotations"]) <= {
            "readOnlyHint",
            "destructiveHint",
            "idempotentHint",
            "openWorldHint",
        }
    ping = tools["ping"]
    assert ping["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
    assert ping["inputSchema"]["type"] == "object"
    assert ping["inputSchema"]["additionalProperties"] is False


def test_resources_list(wire):
    assert wire("resources/list") == _result(
        {
            "resources": [
                {
                    "name": "Wiki Page Index",
                    "uri": "trac://wiki/_index",
                    "description": (
                        "List all wiki pages in a hierarchical tree "
                        "structure. Use this to discover available "
                        "pages before reading them."
                    ),
                    "mimeType": "text/plain",
                },
                # The skill's files (Trac #340).
                {
                    "name": "trac-tickets",
                    "uri": "skill://trac-tickets/SKILL.md",
                    "description": (
                        "Create, update, comment on and close Trac "
                        "tickets, and write wiki pages, with the "
                        "trac-mcp-server tools: the close action, "
                        "conflict tokens, sending long text from a "
                        "file, trac-mcp commands, TracWiki syntax. Use "
                        "before the first Trac write in a session."
                    ),
                    "mimeType": "text/markdown",
                },
                {
                    "name": (
                        "trac-tickets/references/tracwiki-syntax.md"
                    ),
                    "uri": (
                        "skill://trac-tickets/references/"
                        "tracwiki-syntax.md"
                    ),
                    "mimeType": "text/markdown",
                },
            ]
        }
    )


def test_resource_templates_list(wire):
    assert wire("resources/templates/list") == _result(
        {
            "resourceTemplates": [
                {
                    "name": "Wiki Page",
                    "uriTemplate": "trac://wiki/{page_name}",
                    "description": (
                        "Read a wiki page by name, as stored: "
                        "TracWiki, byte-for-byte. Query param: "
                        "version=N (specific version). Example: "
                        "trac://wiki/WikiStart?version=5"
                    ),
                    "mimeType": "text/plain",
                }
            ]
        }
    )


def test_read_resource(wire):
    assert wire(
        "resources/read", {"uri": "trac://wiki/_index"}
    ) == _result(
        {
            "contents": [
                {
                    "uri": "trac://wiki/_index",
                    "mimeType": "text/plain",
                    "text": "# Wiki Pages\n\nWikiStart",
                }
            ]
        }
    )


def test_read_resource_normalises_the_uri(wire):
    answer = wire(
        "resources/read", {"uri": "trac://wiki/A B/Ü?format=x"}
    )
    (content,) = answer["result"]["contents"]
    assert content["uri"] == "trac://wiki/A%20B/%C3%9C?format=x"
    assert content["text"].startswith("Error (validation_error)")


@pytest.mark.parametrize(
    "uri, message",
    [
        ("http://wiki/WikiStart", "Unsupported URI scheme: http"),
        ("trac://ticket/1", "Unknown resource type: ticket"),
    ],
)
def test_read_resource_refusals(wire, uri, message):
    assert wire("resources/read", {"uri": uri}) == _error(0, message)


@pytest.mark.parametrize(
    "params", [{"uri": "not a url"}, {"uri": ""}, {}, None]
)
def test_read_resource_invalid_params(wire, params):
    assert wire("resources/read", params) == _invalid_params()


def _call(wire, name, arguments=None):
    params = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    return wire("tools/call", params)


@pytest.mark.parametrize("arguments", [{}, None])
def test_call(wire, arguments):
    text = PING_TEXT
    assert _call(wire, "ping", arguments) == _result(
        {
            "content": [
                {"type": "text", "text": text},
                {
                    "type": "text",
                    "text": "[instance: /env (server_default)]",
                },
            ],
            "structuredContent": {
                "message": text,
                "api_version": [1, 2, 0],
                "write_gate": True,
                "instance": "/env",
                "instance_source": "server_default",
            },
            "isError": False,
        }
    )


@pytest.mark.parametrize("arguments", [{}, {"zzz": 1}])
def test_call_unknown_tool(wire, arguments):
    assert _call(wire, "nope", arguments) == _tool_error(
        "Error (unknown_tool): Unknown tool: nope\n\n"
        "Action: Use list_tools to see available tools."
    )


@pytest.mark.parametrize(
    "name, arguments, message",
    [
        ("ticket_get", {}, "'ticket_id' is a required property"),
        (
            "ping",
            {"zzz": 1},
            "Additional properties are not allowed ('zzz' was "
            "unexpected)",
        ),
        (
            "ticket_get",
            {"ticket_id": "abc"},
            "'abc' is not of type 'integer'",
        ),
        ("ping", {"instance": 5}, "5 is not of type 'string'"),
    ],
)
def test_call_invalid_arguments(wire, name, arguments, message):
    assert _call(wire, name, arguments) == _tool_error(
        f"Input validation error: {message}"
    )


@pytest.mark.parametrize(
    "params",
    [{}, {"name": 5}, {"name": "ping", "arguments": []}],
)
def test_call_invalid_params(wire, params):
    assert wire("tools/call", params) == _invalid_params()


def test_handler_that_raises_is_a_tool_error(wire, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(server_module, "_resolve_client", boom)
    assert _call(wire, "ping", {}) == _tool_error("boom")


def test_read_that_raises_is_a_json_rpc_error(wire, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(server_module, "_resolve_client", boom)
    assert wire(
        "resources/read", {"uri": "trac://wiki/WikiStart"}
    ) == _error(0, "boom")


def test_list_that_raises_is_a_json_rpc_error(wire, monkeypatch):
    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(server_module, "_wiki_resources_served", boom)
    assert wire("resources/list") == _error(0, "boom")


@pytest.mark.parametrize(
    "method",
    ["foo/bar", "server/discover"],
)
def test_unknown_method(wire, method):
    # 1.26: -32602 "Invalid request parameters", data "".
    assert wire(method) == _error(
        -32601, "Method not found", data=method
    )


@pytest.mark.parametrize(
    "method, params",
    [
        ("prompts/list", None),
        ("logging/setLevel", {"level": "info"}),
        ("resources/subscribe", {"uri": "trac://wiki/X"}),
    ],
)
def test_unhandled_method(wire, method, params):
    # 1.26 sent no "data".
    assert wire(method, params) == _error(
        -32601, "Method not found", data=method
    )


def test_ping(wire):
    assert wire("ping") == _result({})


def test_hidden_tool_is_unknown_without_validation():
    with served_globals(read_only=True):
        with running_app(
            ServerConfig(
                transport="http", host="127.0.0.1", port=free_port()
            )
        ) as port:
            _, session = open_session(port)
            _, _, answer = http_request(
                port,
                rpc(
                    "tools/call",
                    {"name": "ticket_create", "arguments": {}},
                ),
                session,
            )
    assert answer == _tool_error(
        "Error (unknown_tool): Unknown tool: ticket_create\n\n"
        "Action: Use list_tools to see available tools."
    )
