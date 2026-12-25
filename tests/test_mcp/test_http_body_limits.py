"""Request body limits of the streamable HTTP endpoint (Trac
/trac_mcp_server #355): 413 over ``max(4 MiB, 3 * max_inline_bytes + 1
MiB)`` for a POST in an open session, 16 KiB for everything else and for
``initialize``; a session keeps no large message or answer; a request id
in flight is refused; an unknown session stays 404. A session also keeps
no dense message and no heavy headers, and a dense ``initialize`` is
refused (#357)."""

import asyncio
import base64
import gc
import http.client
import json
import logging
import socket
import threading
import time
import tracemalloc
import types
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from mcp.server import _streamable_http_modern
from mcp.server.streamable_http import GET_STREAM_KEY
from mcp_types import (
    JSONRPCError,
    JSONRPCNotification,
    JSONRPCRequest,
    JSONRPCResponse,
)
from starlette.requests import Request

import trac_mcp_server.mcp.http_app as http_app
from tests.test_mcp.wire_harness import (
    INITIALIZE,
    free_port,
    http_request,
    modern,
    open_session,
    rpc,
    running_app,
    served_globals,
)
from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.mcp.tools import file_io

KIB = 1024
MIB = 1024 * KIB
SMALL_LIMIT = 16 * KIB
# Small enough that the 4 MiB floor is the limit.
TINY_INLINE = 1000
FLOOR = 4 * MIB
# The default: its base64 is over a 1x limit, its escaped text over 2x.
INLINE = 5 * MIB
MARKER = "keep-me-355"
LARGE = MARKER + "y" * (100 * KIB)


@contextmanager
def _serving(max_inline_bytes: int = TINY_INLINE, **settings):
    """Yields ``(port, instances, session managers)``."""
    config = ServerConfig(
        transport="http",
        port=free_port(),
        max_inline_bytes=max_inline_bytes,
        **{"host": "127.0.0.1", **settings},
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
    """True while a message or an answer carrying ``MARKER``, or an HTTP
    request with it in a header or its query string, is alive."""
    gc.collect()
    if any(
        MARKER.encode() in value
        for o in gc.get_objects()
        if type(o) is Request
        for value in (
            o.scope.get("query_string", b""),
            *(value for _, value in o.scope["headers"]),
        )
    ):
        return True
    fields = {
        JSONRPCRequest: "params",
        JSONRPCNotification: "params",
        JSONRPCResponse: "result",
        JSONRPCError: "error",
    }
    return any(
        MARKER in f"{getattr(o, 'id', '')}{getattr(o, fields[type(o)])}"
        for o in gc.get_objects()
        if type(o) in fields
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


# Refused, and the answer repeats the name.
UNKNOWN_TOOL = rpc("tools/call", {"name": LARGE, "arguments": {}})


@pytest.mark.parametrize(
    "message, status",
    [(PING, 200), (NOTIFICATION, 202), (UNKNOWN_TOOL, 200)],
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
        sizes = _wrap_handle_request(monkeypatch, lambda _: None)
        assert _ping(port, session) == 200
        assert _ping(port, session) == 200
        time.sleep(0.2)
        assert len(sizes) == 2


def test_a_failed_follow_up_does_not_affect_the_client(
    monkeypatch, caplog
):
    def after(size):
        if len(sizes) == 2:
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


def test_each_large_request_is_followed_by_an_answered_ping(
    monkeypatch,
):
    follow_ups: list[tuple[dict, bytes]] = []
    manager = http_app.StreamableHTTPSessionManager
    real = manager.handle_request

    async def handle_request(self, scope, receive, send):
        received, sent = bytearray(), bytearray()

        async def recording_receive():
            message = await receive()
            received.extend(message.get("body", b""))
            return message

        async def recording_send(message):
            sent.extend(message.get("body", b""))
            await send(message)

        await real(self, scope, recording_receive, recording_send)
        if len(received) < SMALL_LIMIT:
            follow_ups.append((json.loads(received), bytes(sent)))

    with _serving() as (port, _, _):
        _, session = open_session(port)
        monkeypatch.setattr(manager, "handle_request", handle_request)
        requests = [
            rpc("ping", {"_meta": {"x": LARGE}}, request_id)
            for request_id in (7, 8)
        ]
        with ThreadPoolExecutor(2) as pool:
            answers = list(
                pool.map(
                    lambda body: http_request(port, body, session),
                    requests,
                )
            )
        for (status, _, answer), request_id in zip(
            answers, (7, 8), strict=True
        ):
            assert (status, answer["id"]) == (200, request_id)
        deadline = time.monotonic() + 5
        while len(follow_ups) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)

    assert len({request["id"] for request, _ in follow_ups}) == 2
    for request, response in follow_ups:
        assert request["method"] == "ping"
        assert request["id"].startswith("trac-mcp-release-")
        assert f'"id":"{request["id"]}","result"'.encode() in response


def _status_of(port: int, method: str, headers: dict, size: int) -> int:
    """The status of a request with a body of ``size`` bytes; the
    response is not read, so an SSE stream does not block."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(
            method,
            "/mcp",
            body=b" " * size,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **headers,
            },
        )
        return conn.getresponse().status
    finally:
        conn.close()


@pytest.mark.parametrize("method", ["GET", "DELETE", "PUT"])
def test_only_a_post_in_a_session_gets_the_large_limit(method):
    with _serving() as (port, _, _):
        _, session = open_session(port)
        over = SMALL_LIMIT + 1
        assert _status_of(port, method, session, over) == 413
        assert _ping(port, session) == 200


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_a_large_body_without_a_session_is_413_whatever_the_method(
    method,
):
    with _serving() as (port, _, made):
        assert _status_of(port, method, {}, SMALL_LIMIT + 1) == 413
        assert made[0]._server_instances == {}


def _record_bodies(monkeypatch) -> list[int]:
    """The size of each request body the session manager reads."""
    sizes: list[int] = []
    manager = http_app.StreamableHTTPSessionManager
    real = manager.handle_request

    async def handle_request(self, scope, receive, send):
        first = await receive()
        sizes.append(len(first.get("body", b"")))
        pending = [first]

        async def replay():
            return pending.pop() if pending else await receive()

        await real(self, scope, replay, send)

    monkeypatch.setattr(manager, "handle_request", handle_request)
    return sizes


@pytest.mark.parametrize(
    "version", ["2025-11-25", "2026-07-28"], ids=["handshake", "odd"]
)
def test_an_unknown_session_is_404_whatever_the_size(
    monkeypatch, version
):
    headers = {
        "mcp-session-id": "made-up",
        "mcp-protocol-version": version,
    }
    large = {**_large_initialize(), "pad": "y" * (10 * MIB)}
    with _serving(INLINE) as (port, _, _):
        sizes = _record_bodies(monkeypatch)
        small = http_request(port, rpc("ping"), headers)
        status, _, answer = http_request(port, large, headers)
        assert (status, answer) == (small[0], small[2])
        assert status == 404
        # The odd version is answered before the session manager, and
        # no ping follows either.
        assert all(size < KIB for size in sizes)
        assert len(sizes) == (2 if version == "2025-11-25" else 0)


def test_an_unknown_session_over_the_overall_limit_is_413():
    with _serving() as (port, _, _):
        headers = {"mcp-session-id": "made-up"}
        assert _status_of(port, "POST", headers, FLOOR + 1) == 413


def test_a_stalled_body_for_an_unknown_session_is_not_accumulated():
    from trac_mcp_server.mcp.body_limits import BodyLimiter

    class Manager:
        _server_instances: dict = {}

        async def handle_request(self, scope, receive, send):
            pass

    held: list[int] = []

    async def drive():
        sent = 0

        async def receive():
            nonlocal sent
            if sent < 8:
                sent += 1
                body = bytes(MIB)
                return {
                    "type": "http.request",
                    "body": body,
                    "more_body": True,
                }
            held.append(tracemalloc.get_traced_memory()[0] - before)
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        before = tracemalloc.get_traced_memory()[0]
        scope = {
            "type": "http",
            "method": "POST",
            "headers": [(b"mcp-session-id", b"made-up")],
        }
        limiter = BodyLimiter(Manager(), 16 * MIB)
        await limiter.handle(scope, receive, send)

    tracemalloc.start()
    try:
        asyncio.run(drive())
    finally:
        tracemalloc.stop()
    # At most the last chunk.
    assert held[0] < 2 * MIB


def _until(done) -> bool:
    deadline = time.monotonic() + 5
    while not done():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def _in_flight() -> int:
    """How many request ids are in use, in every app of this process."""
    from trac_mcp_server.mcp import body_limits

    limiter = getattr(body_limits, "BodyLimiter", ())
    gc.collect()
    return sum(
        len(o._in_flight)
        for o in gc.get_objects()
        if isinstance(o, limiter)
    )


def _handlers() -> int:
    """How many requests in a session are still served."""
    gc.collect()
    return sum(
        1
        for o in gc.get_objects()
        if isinstance(o, types.CoroutineType)
        and o.cr_code.co_name == "_handle_in_session"
        and o.cr_frame is not None
    )


@contextmanager
def _clients_gone(count: int = 1, ids: object = LARGE):
    """``count`` large calls of a slow tool, all with the id ``ids``,
    whose clients leave while the tool runs. Yields ``(port, session,
    release)``; the tool ends when ``release`` is set."""
    release = threading.Event()
    calls: list[None] = []
    gone: list[None] = []

    def slow(*args, **kwargs):
        calls.append(None)
        release.wait(30)
        raise RuntimeError("no such page")

    original = http_app._SessionManagerASGIApp.__call__

    async def watching(self, scope, receive, send):
        size = dict(scope["headers"]).get(b"content-length", 0)

        async def watched():
            message = await receive()
            if (
                message["type"] == "http.disconnect"
                and int(size) > SMALL_LIMIT
            ):
                gone.append(None)
            return message

        await original(self, scope, watched, send)

    call = rpc(
        "tools/call",
        {"name": "wiki_get", "arguments": {"page_name": "X" + LARGE}},
        ids,
    )
    with pytest.MonkeyPatch.context() as patch, _serving() as served:
        port, instances, _ = served
        patch.setattr(
            http_app._SessionManagerASGIApp, "__call__", watching
        )
        instances.get_client(None).get_wiki_page.side_effect = slow
        _, session = open_session(port)
        connections = []
        try:
            for number in range(count):
                conn = http.client.HTTPConnection(
                    "127.0.0.1", port, timeout=10
                )
                connections.append(conn)
                conn.request(
                    "POST",
                    "/mcp",
                    body=json.dumps(call),
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                        **session,
                    },
                )
                assert _until(lambda n=number: len(calls) == n + 1)
            for conn in connections:
                conn.close()
            assert _until(lambda: len(gone) == count)
            # A round trip, so the server has acted on the disconnects.
            assert _ping(port, session) == 200
            yield port, session, release
        finally:
            release.set()


def _transport_errors(caplog) -> list:
    # The slow tool's own failure is logged by design.
    return [
        r
        for r in caplog.records
        if r.levelname == "ERROR"
        and not r.name.startswith("trac_mcp_server.mcp.tools")
    ]


def test_a_late_answer_to_a_gone_client_is_not_held(caplog):
    with _clients_gone() as (_, _, release):
        release.set()
        assert _freed()
        assert _until(lambda: _handlers() == 0)
        assert _in_flight() == 0
    assert _transport_errors(caplog) == []


def test_deleting_the_session_ends_the_wait(caplog):
    with _clients_gone() as (port, session, _):
        assert _until(lambda: _in_flight() == 1)
        status, _, _ = http_request(
            port, headers=session, method="DELETE"
        )
        assert status == 200
        assert _until(lambda: _handlers() == 0)
        assert _in_flight() == 0
    assert _transport_errors(caplog) == []


def _cancel(port: int, session: dict, request_id: object) -> None:
    message = {
        "jsonrpc": "2.0",
        "method": "notifications/cancelled",
        "params": {"requestId": request_id},
    }
    assert http_request(port, message, session)[0] == 202


@pytest.mark.parametrize("request_id", [7, LARGE], ids=["7", "large"])
def test_cancelling_the_request_ends_the_wait(caplog, request_id):
    with _clients_gone(ids=request_id) as (port, session, _):
        assert _until(lambda: _in_flight() == 1)
        _cancel(port, session, request_id)
        # The tool still runs.
        assert _until(lambda: _handlers() == 0)
        assert _in_flight() == 0
        assert _freed()
        status, _, answer = http_request(
            port, rpc("ping", request_id=request_id), session
        )
        assert (status, answer["result"]) == (200, {})
    assert _transport_errors(caplog) == []


@contextmanager
def _slow_tool(max_inline_bytes: int = TINY_INLINE):
    """``wiki_get`` of page ``N`` waits for ``release[N]`` and returns its
    ``content[N]``. Yields ``(port, session, calls, release, content)``."""
    release = {name: threading.Event() for name in "ab"}
    content = {name: f"= {name} =\n" for name in "ab"}
    calls: list[str] = []

    def get_wiki_page(name, *args, **kwargs):
        calls.append(name)
        release[name].wait(30)
        return content[name]

    with _serving(max_inline_bytes) as (port, instances, _):
        client = instances.get_client(None)
        client.get_wiki_page.side_effect = get_wiki_page
        _, session = open_session(port)
        try:
            yield port, session, calls, release, content
        finally:
            for event in release.values():
                event.set()


def _wiki_get(page: str, request_id: object = 7, pad: str = "") -> dict:
    arguments = {"page_name": page}
    params = {"name": "wiki_get", "arguments": arguments}
    if pad:
        params["_meta"] = {"x": pad}
    return rpc("tools/call", params, request_id)


def _send(port: int, session: dict, message: dict):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(
        "POST",
        "/mcp",
        body=json.dumps(message),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **session,
        },
    )
    return conn


def _answer_of(conn) -> str:
    try:
        return conn.getresponse().read().decode()
    finally:
        conn.close()


IN_USE = "Bad Request: Request id is already in use in this session"


@pytest.mark.parametrize("second", [7, "7"], ids=["int", "str"])
def test_a_request_id_in_flight_is_400(second):
    with _slow_tool() as (port, session, calls, release, _):
        first = _send(port, session, _wiki_get("a"))
        assert _until(lambda: calls)
        status, headers, answer = http_request(
            port, rpc("ping", request_id=second), session
        )
        assert status == 400, answer
        assert answer["error"]["message"] == IN_USE
        assert headers["mcp-session-id"] == session["mcp-session-id"]
        # Another session has its own ids.
        _, other = open_session(port)
        assert (
            http_request(port, rpc("ping", request_id=7), other)[0]
            == 200
        )
        release["a"].set()
        assert '"id":7,"result"' in _answer_of(first)
        # Each response is read to its end: the id is free by then.
        for _ in range(20):
            again = _send(port, session, rpc("ping", request_id=7))
            assert '"id":7,"result"' in _answer_of(again)
        assert _until(lambda: _in_flight() == 0)


def test_a_reused_id_does_not_strand_a_large_answer():
    """A large slow request, its client gone, then its id again."""
    with _slow_tool() as (port, session, calls, release, content):
        content["a"] = LARGE
        first = _send(port, session, _wiki_get("a", pad=LARGE))
        assert _until(lambda: calls)
        http_request(port, rpc("ping", request_id=7), session)
        first.close()
        _ping(port, session)
        release["a"].set()
        assert _until(lambda: _handlers() == 0)
        assert _freed()
        assert _in_flight() == 0


def test_a_reused_id_behind_a_small_request_strands_nothing():
    """A small slow request, its client gone, then a large one with its
    id, gone too."""
    with _slow_tool() as (port, session, calls, release, content):
        content["b"] = LARGE
        first = _send(port, session, _wiki_get("a"))
        assert _until(lambda: calls)
        first.close()
        second = _send(port, session, _wiki_get("b", pad=LARGE))
        time.sleep(0.3)
        second.close()
        _ping(port, session)
        release["a"].set()
        time.sleep(0.3)
        release["b"].set()
        assert _until(lambda: _handlers() == 0)
        assert _freed()
        assert _in_flight() == 0


@pytest.mark.parametrize("gone", [False, True], ids=["stays", "gone"])
def test_a_large_answer_to_a_small_request_is_not_held(gone):
    with _slow_tool() as (port, session, calls, release, content):
        content["a"] = LARGE
        conn = _send(port, session, _wiki_get("a"))
        assert _until(lambda: calls)
        if gone:
            conn.close()
            _ping(port, session)
        release["a"].set()
        if not gone:
            assert MARKER in _answer_of(conn)
        assert _until(lambda: _handlers() == 0)
        assert _freed()
        assert _in_flight() == 0


@pytest.mark.parametrize(
    "start",
    [
        b"",
        b'{"jsonrpc":"2.0",',
        b'{"jsonrpc":"2.0","method":"ping","id":1}',
    ],
    ids=["nothing", "half", "parsable"],
)
def test_a_body_cut_by_a_disconnect_does_not_wait(start):
    with _serving() as (port, _, _):
        _, session = open_session(port)
        head = (
            "POST /mcp HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            "Content-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\n"
            "Content-Length: 1000\r\n"
            + "".join(f"{k}: {v}\r\n" for k, v in session.items())
            + "\r\n"
        )
        with socket.create_connection(("127.0.0.1", port)) as sock:
            sock.sendall(head.encode() + start)
            time.sleep(0.2)
        time.sleep(0.2)
        assert _until(lambda: _handlers() == 0)
        assert _until(lambda: _in_flight() == 0)


def test_the_get_streams_key_is_not_a_request_id():
    """A request with it would take the GET stream's place in the SDK."""
    with _serving() as (port, _, _):
        _, session = open_session(port)
        stream = http.client.HTTPConnection(
            "127.0.0.1", port, timeout=2
        )
        try:
            stream.request(
                "GET",
                "/mcp",
                headers={"Accept": "text/event-stream", **session},
            )
            response = stream.getresponse()
            assert response.status == 200
            call = _wiki_get("a", GET_STREAM_KEY, pad=LARGE)
            status, _, answer = http_request(port, call, session)
            assert status == 400, answer
            assert answer["error"]["message"] == IN_USE
            # Still open: a read times out instead of ending.
            with pytest.raises(TimeoutError):
                response.read(1)
        finally:
            stream.close()
        assert _freed()
        assert _in_flight() == 0


# -- 2026-07-28, with the setting on (Trac /trac_mcp_server #344) --------

MODERN_HEADER = {"mcp-protocol-version": "2026-07-28"}


def _modern_call(name: str, arguments: dict) -> tuple[dict, dict]:
    return modern("tools/call", {"name": name, "arguments": arguments})


def _modern_status(port: int, size: int, headers: dict) -> int:
    message, extra = modern("tools/list")
    return http_request(
        port, _padded(message, size), {**extra, **headers}
    )[0]


def test_a_modern_attachment_of_max_inline_bytes_uploads():
    payload = bytes(range(256)) * (INLINE // 256)
    message, headers = _modern_call(
        "ticket_attachment_put",
        {
            "ticket_id": 1,
            "filename": "a.bin",
            "content_base64": base64.b64encode(payload).decode("ascii"),
        },
    )
    with _serving(INLINE, modern_protocol=True) as (port, instances, _):
        status, _, answer = http_request(port, message, headers)
        assert status == 200, (status, answer)
        assert not answer["result"].get("isError"), answer
        put = instances.get_client(None).put_ticket_attachment
        assert put.call_args.args[3].data == payload


def test_a_modern_request_has_the_overall_limit():
    with _serving(modern_protocol=True) as (port, _, made):
        assert _modern_status(port, FLOOR, {}) == 200
        assert _modern_status(port, FLOOR + 1, {}) == 413
        assert made[0]._server_instances == {}


def test_an_unknown_version_keeps_the_small_limit():
    headers = {"mcp-protocol-version": "1999-01-01"}
    with _serving(modern_protocol=True) as (port, _, _):
        over = _status_of(port, "POST", headers, SMALL_LIMIT + 1)
        assert over == 413
        # At the limit it reaches the SDK, which refuses the version.
        status = _status_of(port, "POST", headers, SMALL_LIMIT)
        assert status == 400


def test_a_modern_request_with_a_session_id_is_served():
    with _serving(modern_protocol=True) as (port, _, _):
        _, session = open_session(port)
        for session_id in (session["mcp-session-id"], "made-up"):
            headers = {"mcp-session-id": session_id}
            assert _modern_status(port, 100 * KIB, headers) == 200
        assert _ping(port, session) == 200
        assert _in_flight() == 0


def test_a_large_initialize_with_a_modern_header_opens_no_session():
    """Without ``Mcp-Method`` it is the handshake, which would hold it."""
    with _serving(modern_protocol=True) as (port, _, made):
        over = _padded(INITIALIZE, SMALL_LIMIT + 1)
        status, headers, _ = http_request(port, over, MODERN_HEADER)
        assert status == 413
        assert "mcp-session-id" not in headers
        assert made[0]._server_instances == {}


@pytest.mark.parametrize("version", ["2026-07-28", "1999-01-01"])
def test_an_initialize_with_mcp_method_opens_no_session(version):
    headers = {
        "mcp-protocol-version": version,
        "mcp-method": "initialize",
    }
    with _serving(modern_protocol=True) as (port, _, made):
        status, response_headers, answer = http_request(
            port, INITIALIZE, headers
        )
        assert status != 200, answer
        assert "mcp-session-id" not in response_headers
        assert made[0]._server_instances == {}


@pytest.mark.parametrize("version", ["2025-11-25", "1999-01-01"])
def test_an_unknown_session_stays_404_with_the_setting_on(version):
    headers = {
        "mcp-session-id": "made-up",
        "mcp-protocol-version": version,
    }
    with _serving(modern_protocol=True) as (port, _, _):
        large = _padded(rpc("ping"), 100 * KIB)
        assert http_request(port, large, headers)[0] == 404


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_a_large_modern_get_is_not_read(monkeypatch, method):
    with _serving(modern_protocol=True) as (port, _, _):
        sizes = _record_bodies(monkeypatch)
        over = SMALL_LIMIT + 1
        assert _status_of(port, method, MODERN_HEADER, over) == 413
        assert sizes == []


@pytest.mark.parametrize("plant", [None, "request", "answer"])
def test_nothing_large_is_held_after_a_modern_request(
    monkeypatch, plant
):
    """``plant`` keeps the message the SDK parsed or the answer it wrote,
    which shows that ``_held`` sees either."""
    kept: list = []
    sdk = _streamable_http_modern
    serve, write = sdk._serve_request, sdk._write

    async def serving(app, request, req, *args, **kwargs):
        if plant == "request":
            kept.append(req)
        await serve(app, request, req, *args, **kwargs)

    async def writing(msg, *args, **kwargs):
        if plant == "answer":
            kept.append(msg)
        await write(msg, *args, **kwargs)

    monkeypatch.setattr(sdk, "_serve_request", serving)
    monkeypatch.setattr(sdk, "_write", writing)
    message, headers = modern(
        "tools/call",
        {
            "name": "wiki_get",
            "arguments": {"page_name": "WikiStart"},
            "_meta": {"x": LARGE},
        },
    )
    with _serving(modern_protocol=True) as (port, instances, _):
        instances.get_client(None).get_wiki_page.return_value = LARGE
        status, _, answer = http_request(port, message, headers)
        assert status == 200, (status, answer)
        assert MARKER in str(answer)
        del answer
        if plant is None:
            assert _freed()
        else:
            assert kept
            assert _held()
            kept.clear()
            assert _freed()


# -- What an idle session holds (Trac /trac_mcp_server #357) --------------

MAX_ITEMS = 256
HEAVY = {f"x-pad-{n}": "1" for n in range(65)} | {"x-mark": MARKER}
DENSE = rpc("ping", {"_meta": {"m": MARKER, "x": [0] * 100}})
OVER_4_KIB = rpc("ping", {"_meta": {"x": MARKER + "y" * (5 * KIB)}})


def _items_of(message: dict) -> int:
    text = json.dumps(message)
    return sum(text.count(char) for char in "{[,")


def _initialize_of(items: int) -> dict:
    """A valid ``initialize`` with exactly ``items`` JSON items."""

    def build(padding: int) -> dict:
        meta = {"m": MARKER, "x": [0] * padding}
        params = {**INITIALIZE["params"], "_meta": meta}
        return {**INITIALIZE, "params": params}

    message = build(1 + items - _items_of(build(1)))
    assert _items_of(message) == items
    assert len(json.dumps(message)) < SMALL_LIMIT
    return message


def _assert_refusal_logged(caplog) -> None:
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == "trac_mcp_server.mcp.body_limits"
        and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1, warnings
    assert str(MAX_ITEMS + 1) in warnings[0]
    assert str(MAX_ITEMS) in warnings[0]
    assert MARKER not in caplog.text


@pytest.mark.parametrize(
    "headers", [{}, {"mcp-protocol-version": "2026-07-28"}]
)
def test_a_dense_initialize_without_a_session_opens_none(
    caplog, headers
):
    with _serving() as (port, _, made):
        status, response_headers, answer = http_request(
            port, _initialize_of(MAX_ITEMS + 1), headers
        )
        assert status == 413, answer
        assert answer == "initialize has too many JSON items"
        assert "mcp-session-id" not in response_headers
        assert made[0]._server_instances == {}
    _assert_refusal_logged(caplog)


def test_a_dense_initialize_inside_a_session_is_413(caplog):
    with _serving() as (port, _, _):
        _, session = open_session(port)
        status, _, answer = http_request(
            port, _initialize_of(MAX_ITEMS + 1), session
        )
        assert status == 413, answer
        assert answer == "initialize has too many JSON items"
        assert _ping(port, session) == 200
    _assert_refusal_logged(caplog)


def test_an_initialize_at_the_item_limit_is_served():
    with _serving() as (port, _, _):
        _, session = open_session(port, _initialize_of(MAX_ITEMS))
        assert _ping(port, session) == 200


ORDINARY_INITIALIZE = {
    **INITIALIZE,
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {
            "roots": {"listChanged": True},
            "elicitation": {"form": {}, "url": {}},
        },
        "clientInfo": {
            "name": "ordinary",
            "title": "An ordinary client",
            "version": "1.2.3",
            "description": "Reads, writes and searches Trac.",
            "websiteUrl": "https://example.invalid/client",
        },
    },
}


def test_ordinary_requests_get_no_follow_up(monkeypatch):
    with _serving() as (port, _, _):
        sizes = _wrap_handle_request(monkeypatch, lambda _: None)
        _, session = open_session(port, ORDINARY_INITIALIZE)
        assert _ping(port, session) == 200
        time.sleep(0.2)
        # initialize, notifications/initialized, ping.
        assert len(sizes) == 3


@pytest.mark.parametrize(
    "message, headers",
    [(DENSE, {}), (OVER_4_KIB, {}), (rpc("ping"), HEAVY)],
    ids=["dense", "over-4-kib", "headers"],
)
def test_a_session_keeps_no_dense_message_or_heavy_headers(
    message, headers
):
    assert len(json.dumps(DENSE)) < 4 * KIB
    with _serving() as (port, _, _):
        _, session = open_session(port)
        assert (
            http_request(port, message, {**session, **headers})[0]
            == 200
        )
        assert _freed()
        assert _ping(port, session) == 200


@pytest.mark.parametrize("modern_protocol", [False, True])
@pytest.mark.parametrize(
    "version",
    [{}, {"mcp-protocol-version": "2026-07-28"}],
    ids=["no-version", "modern-version"],
)
def test_the_opening_initialize_is_not_held(version, modern_protocol):
    """It is the session's only message."""
    with _serving(modern_protocol=modern_protocol) as (port, _, made):
        status, headers, answer = http_request(
            port, INITIALIZE, {**HEAVY, **version}
        )
        assert status == 200, (status, answer)
        assert headers["mcp-session-id"] in made[0]._server_instances
        assert _freed()


@pytest.mark.parametrize("modern_protocol", [False, True])
def test_a_second_initialize_under_a_modern_header_is_not_held(
    modern_protocol,
):
    """``handle_http`` strips the header from it, so the SDK serves it in
    the session."""
    with _serving(modern_protocol=modern_protocol) as (port, _, _):
        _, session = open_session(port)
        headers = {**session, **HEAVY, **MODERN_HEADER}
        status, _, answer = http_request(port, INITIALIZE, headers)
        assert status == 200, (status, answer)
        assert _freed()
        assert _ping(port, session) == 200


def test_the_release_ping_copies_only_what_it_needs():
    from trac_mcp_server.mcp.body_limits import BodyLimiter

    seen: list[dict] = []

    class Manager:
        _server_instances: dict = {"abc": None}

        async def handle_request(self, scope, receive, send):
            seen.append(scope)

    original = [
        (b"host", b"127.0.0.1:1"),
        (b"origin", b"http://127.0.0.1:1"),
        (b"mcp-protocol-version", b"2025-11-25"),
        (b"host", b"second.invalid"),
        (b"origin", b"http://second.invalid"),
        (b"mcp-protocol-version", b"2024-11-05"),
        (b"mcp-session-id", b"abc"),
        (b"authorization", b"Bearer secret"),
        (b"x-foreign", b"1"),
        (b"content-type", b"text/odd"),
        (b"accept", b"*/*"),
    ]
    body = json.dumps(DENSE).encode()

    async def drive():
        pending = [{"type": "http.request", "body": body}]

        async def receive():
            return pending.pop()

        async def send(message):
            pass

        scope = {
            "type": "http",
            "method": "POST",
            "query_string": b"q=" + b"y" * 1000,
            "headers": original,
        }
        await BodyLimiter(Manager(), FLOOR).handle(scope, receive, send)

    asyncio.run(drive())
    assert len(seen) == 2
    ping = seen[1]
    assert ping["headers"] is not original
    assert ping["query_string"] == b""
    length = dict(ping["headers"])[b"content-length"]
    assert sorted(ping["headers"]) == sorted(
        [
            (b"host", b"127.0.0.1:0"),
            (b"mcp-session-id", b"abc"),
            (b"content-type", b"application/json"),
            (b"accept", b"application/json, text/event-stream"),
            (b"content-length", length),
        ]
    )


LONG_HEADER = {"x-mark": MARKER + "y" * 20_000}


def test_a_session_keeps_no_long_header():
    with _serving() as (port, _, _):
        _, session = open_session(port)
        headers = {**session, **LONG_HEADER}
        assert http_request(port, rpc("ping"), headers)[0] == 200
        assert _freed()
        assert _ping(port, session) == 200


def test_the_opening_initialize_keeps_no_long_header():
    with _serving() as (port, _, _):
        assert http_request(port, INITIALIZE, LONG_HEADER)[0] == 200
        assert _freed()


def test_a_session_keeps_no_long_query_string():
    with _serving() as (port, _, _):
        _, session = open_session(port)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(
            "POST",
            "/mcp?q=" + MARKER + "y" * 20_000,
            body=json.dumps(rpc("ping")),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **session,
            },
        )
        assert '"result"' in _answer_of(conn)
        assert _freed()
        assert _ping(port, session) == 200


def _header_held(value: bytes) -> bool:
    """True while an HTTP request with a header of this value is
    alive."""
    gc.collect()
    return any(
        value == held
        for o in gc.get_objects()
        if type(o) is Request
        for _, held in o.scope["headers"]
    )


def test_the_release_ping_copies_no_host():
    """The SDK's allowlist takes any port, however long."""
    host = "127.0.0.1:" + "0" * 20_000
    with _serving() as (port, _, _):
        _, session = open_session(port)
        headers = {**session, "Host": host}
        assert http_request(port, DENSE, headers)[0] == 200
        assert _until(lambda: not _header_held(host.encode()))
        assert _ping(port, session) == 200


def test_the_release_pings_host_passes_a_configured_allowlist():
    named = {"Host": "trac.example:1"}
    with _serving(
        host="localhost", allowed_hosts=["trac.example:*"]
    ) as (port, _, _):
        _, session = open_session(port, headers=named)
        assert http_request(port, DENSE, session)[0] == 200
        assert _freed()
        assert _ping(port, session) == 200


def test_an_initialize_with_punctuation_in_text_is_served():
    """Only containers and entries count, not commas inside a string."""
    icon = {"src": "data:image/svg+xml," + "1," * 300}
    client = {**INITIALIZE["params"]["clientInfo"], "icons": [icon]}
    params = {**INITIALIZE["params"], "clientInfo": client}
    with _serving() as (port, _, _):
        _, session = open_session(
            port, {**INITIALIZE, "params": params}
        )
        assert _ping(port, session) == 200


def test_a_session_that_has_ended_gets_no_release_ping():
    from trac_mcp_server.mcp.body_limits import BodyLimiter

    seen: list[dict] = []

    class Manager:
        _server_instances: dict = {"abc": None}

        async def handle_request(self, scope, receive, send):
            seen.append(scope)
            # As a DELETE that arrives meanwhile does.
            self._server_instances.clear()

    async def drive():
        body = json.dumps(DENSE).encode()
        pending = [{"type": "http.request", "body": body}]

        async def receive():
            return pending.pop()

        async def send(message):
            pass

        scope = {
            "type": "http",
            "method": "POST",
            "headers": [(b"mcp-session-id", b"abc")],
        }
        await BodyLimiter(Manager(), FLOOR).handle(scope, receive, send)

    asyncio.run(drive())
    assert len(seen) == 1
