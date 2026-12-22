"""Clients stay on the handshake protocol (Trac /trac_mcp_server #343).

The HTTP refusals are what the ``mcp`` 1.26 server answered to the same
requests, captured before the move to 2.x.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import anyio
import httpx2
import pytest
from mcp.client import Client
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from trac_mcp_server.config_schema import ServerConfig

from .wire_harness import (
    INITIALIZE,
    free_port,
    http_request,
    open_session,
    rpc,
    running_app,
    served_globals,
)

MODERN = "2026-07-28"
ENVELOPE = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}
DISCOVER = rpc("server/discover", {"_meta": ENVELOPE}, 9)
SERVED = "2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25"
REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def port():
    with served_globals():
        with running_app(
            ServerConfig(
                transport="http", host="127.0.0.1", port=free_port()
            )
        ) as port:
            yield port


@pytest.fixture
def session(port):
    return open_session(port)[1]


def _refusal(message):
    return {
        "jsonrpc": "2.0",
        "id": "server-error",
        "error": {"code": -32600, "message": message},
    }


@pytest.mark.parametrize("version", [MODERN, "1999-01-01"])
@pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
def test_modern_header_without_a_session(port, version, method):
    status, headers, answer = http_request(
        port,
        DISCOVER if method == "POST" else None,
        {"mcp-protocol-version": version},
        method,
    )
    assert (status, answer) == (
        400,
        _refusal("Bad Request: Missing session ID"),
    )
    assert headers["content-type"] == "application/json"
    assert "mcp-session-id" not in headers


@pytest.mark.parametrize("version", [MODERN, "1999-01-01"])
@pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
def test_modern_header_on_a_session(port, session, version, method):
    status, headers, answer = http_request(
        port,
        DISCOVER if method == "POST" else None,
        {**session, "mcp-protocol-version": version},
        method,
    )
    assert (status, answer) == (
        400,
        _refusal(
            f"Bad Request: Unsupported protocol version: {version}. "
            f"Supported versions: {SERVED}"
        ),
    )
    assert headers["mcp-session-id"] == session["mcp-session-id"]
    # The session is untouched.
    status, _, answer = http_request(port, rpc("ping"), session)
    assert (status, answer["result"]) == (200, {})


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_modern_header_with_an_unknown_session(port, method):
    status, _, answer = http_request(
        port,
        DISCOVER if method == "POST" else None,
        {"mcp-protocol-version": MODERN, "mcp-session-id": "f" * 32},
        method,
    )
    assert (status, answer) == (404, _refusal("Session not found"))


def test_initialize_with_a_modern_header_is_the_handshake(port):
    status, headers, answer = http_request(
        port, INITIALIZE, {"mcp-protocol-version": MODERN}
    )
    assert status == 200
    assert answer["result"]["protocolVersion"] == "2025-11-25"
    assert headers["mcp-session-id"]


def test_enveloped_body_without_the_header(port, session):
    headerless = {"mcp-session-id": session["mcp-session-id"]}
    status, _, answer = http_request(port, DISCOVER, headerless)
    assert status == 200
    assert answer["error"]["code"] == -32601, answer
    assert MODERN not in json.dumps(answer)
    status, _, answer = http_request(port, DISCOVER)
    assert status == 400
    assert answer["error"]["message"] == (
        "Bad Request: Missing session ID"
    )


@pytest.mark.parametrize("requested", [MODERN, "2025-11-25"])
def test_initialize_never_answers_the_modern_version(port, requested):
    message = json.loads(json.dumps(INITIALIZE))
    message["params"]["protocolVersion"] = requested
    message["params"]["_meta"] = ENVELOPE
    answer, _ = open_session(port, message)
    assert answer["result"]["protocolVersion"] == "2025-11-25"
    assert MODERN not in json.dumps(answer)


def test_unauthenticated_modern_request_is_401():
    # Refused before any handler runs, so no globals are needed.
    with running_app(
        ServerConfig(
            transport="http",
            host="127.0.0.1",
            port=free_port(),
            auth_token="secret",
        )
    ) as port:
        status, _, _ = http_request(
            port, DISCOVER, {"mcp-protocol-version": MODERN}
        )
        assert status == 401


def test_a_foreign_origin_is_still_refused(port):
    status, _, _ = http_request(
        port,
        DISCOVER,
        {
            "mcp-protocol-version": MODERN,
            "Origin": "http://evil.invalid",
        },
    )
    assert status == 403


def test_negotiating_client_over_http(port):
    async def body():
        async with Client(f"http://127.0.0.1:{port}/mcp") as client:
            assert client.protocol_version == "2025-11-25"
            assert (await client.list_tools()).tools
            result = await client.call_tool("ping", {})
            assert not result.is_error

    anyio.run(body)


def test_legacy_client_over_http(port):
    async def body():
        async with httpx2.AsyncClient() as http:
            async with streamable_http_client(
                f"http://127.0.0.1:{port}/mcp", http_client=http
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    assert init.protocol_version == "2025-11-25"
                    result = await session.call_tool("ping", {})
                    assert not result.is_error

    anyio.run(body)


# -- stdio ---------------------------------------------------------------

_STDIO_SERVER = """
import asyncio, sys
sys.path.insert(0, {tests!r})
from test_mcp.wire_harness import served_globals
from trac_mcp_server.mcp import server

with served_globals():
    asyncio.run(server._run_stdio())
"""


def _stdio_parameters() -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=[
            "-c",
            _STDIO_SERVER.format(tests=str(REPO / "tests")),
        ],
        env={**os.environ, "PYTHONPATH": str(REPO / "src")},
    )


def test_negotiating_client_over_stdio():
    async def body():
        with anyio.fail_after(60):
            async with Client(_stdio_parameters()) as client:
                assert client.protocol_version == "2025-11-25"
                result = await client.call_tool("ping", {})
                assert not result.is_error, result.content

    anyio.run(body)


def test_legacy_client_over_stdio():
    async def body():
        with anyio.fail_after(60):
            async with stdio_client(_stdio_parameters()) as (
                read,
                write,
            ):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    assert init.protocol_version == "2025-11-25"

    anyio.run(body)


def test_discover_then_initialize_on_one_stdio_connection():
    messages = [
        DISCOVER,
        INITIALIZE,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        rpc("tools/call", {"name": "ping", "_meta": ENVELOPE}, 10),
    ]
    parameters = _stdio_parameters()
    process = subprocess.Popen(
        [parameters.command, *parameters.args],
        env=parameters.env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert process.stdin and process.stdout
    answers = []
    try:
        for message in messages:
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()
            if "id" in message:
                answers.append(json.loads(process.stdout.readline()))
        process.stdin.close()
        process.wait(timeout=30)
    finally:
        process.kill()
    discover, initialize, call = answers
    assert discover["error"]["code"] == -32601, discover
    assert initialize["result"]["protocolVersion"] == "2025-11-25"
    # 1.26 served an enveloped request on a handshake connection too.
    assert call["result"]["isError"] is False, call
    assert MODERN not in json.dumps(answers)
