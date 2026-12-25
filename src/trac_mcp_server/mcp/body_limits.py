"""Request body limits of the streamable HTTP endpoint (Trac
/trac_mcp_server #355).

Only a POST in an open session may be large, ``initialize`` excepted,
and, with ``server.modern_protocol`` on, a POST whose headers name
2026-07-28 and a method (``Mcp-Method``) (#344): the SDK serves that one without a session and holds
nothing of it between requests, so none of what follows applies to it.

A session holds its ``initialize`` params for life, so one with too many
JSON items is refused. Two loops of the SDK hold a session's last item
until the next one arrives: the read loop its last message, with that
message's HTTP request and all its headers, the answer router its last
answer. So this server sends a ping itself, which passes through both,
after a large or dense request, one with many or long headers or a long
query string (the ``initialize`` that opens a session included), or a
large answer.

For the ping to follow the answer, the SDK is not told that a client
left, and it then finishes each request: on the answer, on
``notifications/cancelled``, or when the session ends. That needs ids
unique among a session's requests in flight, so a reused one is 400.
"""

import json
import logging
import uuid
from functools import partial
from typing import Any

import anyio

# Not a documented name: the import fails if the SDK moves it.
from mcp.server.streamable_http import GET_STREAM_KEY
from mcp.server.streamable_http_manager import (
    StreamableHTTPSessionManager,
)
from mcp.server.transport_security import (
    DEFAULT_MAX_REQUEST_BODY_SIZE,
    RequestBodyLimitMiddleware,
)
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from .protocol_gate import (
    _error,
    _is_initialize,
    _names_method,
    _parse_object,
    _protocol_version,
    handle_http,
)

logger = logging.getLogger(__name__)

# This low because parsed JSON can take over 20 times its wire size.
_SMALL_BODY_LIMIT = 16 * 1024
_RELEASE_TIMEOUT = 5.0
# ``initialize`` params are held for life, and no client needs many.
_MAX_INITIALIZE_ITEMS = 256
# Over any of these, what an idle session would hold is worth a ping:
# the body, its JSON items once parsed, or its headers and query string.
_RELEASE_BODY_SIZE = 4 * 1024
_RELEASE_ITEMS = 64
_RELEASE_HEADERS = 64
# h11 limits only a header block it has to wait for.
_RELEASE_HEADER_SIZE = 8 * 1024


def request_body_limit(max_inline_bytes: int) -> int:
    """The largest request body accepted.

    Three times ``max_inline_bytes``, because a JSON client that escapes
    non-ASCII text sends 2-byte and 4-byte UTF-8 characters at three
    times their size (base64 needs 1.33); 1 MiB for the JSON around it.
    """
    return max(
        DEFAULT_MAX_REQUEST_BODY_SIZE,
        3 * max_inline_bytes + 1024 * 1024,
    )


def _items(body: bytes) -> int:
    """At least the number of containers and entries in the JSON
    ``body``, without parsing it: these bytes cannot be escaped, and
    inside a string they only over-count."""
    return body.count(b"{") + body.count(b"[") + body.count(b",")


def _count_items(message: dict[str, Any]) -> int:
    """The containers of ``message`` and the commas between their
    entries, whatever is in its strings."""
    count = 0
    pending: list[Any] = [message]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            value = value.values()
        elif not isinstance(value, list):
            continue
        count += max(len(value), 1)
        pending.extend(value)
    return count


def _header_size(scope: Scope) -> int:
    """The bytes of the headers and the query string."""
    return len(scope.get("query_string", b"")) + sum(
        len(name) + len(value) for name, value in scope["headers"]
    )


def _needs_release(scope: Scope, body: bytes) -> bool:
    return (
        len(body) > _RELEASE_BODY_SIZE
        or len(scope["headers"]) > _RELEASE_HEADERS
        or _header_size(scope) > _RELEASE_HEADER_SIZE
        or _items(body) > _RELEASE_ITEMS
    )


def _too_dense(body: bytes, message: dict[str, Any]) -> bool:
    """Whether ``message``, parsed from ``body``, is an ``initialize``
    to refuse; logs the refusal."""
    # The byte count is cheap and never under the real one.
    if (
        not _is_initialize(message)
        or _items(body) <= _MAX_INITIALIZE_ITEMS
    ):
        return False
    count = _count_items(message)
    if count <= _MAX_INITIALIZE_ITEMS:
        return False
    logger.warning(
        "Refusing an initialize with %d JSON items; the limit is %d",
        count,
        _MAX_INITIALIZE_ITEMS,
    )
    return True


def _dense_refusal() -> Response:
    return Response(
        "initialize has too many JSON items", status_code=413
    )


class BodyLimiter:
    """``handle_http`` behind the body limits, for one app."""

    def __init__(
        self,
        session_manager: StreamableHTTPSessionManager,
        max_body_size: int,
        *,
        modern: bool = False,
    ) -> None:
        self._session_manager = session_manager
        self._max_body_size = max_body_size
        self._modern = modern
        # (session id, hash of str(id)) of each request being served: the
        # SDK keys its answer streams by str(id), which can be megabytes.
        self._in_flight: set[tuple[str, int]] = set()

    async def handle(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """A body over its limit, or a dense ``initialize`` for a
        session, is 413.

        Outside ``handle_http``, which reads the body itself for some
        requests. Call this behind authentication.
        """
        app = partial(
            handle_http, self._session_manager, modern=self._modern
        )
        limit = _SMALL_BODY_LIMIT
        session_id = Headers(scope=scope).get("mcp-session-id")
        if (
            self._modern
            and scope["method"] == "POST"
            and _protocol_version(scope) in MODERN_PROTOCOL_VERSIONS
            # Without it ``handle_http`` may serve it as ``initialize``,
            # which a session would hold.
            and _names_method(scope)
        ):
            # Whatever session it names: the SDK reads none.
            limit = self._max_body_size
        elif session_id is not None:
            # No public accessor, as in ``protocol_gate.handle_http``.
            if (
                session_id
                not in self._session_manager._server_instances
            ):
                await _handle_unknown_session(
                    self._session_manager,
                    self._max_body_size,
                    scope,
                    receive,
                    send,
                )
                return
            if scope["method"] == "POST":
                app = partial(self._handle_in_session, session_id)
                limit = self._max_body_size
        elif scope["method"] == "POST":
            app = self._handle_opening
        await RequestBodyLimitMiddleware(app, limit)(
            scope, receive, send
        )

    async def _handle_opening(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """A POST without a session, which ``initialize`` opens one
        with."""
        first = await receive()
        body = first.get("body", b"")
        if _too_dense(body, _parse_object(body)):
            await _dense_refusal()(scope, receive, send)
            return
        release = _needs_release(scope, body)
        pending = [first]
        del first, body
        opened = None

        async def replay() -> Message:
            return pending.pop() if pending else await receive()

        async def watching_send(message: Message) -> None:
            nonlocal opened
            if (
                message["type"] == "http.response.start"
                and message["status"] < 400
            ):
                headers = Headers(raw=message["headers"])
                opened = headers.get("mcp-session-id")
            await send(message)

        try:
            await handle_http(
                self._session_manager,
                scope,
                replay,
                watching_send,
                modern=self._modern,
            )
        finally:
            if opened is not None and release:
                pending.clear()
                await _release_last_message(
                    self._session_manager, scope, opened
                )

    async def _handle_in_session(
        self,
        session_id: str,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        # The limit middleware hands over the whole body as one message.
        first = await receive()
        body = first.get("body", b"")
        large = len(body) > _SMALL_BODY_LIMIT
        whole = not first.get("more_body", False)
        message = _parse_object(body)
        if large and _is_initialize(message):
            response = Response(
                "Request body too large", status_code=413
            )
            await response(scope, receive, send)
            return
        if _too_dense(body, message):
            await _dense_refusal()(scope, receive, send)
            return
        release = _needs_release(scope, body)
        key = None
        if "method" in message and "id" in message:
            key = (session_id, hash(str(message["id"])))
        del message
        if key is not None:
            # The GET stream's key in the SDK is taken as an id too.
            # No await between the check and the add.
            if key in self._in_flight or key[1] == hash(GET_STREAM_KEY):
                response = _error(
                    "Bad Request: Request id is already in use in this "
                    "session",
                    400,
                    session_id,
                )
                await response(scope, receive, send)
                return
            self._in_flight.add(key)
        pending = [first]
        del first, body
        answered = 0

        async def replay() -> Message:
            if pending:
                return pending.pop()
            message = await receive()
            if whole and message["type"] == "http.disconnect":
                # Told of it, the SDK would return before the answer
                # exists, and the ping would not push that answer out.
                logger.debug("A client left; waiting for an answer")
                await anyio.sleep_forever()
            return message

        def free_id() -> None:
            nonlocal key
            if key is not None:
                self._in_flight.discard(key)
                key = None

        async def counting_send(message: Message) -> None:
            nonlocal answered
            answered += len(message.get("body", b""))
            if message["type"] == "http.response.body" and not (
                message.get("more_body", False)
            ):
                # Before the client can see the response end.
                free_id()
            await send(message)

        try:
            await handle_http(
                self._session_manager,
                scope,
                replay,
                counting_send,
                modern=self._modern,
            )
        finally:
            free_id()
            if release or answered > _SMALL_BODY_LIMIT:
                pending.clear()
                await _release_last_message(
                    self._session_manager, scope, session_id
                )


async def _handle_unknown_session(
    session_manager: StreamableHTTPSessionManager,
    max_body_size: int,
    scope: Scope,
    receive: Receive,
    send: Send,
) -> None:
    """Read the body and drop it, so that ``handle_http`` answers 404,
    which clients re-initialize on, whatever the size."""
    size = 0
    more_body = True
    while more_body:
        message = await receive()
        chunk = message.get("body", b"")
        size += len(chunk)
        more_body = message.get("more_body", False)
        del message, chunk
        if size > max_body_size:
            response = Response(
                "Request body too large", status_code=413
            )
            await response(scope, receive, send)
            return
    pending: list[Message] = [{"type": "http.request", "body": b""}]

    async def replay() -> Message:
        return pending.pop() if pending else await receive()

    headers = _without_body_headers(scope)
    await handle_http(
        session_manager, {**scope, "headers": headers}, replay, send
    )


def _without_body_headers(scope: Scope) -> list[tuple[bytes, bytes]]:
    return [
        header
        for header in scope["headers"]
        if header[0] not in (b"content-length", b"transfer-encoding")
    ]


def _release_headers(session_id: str) -> list[tuple[bytes, bytes]]:
    """The ping's own headers, which the session holds until its next
    message: nothing the client sent. ``build_http_app`` always allows
    ``127.0.0.1:*``, and the request itself has passed that check."""
    return [
        (b"host", b"127.0.0.1:0"),
        (b"mcp-session-id", session_id.encode("latin-1")),
        (b"content-type", b"application/json"),
        (b"accept", b"application/json, text/event-stream"),
    ]


async def _release_last_message(
    session_manager: StreamableHTTPSessionManager,
    scope: Scope,
    session_id: str,
) -> None:
    """Ping the session, so that its read and answer loops drop what they
    hold. The response is discarded."""
    # A DELETE may have ended it, and the SDK would log an error.
    if session_id not in session_manager._server_instances:
        return
    # The id keys the response stream, so it must differ from every id
    # in flight.
    ping = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": f"trac-mcp-release-{uuid.uuid4().hex}",
            "method": "ping",
        }
    ).encode()
    headers = _release_headers(session_id)
    headers.append((b"content-length", str(len(ping)).encode()))
    pending: list[Message] = [
        {"type": "http.request", "body": ping, "more_body": False}
    ]

    async def receive() -> Message:
        if not pending:
            # A disconnect would cancel the response before it is routed.
            await anyio.sleep_forever()
        return pending.pop()

    async def discard(message: Message) -> None:
        pass

    try:
        with anyio.fail_after(_RELEASE_TIMEOUT):
            await handle_http(
                session_manager,
                # The query string is as large as the client likes.
                {**scope, "headers": headers, "query_string": b""},
                receive,
                discard,
            )
    except Exception:
        logger.warning(
            "Could not release a session's last message", exc_info=True
        )
