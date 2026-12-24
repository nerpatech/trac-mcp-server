"""A running tool call outlives its connection, as in ``mcp`` 1.26, and
only a client's ``notifications/cancelled`` stops it (Trac
/trac_mcp_server #343).

``handle_call_tool`` is replaced by a slow stand-in that records how it
ended and whose request it saw after the wait.
"""

import asyncio
import contextlib
import http.client
import json
import logging
import threading
import time

import anyio
import mcp.server.stdio
import mcp.types as types
import pytest
from mcp.shared.message import SessionMessage

from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.instances import caller_identity, current_request
from trac_mcp_server.mcp import server as server_module

from .test_http_request_context import ALICE, BOB, _served, _session_for
from .wire_harness import (
    INITIALIZE,
    free_port,
    http_request,
    modern,
    open_session,
    rpc,
    running_app,
    served_globals,
)

SLEEP = 0.5
BOUND = 5
CALL = {"name": "ping", "arguments": {}}


class _SlowCalls:
    """Stands in for ``handle_call_tool``."""

    def __init__(self):
        self.started = threading.Semaphore(0)
        self.ended = threading.Semaphore(0)
        self.outcomes: list[tuple] = []

    async def __call__(self, name, arguments):
        self.started.release()
        try:
            await asyncio.sleep(SLEEP)
        except asyncio.CancelledError:
            self.outcomes.append(("cancelled", None, None))
            self.ended.release()
            raise
        request = current_request.get()
        identity = caller_identity()
        self.outcomes.append(
            (
                "finished",
                request and request.headers.get("mcp-session-id"),
                identity and identity.name,
            )
        )
        self.ended.release()
        return types.CallToolResult(content=[])


@pytest.fixture
def slow(monkeypatch) -> _SlowCalls:
    calls = _SlowCalls()
    monkeypatch.setattr(server_module, "handle_call_tool", calls)
    return calls


@contextlib.contextmanager
def _served_app(**settings):
    server_config = ServerConfig(
        transport="http",
        host="127.0.0.1",
        port=free_port(),
        **settings,
    )
    with served_globals(), running_app(server_config) as port:
        yield port


def _start_call(port, session) -> threading.Thread:
    """``tools/call`` in a thread. What the client gets back once its
    session is gone or the call is cancelled is not under test."""

    def call():
        with contextlib.suppress(Exception):
            http_request(port, rpc("tools/call", CALL, 7), session)

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    return thread


def _delete(port, session) -> None:
    status, _, _ = http_request(port, headers=session, method="DELETE")
    assert status == 200


def test_a_call_runs_to_its_end_when_its_session_is_deleted(slow):
    with _served_app() as port:
        _, session = open_session(port)
        thread = _start_call(port, session)
        assert slow.started.acquire(timeout=BOUND)
        _delete(port, session)
        assert slow.ended.acquire(timeout=BOUND)
        thread.join(BOUND)
    assert slow.outcomes == [
        ("finished", session["mcp-session-id"], None)
    ]


def test_notifications_cancelled_still_stops_the_call(slow):
    """Also pins the SDK's private ``cancel_requested``, which is how the
    server tells this from a closed connection."""
    with _served_app() as port:
        _, session = open_session(port)
        thread = _start_call(port, session)
        assert slow.started.acquire(timeout=BOUND)
        status, _, _ = http_request(
            port,
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 7},
            },
            session,
        )
        assert status == 202
        assert slow.ended.acquire(timeout=BOUND)
        thread.join(BOUND)
    assert slow.outcomes == [("cancelled", None, None)]


def test_a_modern_call_runs_to_its_end_when_its_client_leaves(
    slow, caplog
):
    """On 2026-07-28 over HTTP closing the response stream is also how a
    client cancels; the two cannot be told apart (#344)."""
    caplog.set_level(logging.INFO, logger=server_module.__name__)
    message, headers = modern("tools/call", CALL, 7)
    with _served_app(modern_protocol=True) as port:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(
            "POST",
            "/mcp",
            body=json.dumps(message),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **headers,
            },
        )
        assert slow.started.acquire(timeout=BOUND)
        conn.close()
        assert slow.ended.acquire(timeout=BOUND)
    assert slow.outcomes == [("finished", None, None)]
    # The server did see the client leave, before the call ended.
    assert "the call runs to its end" in caplog.text


def test_each_call_keeps_its_callers_identity(slow):
    with _served() as port:
        sessions = [_session_for(port, t) for t in (ALICE, BOB)]
        threads = [_start_call(port, s) for s in sessions]
        for _ in sessions:
            assert slow.started.acquire(timeout=BOUND)
        for session in sessions:
            _delete(port, session)
        for _ in sessions:
            assert slow.ended.acquire(timeout=BOUND)
        for thread in threads:
            thread.join(BOUND)
    assert sorted(slow.outcomes) == sorted(
        ("finished", s["mcp-session-id"], name)
        for s, name in zip(sessions, ("alice", "bob"), strict=True)
    )


def _message(message: dict) -> SessionMessage:
    return SessionMessage(
        types.jsonrpc_message_adapter.validate_python(message)
    )


def test_stdio_returns_only_after_the_running_call(slow, monkeypatch):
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
        serving = asyncio.ensure_future(server_module._run_stdio())
        with from_server:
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
            await to_server.send(_message(rpc("tools/call", CALL, 7)))
            deadline = time.monotonic() + BOUND
            while not slow.started.acquire(blocking=False):
                assert time.monotonic() < deadline, "call not started"
                await asyncio.sleep(0.01)
            to_server.close()
            await asyncio.wait_for(serving, BOUND)
            # Read before the loop ends, which would cancel a leftover.
            return list(slow.outcomes)

    with served_globals():
        outcomes = anyio.run(main)
    assert outcomes == [("finished", None, None)]
