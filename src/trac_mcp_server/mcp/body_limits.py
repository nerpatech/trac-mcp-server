"""Request body limits of the streamable HTTP endpoint (Trac
/trac_mcp_server #355).

Only a POST in an open session may be large, ``initialize`` excepted.
Two loops of the SDK hold a session's last item until the next one
arrives: the read loop its last message, the answer router its last
answer (which may repeat a large part of the request). So after a large
request this server sends a ping itself, which passes through both.
"""

import json
import logging
import uuid
from functools import partial

import anyio
from mcp.server.streamable_http_manager import (
    StreamableHTTPSessionManager,
)
from mcp.server.transport_security import (
    DEFAULT_MAX_REQUEST_BODY_SIZE,
    RequestBodyLimitMiddleware,
)
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from .protocol_gate import _is_initialize, _parse_object, handle_http

logger = logging.getLogger(__name__)

# This low because parsed JSON can take over 20 times its wire size.
_SMALL_BODY_LIMIT = 16 * 1024
_RELEASE_TIMEOUT = 5.0
_ANSWER_POLL = 1.0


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


async def handle_limited(
    session_manager: StreamableHTTPSessionManager,
    max_body_size: int,
    scope: Scope,
    receive: Receive,
    send: Send,
) -> None:
    """``handle_http`` behind the body limits; over one is 413.

    Outside ``handle_http``, which reads the body itself for some
    requests. Call this behind authentication.
    """
    app = partial(handle_http, session_manager)
    limit = _SMALL_BODY_LIMIT
    session_id = Headers(scope=scope).get("mcp-session-id")
    if session_id is not None:
        # No public accessor, as in ``protocol_gate.handle_http``.
        if session_id not in session_manager._server_instances:
            await _handle_unknown_session(
                session_manager, max_body_size, scope, receive, send
            )
            return
        if scope["method"] == "POST":
            app = partial(_handle_in_session, session_manager)
            limit = max_body_size
    await RequestBodyLimitMiddleware(app, limit)(scope, receive, send)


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


async def _handle_in_session(
    session_manager: StreamableHTTPSessionManager,
    scope: Scope,
    receive: Receive,
    send: Send,
) -> None:
    # The limit middleware hands over the whole body as one message.
    first = await receive()
    body = first.get("body", b"")
    large = len(body) > _SMALL_BODY_LIMIT
    answer_key = None
    if large:
        message = _parse_object(body)
        if _is_initialize(message):
            response = Response(
                "Request body too large", status_code=413
            )
            await response(scope, receive, send)
            return
        # Only a request is answered. A hash: the id can be megabytes.
        if "method" in message and "id" in message:
            answer_key = hash(str(message["id"]))
        del message
    pending = [first]
    del first, body

    async def replay() -> Message:
        if pending:
            return pending.pop()
        message = await receive()
        if answer_key is not None and message["type"] == (
            "http.disconnect"
        ):
            # Told now, the SDK would return before the answer exists,
            # and the ping would not push that answer out.
            await _wait_for_answer(session_manager, scope, answer_key)
        return message

    try:
        await handle_http(session_manager, scope, replay, send)
    finally:
        if large:
            pending.clear()
            await _release_last_message(session_manager, scope)


async def _wait_for_answer(
    session_manager: StreamableHTTPSessionManager,
    scope: Scope,
    answer_key: int,
) -> None:
    """Wait while the session still has an answer stream for the id.

    A reused id orphans the earlier request's stream, which is then never
    answered, so waiting for the answer itself could last for ever.
    """
    session_id = Headers(scope=scope)["mcp-session-id"]
    logger.debug(
        "Waiting for the answer to a request whose client left"
    )
    while True:
        transport = session_manager._server_instances.get(session_id)
        # Private to the SDK; without it nothing is waited for. Pinned by
        # test_a_late_answer_to_a_gone_client_is_not_held.
        streams = getattr(transport, "_request_streams", {})
        if not any(hash(key) == answer_key for key in streams):
            return
        await anyio.sleep(_ANSWER_POLL)


async def _release_last_message(
    session_manager: StreamableHTTPSessionManager, scope: Scope
) -> None:
    """Ping the session, so that its read and answer loops drop the large
    message and its answer. The response is discarded."""
    # The id keys the response stream, so it must differ from every id
    # in flight.
    ping = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": f"trac-mcp-release-{uuid.uuid4().hex}",
            "method": "ping",
        }
    ).encode()
    headers = _without_body_headers(scope)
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
                {**scope, "headers": headers},
                receive,
                discard,
            )
    except Exception:
        logger.warning(
            "Could not release a session's large message", exc_info=True
        )
