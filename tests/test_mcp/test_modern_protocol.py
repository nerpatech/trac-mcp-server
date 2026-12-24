"""Protocol 2026-07-28 with ``server.modern_protocol`` on (Trac
/trac_mcp_server #344): no handshake and no session, over HTTP and stdio.

What the two protocols share is tested in ``test_http_request_context.py``,
which runs on both; the body limits in ``test_http_body_limits.py``.
"""

import asyncio
import contextlib
import os
import sys
import time
from pathlib import Path

import anyio
import mcp.server.stdio
import mcp.types as types
import pytest
from mcp.client import Client
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.message import SessionMessage

from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.core.client import TracClient
from trac_mcp_server.mcp import server as server_module
from trac_mcp_server.mcp.tools import ALL_SPECS

from .test_call_outlives_connection import _SlowCalls
from .test_http_request_context import (
    ALICE,
    BOB,
    STATIC,
    _Protocol,
    _request,
    _who,
    protocol,  # noqa: F401  (fixture)
)
from .wire_harness import (
    ENVELOPE,
    INITIALIZE,
    MODERN,
    free_port,
    http_request,
    modern,
    open_session,
    rpc,
    running_app,
    served_globals,
)

REPO = Path(__file__).resolve().parents[2]
BOUND = 5


@pytest.fixture(autouse=True)
def _answer_with_url(monkeypatch):
    monkeypatch.setattr(
        TracClient,
        "validate_connection",
        lambda self: f"{_who(self)} at {self.config.trac_url}",
    )


def _tool(port, session, token, name, arguments, request_id=1) -> dict:
    status, answer = _request(
        port,
        session,
        token,
        "tools/call",
        {"name": name, "arguments": arguments},
        request_id,
    )
    assert status == 200, (status, answer)
    return answer["result"]


def _text(result: dict) -> str:
    return result["content"][0]["text"]


def _listed(port, session, token) -> list[str]:
    status, answer = _request(
        port, session, token, "tools/list", None, 1
    )
    assert status == 200, (status, answer)
    return [tool["name"] for tool in answer["result"]["tools"]]


@contextlib.contextmanager
def _app(**settings):
    """The production server over HTTP with a fake Trac client and no
    authentication. Yields the port."""
    server_config = ServerConfig(
        transport="http",
        host="127.0.0.1",
        port=free_port(),
        modern_protocol=True,
        **settings,
    )
    with (
        served_globals() as instances,
        running_app(server_config) as port,
    ):
        yield port, instances


def _ask(port, method, params=None, request_id=1) -> tuple:
    message, headers = modern(method, params, request_id)
    status, response_headers, answer = http_request(
        port, message, headers
    )
    return status, response_headers, answer


def test_discover_offers_the_modern_version():
    with _app() as (port, _):
        status, headers, answer = _ask(port, "server/discover")
        assert status == 200, answer
        assert MODERN in answer["result"]["supportedVersions"]
        assert "mcp-session-id" not in headers


@pytest.mark.parametrize("version", [MODERN, "1999-01-01"])
def test_initialize_with_a_modern_header_is_the_handshake(version):
    """As with the setting off: a real 2026-07-28 request carries
    ``Mcp-Method``, which this one does not."""
    with _app() as (port, _):
        status, headers, answer = http_request(
            port, INITIALIZE, {"mcp-protocol-version": version}
        )
        assert status == 200, answer
        assert answer["result"]["protocolVersion"] == "2025-11-25"
        assert headers["mcp-session-id"]


@pytest.mark.parametrize(
    "version, code", [(MODERN, -32020), ("1999-01-01", -32020)]
)
def test_without_mcp_method_the_sdk_refuses(version, code):
    """The body reaches the SDK again after the gate has read it: its
    rejection is about the headers, not about a body that will not
    parse."""
    message, headers = modern("tools/list")
    del headers["mcp-method"]
    headers["mcp-protocol-version"] = version
    with _app() as (port, _):
        status, response_headers, answer = http_request(
            port, message, headers
        )
        assert status == 400, answer
        assert answer["error"]["code"] == code, answer
        assert "mcp-session-id" not in response_headers


def test_disabled_tools_hides_a_tool():
    disabled = ["wiki_get"]
    server_config = ServerConfig(disabled_tools=disabled)
    with _app(disabled_tools=disabled) as (port, _):
        server_module.set_registry(
            server_module.build_registry(
                server_module.advertised_specs(server_config, []),
                None,
                server_config,
            )
        )
        status, _, answer = _ask(port, "tools/list")
        names = [tool["name"] for tool in answer["result"]["tools"]]
        assert "wiki_get" not in names
        assert len(names) == len(ALL_SPECS)
        status, _, answer = _ask(
            port,
            "tools/call",
            {"name": "wiki_get", "arguments": {"page_name": "A"}},
        )
        assert status == 200, answer
        assert answer["result"]["isError"] is True
        assert "unknown_tool" in _text(answer["result"])


def test_the_instance_argument_routes(protocol: _Protocol):  # noqa: F811
    with protocol.served() as port:
        session = protocol.session(port, ALICE)
        default = _tool(port, session, ALICE, "ping", {})
        assert "alice-u at http://trac.invalid/env\n" in _text(default)
        other = _tool(
            port, session, ALICE, "ping", {"instance": "/other"}
        )
        assert "alice-u at http://trac.invalid/other\n" in _text(other)
        assert "[instance: /other (explicit)]" in str(other["content"])


def _record_fetches(monkeypatch) -> list[tuple[str, list[str]]]:
    """Each wiki search refresh: whose client, and the pages it read."""
    fetches: list[tuple[str, list[str]]] = []

    def fetch(self, names):
        fetches.append((_who(self), list(names)))
        return {name: (1, "t", "needle text") for name in names}

    monkeypatch.setattr(
        TracClient,
        "get_recent_wiki_changes",
        lambda self, *a, **k: [
            {"name": "Page", "version": 1, "lastModified": "t"}
        ],
    )
    monkeypatch.setattr(TracClient, "_fetch_wiki_pages", fetch)
    return fetches


@pytest.mark.parametrize(
    "oidc, tokens",
    [(False, [ALICE, BOB, STATIC]), (True, ["oidc-one", "oidc-two"])],
    ids=["identities", "oidc"],
)
def test_the_wiki_search_cache_is_per_client(
    protocol: _Protocol,  # noqa: F811
    monkeypatch,
    oidc,
    tokens,
):
    """Shared by one caller's requests, never by two callers, on either
    protocol."""
    fetches = _record_fetches(monkeypatch)
    with protocol.served(oidc=oidc) as port:
        for token in tokens:
            for _ in range(2):
                # A new session each time, where there are sessions.
                session = protocol.session(port, token)
                result = _tool(
                    port,
                    session,
                    token,
                    "wiki_search",
                    {"query": "needle"},
                )
                assert "Page" in str(result["content"]), result
    who = {ALICE: "alice-u", BOB: "bob-u", STATIC: "default"}
    assert fetches == [
        (who.get(token, token), names)
        for token in tokens
        for names in (["Page"], [])
    ]


def test_a_tool_call_does_not_list_the_tools(monkeypatch):
    """The SDK's 2026-07-28 path asks for the called tool's schema; without
    ``get_tool_input_schema`` it runs the whole ``tools/list`` handler."""
    listed: list[None] = []
    original = server_module.handle_list_tools

    async def counted():
        listed.append(None)
        return await original()

    monkeypatch.setattr(server_module, "handle_list_tools", counted)
    with _app() as (port, _):
        status, _, answer = _ask(
            port,
            "tools/call",
            {
                "name": "wiki_get",
                "arguments": {"page_name": "WikiStart"},
            },
        )
        assert (status, answer["result"]["isError"]) == (200, False)
        assert listed == []


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("ping", {}),
        ("wiki_get", {"page_name": "WikiStart"}),
        ("no_such_tool", {}),
        ("wiki_get", {"bad": 1}),
        ("wiki_get", {"page_name": "A", "instance": "nope"}),
    ],
    ids=[
        "ping",
        "read",
        "unknown-tool",
        "bad-argument",
        "bad-instance",
    ],
)
def test_results_and_errors_equal_the_handshake_ones(name, arguments):
    params = {"name": name, "arguments": arguments}
    with _app() as (port, _):
        _, session = open_session(port)
        status, _, old = http_request(
            port, rpc("tools/call", params, 9), session
        )
        assert status == 200, old
        status, _, new = _ask(port, "tools/call", params, 9)
        assert status == 200, new
    result = dict(new["result"])
    assert result.pop("resultType") == "complete"
    result.pop("_meta", None)
    assert {**new, "result": result} == old


# -- stdio ---------------------------------------------------------------

_STDIO_SERVER = """
import asyncio, sys
sys.path.insert(0, {tests!r})
from test_mcp.wire_harness import served_globals
from trac_mcp_server.mcp import server

with served_globals():
    asyncio.run(server._run_stdio(modern=True))
"""


def _stdio_parameters() -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-c", _STDIO_SERVER.format(tests=str(REPO / "tests"))],
        env={**os.environ, "PYTHONPATH": str(REPO / "src")},
    )


def test_a_negotiating_client_gets_the_modern_version_over_stdio():
    async def body():
        with anyio.fail_after(60):
            async with Client(_stdio_parameters()) as client:
                assert client.protocol_version == MODERN
                result = await client.call_tool("ping", {})
                assert not result.is_error, result.content

    anyio.run(body)


def test_a_legacy_client_keeps_the_handshake_over_stdio():
    async def body():
        with anyio.fail_after(60):
            async with stdio_client(_stdio_parameters()) as (
                read,
                write,
            ):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    assert init.protocol_version == "2025-11-25"
                    result = await session.call_tool("ping", {})
                    assert not result.is_error, result.content

    anyio.run(body)


def _message(message: dict) -> SessionMessage:
    return SessionMessage(
        types.jsonrpc_message_adapter.validate_python(message)
    )


def _stdio_run(monkeypatch, is_modern: bool, then) -> list:
    """``_run_stdio`` over memory streams with a slow call running:
    ``then(to_server, serving, slow)`` drives the rest. Returns the call's
    outcomes."""
    slow = _SlowCalls()
    monkeypatch.setattr(server_module, "handle_call_tool", slow)
    call: dict = {"name": "ping", "arguments": {}}
    if is_modern:
        call["_meta"] = ENVELOPE

    async def main():
        to_server, server_reads = anyio.create_memory_object_stream(16)
        server_writes, from_server = anyio.create_memory_object_stream(
            16
        )

        @contextlib.asynccontextmanager
        async def memory_stdio():
            yield server_reads, server_writes

        monkeypatch.setattr(
            mcp.server.stdio, "stdio_server", memory_stdio
        )
        serving = asyncio.ensure_future(
            server_module._run_stdio(modern=True)
        )
        with from_server:
            if not is_modern:
                await to_server.send(_message(INITIALIZE))
                with anyio.fail_after(BOUND):
                    await from_server.receive()
                await to_server.send(
                    _message(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/initialized",
                        }
                    )
                )
            await to_server.send(_message(rpc("tools/call", call, 7)))
            deadline = time.monotonic() + BOUND
            while not slow.started.acquire(blocking=False):
                assert time.monotonic() < deadline, "call not started"
                await asyncio.sleep(0.01)
            await then(to_server, slow)
            to_server.close()
            await asyncio.wait_for(serving, BOUND)
            # Read before the loop ends, which would cancel a leftover.
            return list(slow.outcomes)

    with served_globals():
        return anyio.run(main)


BOTH = pytest.mark.parametrize(
    "is_modern", [False, True], ids=["handshake", "modern"]
)


@BOTH
def test_stdio_returns_only_after_the_running_call(
    monkeypatch, is_modern
):
    async def then(to_server, slow):
        pass

    outcomes = _stdio_run(monkeypatch, is_modern, then)
    assert outcomes == [("finished", None, None)]


@BOTH
def test_notifications_cancelled_stops_a_call_over_stdio(
    monkeypatch, is_modern
):
    async def then(to_server, slow):
        await to_server.send(
            _message(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": 7},
                }
            )
        )
        deadline = time.monotonic() + BOUND
        while not slow.ended.acquire(blocking=False):
            assert time.monotonic() < deadline, "call not stopped"
            await asyncio.sleep(0.01)

    outcomes = _stdio_run(monkeypatch, is_modern, then)
    assert outcomes == [("cancelled", None, None)]
