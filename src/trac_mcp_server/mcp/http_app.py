"""Streamable HTTP transport for the MCP server.

Wires ``mcp.server.streamable_http_manager.StreamableHTTPSessionManager``
into a Starlette app served by uvicorn. Kept separate from ``server.py`` so
the stdio path -- the default, most heavily used transport -- stays free of
HTTP-specific imports and complexity.
"""

import contextlib
import logging
import secrets
import time
from collections.abc import AsyncIterator

import anyio
import uvicorn
from mcp.server import Server
from mcp.server.streamable_http_manager import (
    StreamableHTTPSessionManager,
)
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .. import version as _version
from ..config_schema import ServerConfig
from ..instances import IDENTITIES_CONFIGURED_STATE, Identity
from .body_limits import BodyLimiter, request_body_limit
from .oidc import (
    _OIDC_EXPIRY_LEEWAY_SECONDS,  # noqa: F401  (re-exported; tests import it from here)
    _bearer_token_exp,
    _exp_has_passed,
    extract_bearer_token,
)

# sse-starlette's shutdown flag. If a future release moves or drops
# ``AppStatus`` the shutdown check below is treated as False, so the
# stream completion (Trac /trac_mcp_server #248) goes inert instead of
# failing daemon startup. The real-substrate test in
# tests/test_mcp/test_http_shutdown_streams.py is what catches it going
# inert: it expects no ``returned without completing response`` for GET
# streams on SIGTERM.
try:
    from sse_starlette.sse import AppStatus
except ImportError:  # pragma: no cover
    AppStatus = None

logger = logging.getLogger(__name__)

# Upper bound on the closing send of a stream cut on shutdown; see
# ``_SessionManagerASGIApp``.
_SHUTDOWN_CLOSE_TIMEOUT = 1.0

# Session limits, see ``build_http_app``: the idle timeout is in seconds.
_SESSION_IDLE_TIMEOUT = 24 * 60 * 60
_OIDC_SESSION_IDLE_TIMEOUT = 30 * 60
_MAX_SESSIONS = 10_000

# Seconds uvicorn waits for open requests at shutdown when 2026-07-28 is
# served: nothing else cuts a running call there, so without a bound the
# daemon, and whatever stops it, waits as long as the call takes.
_MODERN_SHUTDOWN_TIMEOUT = 10


class BearerAuthMiddleware:
    """Pure-ASGI middleware requiring ``Authorization: Bearer <token>``.

    No-op when there is no static ``token`` and no ``identities`` -- some
    deployments intentionally run unauthenticated (loopback-only bind, see
    ``config.validate_server_config``). Does not touch ``/healthz`` so
    health probes work without a token.

    Ticket #102: ``identities`` maps each per-caller bearer token to the
    ``Identity`` it resolves to; the static ``token`` (if any) resolves to
    no identity at all -- a caller using it gets the default instance's
    own configured credentials, exactly as before this ticket. A matched
    identity is stashed on ``scope["trac_identity"]`` for
    ``instances.caller_identity`` to read back out of the
    in-flight request later in the dispatch (see that function's
    docstring).

    Trac /trac_mcp_server #268: while auth is active, every request this
    admits also carries ``scope["trac_auth"]``, ``"identity"`` or
    ``"static"``. ``caller_identity`` refuses a request with no mark when
    identities are configured, so the static-token path keeps resolving
    to the default credentials only because it is marked here.

    Trac /trac_mcp_server #282: tokens are compared as bytes. The
    presented credential is the header's wire bytes (Starlette decodes
    latin-1, so ``.encode("latin-1")`` restores them) and the configured
    tokens are UTF-8 encoded, so a non-ASCII token is a 401 or a match,
    never the ``TypeError`` ``compare_digest`` raises on a non-ASCII
    ``str``. The header read is ``Headers(scope=scope).get``, so with
    duplicate ``Authorization`` headers the first is the one checked,
    the same as ``OidcTokenRequiredMiddleware``.
    """

    def __init__(
        self,
        app: ASGIApp,
        token: str | None,
        identities: dict[str, Identity] | None = None,
    ) -> None:
        self._app = app
        self._token = token
        self._identities = identities or {}
        self._token_bytes = token.encode("utf-8") if token else None
        self._identity_tokens = [
            (candidate.encode("utf-8"), candidate_identity)
            for candidate, candidate_identity in self._identities.items()
        ]

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http" or scope["path"] == "/healthz":
            await self._app(scope, receive, send)
            return

        if not self._token and not self._identities:
            await self._app(scope, receive, send)
            return

        auth_header = Headers(scope=scope).get("authorization", "")
        scheme, _, credential = auth_header.partition(" ")
        credential_bytes = credential.encode("latin-1")

        # Compare against every configured token -- the static one AND
        # every identity's -- rather than looking one up in a dict and
        # stopping at the first hit, so response timing never reveals
        # which of several valid tokens (or none) was presented.
        matched = False
        identity: Identity | None = None
        if scheme.lower() == "bearer":
            if self._token_bytes and secrets.compare_digest(
                credential_bytes, self._token_bytes
            ):
                matched = True
            for (
                candidate_token,
                candidate_identity,
            ) in self._identity_tokens:
                if secrets.compare_digest(
                    credential_bytes, candidate_token
                ):
                    matched = True
                    identity = candidate_identity

        if not matched:
            response = Response(
                "Unauthorized",
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        # Mark every admitted request (Trac /trac_mcp_server #268), so
        # ``caller_identity`` can tell an admitted static-token request
        # (default credentials, on purpose) from one that never passed
        # through here. An identity wins when both tokens matched.
        if identity is not None:
            scope["trac_identity"] = identity
            scope["trac_auth"] = "identity"
        else:
            scope["trac_auth"] = "static"

        await self._app(scope, receive, send)


def _bearer_token_expired(token: str, now: float | None = None) -> bool:
    """True if ``token`` is a JWT whose ``exp`` claim has passed.

    A token that is not a JWT, or has no numeric ``exp``, counts as not
    expired.
    """
    exp = _bearer_token_exp(token)
    return exp is not None and _exp_has_passed(exp, now)


class OidcTokenRequiredMiddleware:
    """Requires ``Authorization: Bearer <token>`` when OIDC per-user auth is
    configured.

    No-op when ``oidc_rpc_url`` is falsy -- most deployments don't use this
    mode. When it *is* configured, this is the enforcement point for "no
    fallback to a shared identity, ever": every request to the MCP endpoint
    (not ``/healthz``) must carry a bearer token, checked here at the
    transport boundary rather than deep in tool-dispatch logic, so no
    future code path can accidentally skip it. The token's signature is not
    validated here -- that happens downstream when Trac's own web server
    (mod_auth_openidc) receives it forwarded as its own ``Authorization:
    Bearer`` header.

    A JWT whose ``exp`` has passed is answered with 401 and
    ``error="invalid_token"`` here, instead of being forwarded. Trac would
    reject it too, but that 401 only reaches the client as text inside a
    tool result, and an MCP client refreshes its token only on a 401 from
    the MCP endpoint itself.

    A token Trac has rejected is answered the same way, with one
    difference in timing. Trac's 401 (a revoked JWT, an opaque token that
    expired, a token that lapsed while a tool ran) arrives while a tool
    call is already streaming its response, so that request cannot become
    a 401: the call reports the error as tool-result text with HTTP 200.
    ``TracClient`` records the rejection in the ``OidcClientCache``, and
    the NEXT request that carries the token is answered 401 here. See
    ``server.oidc_token_rejected``.

    This reuses the standard ``Authorization`` header rather than a custom
    one: an MCP client's own OAuth flow per server (e.g. LibreChat's
    ``oauth:`` config) can only attach a normal bearer header, not a
    bespoke one. Consequently this is mutually exclusive with
    ``BearerAuthMiddleware``'s static token -- ``config.validate_server_config``
    rejects a ``ServerConfig`` that sets both, so in practice at most one of
    the two middlewares is ever actually checking anything on a given
    deployment.
    """

    def __init__(self, app: ASGIApp, oidc_rpc_url: str | None) -> None:
        self._app = app
        self._enabled = bool(oidc_rpc_url)

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if (
            scope["type"] != "http"
            or not self._enabled
            or scope["path"] == "/healthz"
        ):
            await self._app(scope, receive, send)
            return

        # Starlette's Headers, as _resolve_client reads them through
        # request.headers: with duplicate headers, the one gated here must
        # be the one that gets forwarded.
        token = extract_bearer_token(
            Headers(scope=scope).get("authorization")
        )
        if not token:
            response = Response(
                "Unauthorized: missing 'Authorization: Bearer <token>' "
                "header. This server requires each request to carry its "
                "own per-user Trac OIDC access token; there is no shared "
                "fallback identity.",
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        exp = _bearer_token_exp(token)
        if exp is not None and _exp_has_passed(exp):
            # Only the seconds past exp: never the token or another claim.
            logger.info(
                "OIDC access token expired %d s ago; answering 401",
                max(0, int(time.time() - exp)),
            )
            response = Response(
                "Unauthorized: the access token has expired.",
                status_code=401,
                headers={
                    "WWW-Authenticate": 'Bearer error="invalid_token", '
                    'error_description="The access token expired"'
                },
            )
            await response(scope, receive, send)
            return

        # Imported here: server.py imports this module at load time.
        from .server import oidc_token_rejected

        if oidc_token_rejected(token):
            logger.info(
                "OIDC access token was rejected by Trac; answering 401"
            )
            response = Response(
                "Unauthorized: Trac rejected the access token.",
                status_code=401,
                headers={
                    "WWW-Authenticate": 'Bearer error="invalid_token", '
                    'error_description="Trac rejected the access token"'
                },
            )
            await response(scope, receive, send)
            return

        await self._app(scope, receive, send)


async def _healthz(request: Request) -> JSONResponse:
    body: dict[str, object] = {
        "status": "ok",
        "release": _version.release_sha() or "unknown",
    }
    # So a deploy can tell whether the running release takes holds.
    if request.app.state.restart_holds:
        body["restart_holds"] = True
    return JSONResponse(body)


class _SessionManagerASGIApp:
    """Adapts ``StreamableHTTPSessionManager.handle_request`` for ``Route``.

    Starlette's ``Route`` special-cases a bound method as a
    ``func(request) -> response`` handler (defaulting to GET-only) rather
    than a raw ASGI callable -- ``inspect.ismethod()`` is True for
    ``session_manager.handle_request``. Wrapping it in a plain callable
    class (same pattern as the SDK's own
    ``mcp.server.fastmcp.server.StreamableHTTPASGIApp``) makes ``Route``
    treat it as ASGI and dispatch every HTTP method (GET/POST/DELETE) to it.

    It also completes the standalone GET stream that ``sse-starlette``
    cuts on shutdown (Trac /trac_mcp_server #248). ``sse-starlette``
    3.2.0 patches ``uvicorn.Server.handle_exit``, so on SIGTERM
    ``AppStatus.should_exit`` becomes True and every open
    ``EventSourceResponse`` cancels its task group BEFORE it sends the
    final empty ``more_body: False`` message; the response returns
    started but incomplete and uvicorn logs ``ASGI callable returned
    without completing response.`` at ERROR once per open stream, on
    every deploy. This sends that closing message itself, only when ALL
    of these hold:

    * the request is a GET: the standalone notification stream, where a
      clean end loses nothing. A POST's SSE stream carries a tool call's
      result; the SDK returns normally after the cut, so completing it
      would turn an aborted request into a clean 200 with no JSON-RPC
      result and the client could wait until its own timeout. A POST cut
      on shutdown keeps uvicorn's ERROR, an honest signal that a request
      was aborted;
    * ``handle_request`` returned (an exception from it propagates);
    * a response started and was not completed;
    * ``AppStatus.should_exit`` is True (and ``AppStatus`` imported).

    The SDK catches exceptions from the response on its SSE paths
    (``logger.exception("Error in standalone SSE response")`` for GET,
    ``"SSE response error"`` for POST) and returns normally, so a GET
    stream that died of a send error during shutdown also reaches this
    point started and not completed: the SDK has already logged the
    error, and the closing message is attempted on the same connection,
    which uvicorn drops silently once it has disconnected. Outside
    shutdown an unfinished response is a real bug and is left alone.

    The closing send runs after sse-starlette's task group has finished,
    so nothing cancels it, and a stalled client would block uvicorn's
    ``send`` in its flow-control drain until TCP gives up. It is bounded
    by ``_SHUTDOWN_CLOSE_TIMEOUT``; on timeout the response is left
    incomplete, uvicorn logs its ERROR for that one stuck stream and
    closes the transport, as before the fix.

    ``sse-starlette`` 3.7.1 and later send the closing message themselves
    on shutdown, for a POST as well as a GET, which is the clean 200 with
    no result described above. So ``pyproject.toml`` caps it below 3.7.1
    (Trac /trac_mcp_server #280); raising the cap needs a way to keep a
    cut POST incomplete first.
    """

    def __init__(
        self,
        session_manager: StreamableHTTPSessionManager,
        max_body_size: int = request_body_limit(0),
        *,
        modern: bool = False,
    ) -> None:
        self._session_manager = session_manager
        self._limiter = BodyLimiter(
            session_manager, max_body_size, modern=modern
        )

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http":
            await self._session_manager.handle_request(
                scope, receive, send
            )
            return

        started = False
        completed = False

        async def tracking_send(message: Message) -> None:
            nonlocal started, completed
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body" and not (
                message.get("more_body", False)
            ):
                completed = True
            await send(message)

        # Behind the auth middlewares, so an unauthenticated request is
        # 401 whatever protocol it asks for.
        await self._limiter.handle(scope, receive, tracking_send)
        if (
            scope.get("method") == "GET"
            and started
            and not completed
            and AppStatus is not None
            and AppStatus.should_exit
        ):
            logger.debug(
                "Completing a stream sse-starlette cut on shutdown"
            )
            with anyio.move_on_after(
                _SHUTDOWN_CLOSE_TIMEOUT
            ) as cancel_scope:
                await send(
                    {
                        "type": "http.response.body",
                        "body": b"",
                        "more_body": False,
                    }
                )
            if cancel_scope.cancelled_caught:
                logger.debug(
                    "Closing a cut stream timed out after %s s; "
                    "leaving it incomplete",
                    _SHUTDOWN_CLOSE_TIMEOUT,
                )


def build_http_app(
    mcp_server: Server, server_config: ServerConfig
) -> Starlette:
    """Build the Starlette app that serves ``mcp_server`` over streamable HTTP.

    Mounts the MCP endpoint at ``server_config.path`` and an unauthenticated
    ``GET /healthz`` for probes. DNS-rebinding protection is always on for
    the MCP endpoint; ``allowed_hosts``/``allowed_origins`` default to the
    configured bind address plus loopback, extended by config.
    """
    security_settings = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "127.0.0.1:*",
            "localhost:*",
            f"{server_config.host}:{server_config.port}",
            *server_config.allowed_hosts,
        ],
        allowed_origins=[
            "http://127.0.0.1:*",
            "http://localhost:*",
            *server_config.allowed_origins,
        ],
    )
    idle_timeout = (
        _OIDC_SESSION_IDLE_TIMEOUT
        if server_config.oidc_rpc_url
        else _SESSION_IDLE_TIMEOUT
    )
    max_body_size = request_body_limit(server_config.max_inline_bytes)
    session_manager = StreamableHTTPSessionManager(
        app=mcp_server,
        json_response=False,
        stateless=False,
        security_settings=security_settings,
        # Sessions are bounded (GHSA-84m7-p3x7-pcfv): in OIDC mode any
        # bearer token opens one. 24 h rather than the SDK's 30 minutes
        # because clients keep sessions open for hours. The idle clock
        # runs only while no request is in flight and no GET stream is
        # open; an expired session answers 404, the same as after a
        # daemon restart, and the client initializes a new one. In OIDC
        # mode it is 30 minutes: the token is not verified here, so anyone
        # who reaches the endpoint can fill the cap, and new clients are
        # refused until those sessions idle out.
        session_idle_timeout=idle_timeout,
        max_sessions=_MAX_SESSIONS,
        # Not the SDK's 4 MiB: attachments are uploaded inline as
        # base64. ``BodyLimiter`` sets the smaller limits.
        max_request_body_size=max_body_size,
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with session_manager.run():
            logger.info(
                "MCP streamable HTTP session manager started on %s:%d%s",
                server_config.host,
                server_config.port,
                server_config.path,
            )
            yield

    # Route (not Mount): Mount treats its path as a prefix and 307-redirects
    # a bare request at exactly that path to path + "/" -- most MCP HTTP
    # clients won't replay a POST body across a redirect.
    app = Starlette(
        routes=[
            Route("/healthz", _healthz, methods=["GET"]),
            Route(
                server_config.path,
                endpoint=_SessionManagerASGIApp(
                    session_manager,
                    max_body_size,
                    modern=server_config.modern_protocol,
                ),
            ),
        ],
        middleware=[
            Middleware(
                BearerAuthMiddleware,
                token=server_config.auth_token,
                identities=server_config.identities,
            ),
            Middleware(
                OidcTokenRequiredMiddleware,
                oidc_rpc_url=server_config.oidc_rpc_url,
            ),
        ],
        lifespan=lifespan,
    )
    # Read back by ``instances.caller_identity`` through the request's own
    # ``scope["app"]`` (Starlette sets it before the middleware stack).
    # App state rather than a module global: it travels with the app that
    # serves the request, so two apps in one process (tests) never share
    # it, and there is nothing to reset between tests.
    app.state.restart_holds = bool(server_config.restart_holds_dir)
    setattr(
        app.state,
        IDENTITIES_CONFIGURED_STATE,
        bool(server_config.identities),
    )
    return app


async def run_http(
    mcp_server: Server, server_config: ServerConfig
) -> None:
    """Serve ``mcp_server`` over streamable HTTP until cancelled.

    ``log_config=None`` stops uvicorn installing its own stdout/stderr log
    handlers -- logging is already configured by ``logger.setup_logging()``.
    """
    app = build_http_app(mcp_server, server_config)
    uvicorn_config = uvicorn.Config(
        app,
        host=server_config.host,
        port=server_config.port,
        log_config=None,
        # None is uvicorn's default: no bound.
        timeout_graceful_shutdown=(
            _MODERN_SHUTDOWN_TIMEOUT
            if server_config.modern_protocol
            else None
        ),
    )
    await uvicorn.Server(uvicorn_config).serve()
