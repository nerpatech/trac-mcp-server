"""Which protocol versions a client may use.

``mcp`` 2.x also serves 2026-07-28, which has no ``initialize`` handshake
and no session. ``server.modern_protocol`` allows it and is off by
default (Trac /trac_mcp_server #343, #344); THIS module is where that
setting takes effect, one function per transport, and with it on the SDK
serves both eras. With it off, which keeps clients on the handshake
protocol (2025-11-25 and older):

* :func:`serve_stdio` runs the handshake-only loop. ``Server.run`` would
  serve both eras and lock onto the client's first request.
* :func:`handle_http` answers a request whose ``MCP-Protocol-Version``
  header names no handshake version itself, because the session manager
  would route it to its 2026-07-28 path. Only that header routes there.

A client that probes with ``server/discover`` then gets an error from
either and falls back to ``initialize``.

With the setting on, :func:`handle_http` still serves ``initialize`` as
the handshake under a header that names no handshake version, as it does
with it off. A real 2026-07-28 request carries ``Mcp-Method``, so only a
request without that header is read to see whether it is one.
"""

import json
from typing import Any

from mcp.server import Server
from mcp.server.models import InitializationOptions
from mcp.server.runner import serve_dual_era_loop, serve_loop
from mcp.server.streamable_http_manager import (
    StreamableHTTPSessionManager,
)
from mcp.server.transport_security import TransportSecurityMiddleware
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

_VERSION_HEADER = b"mcp-protocol-version"
_METHOD_HEADER = b"mcp-method"
_SESSION_HEADER = "mcp-session-id"


async def serve_stdio(
    server: Server,
    read_stream: Any,
    write_stream: Any,
    init_options: InitializationOptions,
    extra_state: dict[str, Any],
    *,
    modern: bool = False,
) -> None:
    """What ``Server.run`` does, with the handshake-only loop unless
    ``modern``.

    ``extra_state`` is added to the lifespan state the handlers see.
    """
    loop = serve_dual_era_loop if modern else serve_loop
    async with server.lifespan(server) as state:
        # ``apply_extensions`` wants ``state`` passed on unchanged. It is
        # the application's own dict while no extension has a lifespan;
        # with one, the merge below raises.
        try:
            await loop(
                server,
                read_stream,
                write_stream,
                lifespan_state={**state, **extra_state},
                init_options=init_options,
            )
        finally:
            await write_stream.aclose()


def _error(
    message: str, status: int, session_id: str | None = None
) -> Response:
    """The error body ``mcp`` 1.26 sent, which clients already fall back
    from."""
    return Response(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "server-error",
                "error": {"code": -32600, "message": message},
            },
            separators=(",", ":"),
        ),
        status_code=status,
        media_type="application/json",
        headers={_SESSION_HEADER: session_id} if session_id else None,
    )


def _protocol_version(scope: Scope) -> str | None:
    """The first ``MCP-Protocol-Version`` header, as the session manager
    reads it."""
    return next(
        (
            value.decode("latin-1")
            for name, value in scope["headers"]
            if name == _VERSION_HEADER
        ),
        None,
    )


def _names_method(scope: Scope) -> bool:
    """Whether the request has the ``Mcp-Method`` header, which every
    2026-07-28 request must."""
    return any(name == _METHOD_HEADER for name, _ in scope["headers"])


def _replaying(body: bytes, receive: Receive) -> Receive:
    """``receive`` for a request whose ``body`` has been read."""
    replayed = False

    async def replay() -> Message:
        nonlocal replayed
        if replayed:
            return await receive()
        replayed = True
        return {
            "type": "http.request",
            "body": body,
            "more_body": False,
        }

    return replay


def _parse_object(body: bytes) -> dict[str, Any]:
    """The JSON object in ``body``, or ``{}``."""
    try:
        message = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return message if isinstance(message, dict) else {}


def _is_initialize(message: dict[str, Any]) -> bool:
    return message.get("method") == "initialize" and "id" in message


async def handle_http(
    session_manager: StreamableHTTPSessionManager,
    scope: Scope,
    receive: Receive,
    send: Send,
    *,
    modern: bool = False,
) -> None:
    """``session_manager.handle_request``, for handshake versions only
    unless ``modern``.

    ``initialize`` under any other version is served as the handshake (its
    version is negotiated in the body). Without ``modern`` the rest is
    answered as ``mcp`` 1.26 answered it: an unknown session 404,
    otherwise 400. With it the rest goes to the session manager, unread
    when it has ``Mcp-Method``. Call this behind authentication.
    """
    version = _protocol_version(scope)
    if (
        version is None
        or version in HANDSHAKE_PROTOCOL_VERSIONS
        or (modern and _names_method(scope))
    ):
        await session_manager.handle_request(scope, receive, send)
        return

    request = Request(scope, receive)
    session_id = request.headers.get(_SESSION_HEADER)
    # With ``modern`` the SDK makes these two checks itself.
    if not modern:
        refusal = await TransportSecurityMiddleware(
            session_manager.security_settings
        ).validate_request(request, is_post=request.method == "POST")
        if refusal is not None:
            await refusal(scope, receive, send)
            return

        # No public accessor. The HTTP tests pin that a live session is
        # known.
        if session_id is not None and (
            session_id not in session_manager._server_instances
        ):
            await _error("Session not found", 404)(scope, receive, send)
            return

    if request.method == "POST":
        body = await request.body()
        replay = _replaying(body, receive)
        if _is_initialize(_parse_object(body)):
            stripped = {
                **scope,
                "headers": [
                    header
                    for header in scope["headers"]
                    if header[0] != _VERSION_HEADER
                ],
            }
            await session_manager.handle_request(stripped, replay, send)
            return
        receive = replay

    if modern:
        await session_manager.handle_request(scope, receive, send)
        return

    if session_id is None:
        message = "Bad Request: Missing session ID"
    else:
        supported = ", ".join(HANDSHAKE_PROTOCOL_VERSIONS)
        message = (
            f"Bad Request: Unsupported protocol version: {version}. "
            f"Supported versions: {supported}"
        )
    await _error(message, 400, session_id)(scope, receive, send)
