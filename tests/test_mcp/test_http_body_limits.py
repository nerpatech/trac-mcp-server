"""Request body limits of the streamable HTTP endpoint (Trac
/trac_mcp_server #355): 413 over ``max(4 MiB, 3 * max_inline_bytes + 1
MiB)``, 64 KiB without a session and for ``initialize``, and a session
keeps no large message after answering it."""

import base64
import gc
import http.client
import json
import time
from contextlib import contextmanager

import pytest
from mcp_types import JSONRPCNotification, JSONRPCRequest

import trac_mcp_server.mcp.http_app as http_app
from tests.test_mcp.wire_harness import (
    INITIALIZE,
    free_port,
    http_request,
    open_session,
    rpc,
    running_app,
    served_globals,
)
from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.mcp.tools import file_io

KIB = 1024
MIB = 1024 * KIB
SMALL_LIMIT = 64 * KIB
# Small enough that the 4 MiB floor is the limit.
TINY_INLINE = 1000
FLOOR = 4 * MIB
# Large enough that three times it, plus 1 MiB, is the limit (7 MiB).
INLINE = 2 * MIB
MARKER = "keep-me-355"
LARGE = MARKER + "y" * (100 * KIB)


@contextmanager
def _serving(max_inline_bytes: int = TINY_INLINE, **settings):
    """Yields ``(port, instances, session managers)``."""
    config = ServerConfig(
        transport="http",
        host="127.0.0.1",
        port=free_port(),
        max_inline_bytes=max_inline_bytes,
        **settings,
    )
    made = []

    class Recording(http_app.StreamableHTTPSessionManager):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    before = file_io.get_file_access(), file_io.get_max_inline_bytes()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            http_app, "StreamableHTTPSessionManager", Recording
        )
        file_io.set_file_access("off", max_inline_bytes)
        try:
            with (
                served_globals() as instances,
                running_app(config) as port,
            ):
                yield port, instances, made
        finally:
            file_io.set_file_access(*before)


def _padded(message: dict, size: int) -> str:
    """``message`` as JSON of exactly ``size`` bytes."""
    text = json.dumps(message)
    return text + " " * (size - len(text))


def _ping(port: int, session: dict[str, str]) -> int:
    return http_request(port, rpc("ping"), session)[0]


def _large_initialize() -> dict:
    params = {
        **INITIALIZE["params"],
        "clientInfo": {"name": LARGE, "version": "1"},
    }
    return {**INITIALIZE, "params": params}


@pytest.mark.parametrize(
    "max_inline_bytes, limit",
    [(5 * MIB, 16 * MIB), (TINY_INLINE, FLOOR), (MIB, FLOOR)],
)
def test_the_limit_formula(max_inline_bytes, limit):
    from trac_mcp_server.mcp.body_limits import request_body_limit

    assert request_body_limit(max_inline_bytes) == limit


def test_over_the_limit_is_413_and_the_session_goes_on():
    with _serving() as (port, _, _):
        _, session = open_session(port)
        at_limit = _padded(rpc("ping"), FLOOR)
        assert http_request(port, at_limit, session)[0] == 200
        status, _, _ = http_request(port, at_limit + " ", session)
        assert status == 413
        assert _ping(port, session) == 200


def test_a_chunked_body_over_the_limit_is_413():
    with _serving() as (port, _, _):
        _, session = open_session(port)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request(
                "POST",
                "/mcp",
                body=iter([b" " * MIB] * 4 + [b" "]),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    **session,
                },
                encode_chunked=True,
            )
            assert conn.getresponse().status == 413
        finally:
            conn.close()
        assert _ping(port, session) == 200


@pytest.mark.parametrize(
    "headers", [{}, {"mcp-protocol-version": "2026-07-28"}]
)
def test_a_large_body_without_a_session_opens_none(headers):
    with _serving() as (port, _, made):
        status, response_headers, _ = http_request(
            port, _large_initialize(), headers
        )
        assert status == 413
        assert "mcp-session-id" not in response_headers
        assert made[0]._server_instances == {}
        # One byte over, and exactly at the limit.
        over = _padded(INITIALIZE, SMALL_LIMIT + 1)
        assert http_request(port, over, headers)[0] == 413
        at_limit = _padded(INITIALIZE, SMALL_LIMIT)
        assert http_request(port, at_limit, headers)[0] == 200
        assert len(made[0]._server_instances) == 1


@pytest.mark.parametrize("method", ["initialize", "\\u0069nitialize"])
def test_a_large_initialize_inside_a_session_is_413(method):
    with _serving() as (port, _, _):
        _, session = open_session(port)
        body = json.dumps(_large_initialize()).replace(
            '"initialize"', f'"{method}"'
        )
        assert method in body
        assert http_request(port, body, session)[0] == 413
        assert _ping(port, session) == 200


@pytest.mark.parametrize("session", [{}, {"mcp-session-id": "made-up"}])
def test_an_unauthenticated_oversized_request_is_401(session):
    with _serving(auth_token="secret") as (port, _, _):
        status, _, _ = http_request(
            port, " " * (FLOOR + 1), dict(session)
        )
        assert status == 401


def _call(port: int, session: dict, name: str, arguments: dict) -> dict:
    status, _, answer = http_request(
        port,
        rpc("tools/call", {"name": name, "arguments": arguments}),
        session,
    )
    assert status == 200, (status, answer)
    assert not answer["result"].get("isError"), answer
    return answer


@pytest.mark.parametrize("wrapped", [False, True])
def test_an_attachment_of_max_inline_bytes_uploads(wrapped):
    payload = bytes(range(256)) * (INLINE // 256)
    encode = base64.encodebytes if wrapped else base64.b64encode
    with _serving(INLINE) as (port, instances, _):
        _, session = open_session(port)
        _call(
            port,
            session,
            "ticket_attachment_put",
            {
                "ticket_id": 1,
                "filename": "a.bin",
                "content_base64": encode(payload).decode("ascii"),
            },
        )
        put = instances.get_client(None).put_ticket_attachment
        assert put.call_args.args[3].data == payload


def test_escaped_text_of_max_inline_bytes_passes_the_limit():
    """``json.dumps`` sends each 2-byte Cyrillic letter as 6 bytes."""
    content = ("ж" * 39 + "\n") * (INLINE // 79) + "a" * (INLINE % 79)
    assert len(content.encode("utf-8")) == INLINE
    with _serving(INLINE) as (port, instances, _):
        client = instances.get_client(None)
        client.put_wiki_page.return_value = {"version": 4}
        _, session = open_session(port)
        arguments = {
            "page_name": "WikiStart",
            "content": content,
            "format": "tracwiki",
        }
        assert len(json.dumps(arguments)) > FLOOR
        _call(port, session, "wiki_file_push", arguments)
        stored = client.put_wiki_page.call_args.args[1]
        assert len(stored) >= len(content) - 1


def _held() -> bool:
    """True while a parsed message carrying ``MARKER`` is alive."""
    gc.collect()
    return any(
        isinstance(o, (JSONRPCRequest, JSONRPCNotification))
        and MARKER in str(o.params)
        for o in gc.get_objects()
    )


def _freed() -> bool:
    deadline = time.monotonic() + 5
    while _held():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


PING = rpc("ping", {"_meta": {"x": LARGE}})
NOTIFICATION = {
    "jsonrpc": "2.0",
    "method": "notifications/initialized",
    "params": {"_meta": {"x": LARGE}},
}


@pytest.mark.parametrize(
    "message, status", [(PING, 200), (NOTIFICATION, 202)]
)
def test_a_session_keeps_no_large_message(message, status):
    with _serving() as (port, _, _):
        _, session = open_session(port)
        assert http_request(port, message, session)[0] == status
        assert _freed()
        assert _ping(port, session) == 200


def _wrap_handle_request(monkeypatch, after) -> list[int]:
    """Record each request's body size; ``after(size)`` runs once the
    session manager is done with it."""
    sizes: list[int] = []
    manager = http_app.StreamableHTTPSessionManager
    real = manager.handle_request

    async def handle_request(self, scope, receive, send):
        size = int(dict(scope["headers"]).get(b"content-length", 0))
        sizes.append(size)
        await real(self, scope, receive, send)
        after(size)

    monkeypatch.setattr(manager, "handle_request", handle_request)
    return sizes


def test_a_handler_that_raises_leaves_no_large_message(monkeypatch):
    def after(size):
        if size > SMALL_LIMIT:
            raise RuntimeError("handler failed")

    with _serving() as (port, _, _):
        _, session = open_session(port)
        _wrap_handle_request(monkeypatch, after)
        assert http_request(port, PING, session)[0] == 200
        assert _freed()


def test_a_small_message_gets_no_follow_up(monkeypatch):
    with _serving() as (port, _, _):
        _, session = open_session(port)
        sizes = _wrap_handle_request(monkeypatch, lambda size: None)
        assert _ping(port, session) == 200
        assert _ping(port, session) == 200
        time.sleep(0.2)
        assert len(sizes) == 2


def test_a_failed_follow_up_does_not_affect_the_client(
    monkeypatch, caplog
):
    def after(size):
        if size < 100 and len(sizes) == 2:
            raise RuntimeError("follow-up failed")

    with _serving() as (port, _, _):
        _, session = open_session(port)
        sizes = _wrap_handle_request(monkeypatch, after)
        status, _, answer = http_request(port, PING, session)
        assert (status, answer["result"]) == (200, {})
        assert _freed()
        assert _ping(port, session) == 200
    assert len(sizes) == 3
    assert "follow-up failed" in caplog.text
    assert "Exception in ASGI application" not in caplog.text
