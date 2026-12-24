"""Request body limits of the streamable HTTP endpoint (Trac
/trac_mcp_server #355).

A request without a session, and an ``initialize``, need no large body.
The SDK's read loop holds a session's last message until the next one
arrives, so after a large one this server sends a small one itself.
"""

import logging
from functools import partial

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

from .protocol_gate import _is_initialize, handle_http

logger = logging.getLogger(__name__)

_SMALL_BODY_LIMIT = 64 * 1024
_NOTIFICATION = (
    b'{"jsonrpc":"2.0","method":"notifications/initialized"}'
)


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
    if scope.get("method") in ("GET", "DELETE"):
        await handle_http(session_manager, scope, receive, send)
        return
    if Headers(scope=scope).get("mcp-session-id") is None:
        app = partial(handle_http, session_manager)
        limit = _SMALL_BODY_LIMIT
    else:
        app = partial(_handle_in_session, session_manager)
        limit = max_body_size
    await RequestBodyLimitMiddleware(app, limit)(scope, receive, send)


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
    if large and _is_initialize(body):
        response = Response("Request body too large", status_code=413)
        await response(scope, receive, send)
        return
    pending = [first]
    del first, body

    async def replay() -> Message:
        return pending.pop() if pending else await receive()

    try:
        await handle_http(session_manager, scope, replay, send)
    finally:
        if large:
            pending.clear()
            await _release_last_message(session_manager, scope)


async def _release_last_message(
    session_manager: StreamableHTTPSessionManager, scope: Scope
) -> None:
    """Send the session a small notification, so that its read loop drops
    the large message. The response is discarded."""
    headers = [
        header
        for header in scope["headers"]
        if header[0] not in (b"content-length", b"transfer-encoding")
    ]
    headers.append(
        (b"content-length", str(len(_NOTIFICATION)).encode())
    )
    pending: list[Message] = [
        {
            "type": "http.request",
            "body": _NOTIFICATION,
            "more_body": False,
        }
    ]

    async def receive() -> Message:
        return pending.pop() if pending else {"type": "http.disconnect"}

    async def discard(message: Message) -> None:
        pass

    try:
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
