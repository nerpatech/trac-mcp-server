"""Tests for the streamable HTTP transport (mcp/http_app.py).

Drives the ASGI app with Starlette's TestClient as a context manager so
the lifespan runs and the StreamableHTTPSessionManager starts.
"""

import asyncio
import base64
import json
import logging
import re
import time

import mcp.types as types
from mcp.server import Server
from starlette.requests import Request
from starlette.testclient import TestClient

from trac_mcp_server import __version__, version
from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.instances import (
    IDENTITIES_CONFIGURED_STATE,
    Identity,
)
from trac_mcp_server.mcp.http_app import (
    _OIDC_EXPIRY_LEEWAY_SECONDS,
    BearerAuthMiddleware,
    OidcTokenRequiredMiddleware,
    _bearer_token_expired,
    build_http_app,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mcp_server() -> Server:
    """Minimal low-level MCP Server with one handler, for exercising the
    HTTP transport without the full trac-mcp-server tool registry."""

    async def _list_tools(ctx, params):
        return types.ListToolsResult(tools=[])

    return Server(
        "test-trac-mcp-server",
        version=__version__,
        on_list_tools=_list_tools,
    )


def _make_server_config(**overrides) -> ServerConfig:
    defaults = {
        "transport": "http",
        "host": "127.0.0.1",
        "port": 8080,
        "path": "/mcp",
    }
    defaults.update(overrides)
    return ServerConfig(**defaults)


_BASE_URL = "http://127.0.0.1:8080"
_INITIALIZE_PAYLOAD = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "test-client", "version": "0"},
    },
}
_MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


# ---------------------------------------------------------------------------
# /healthz
# ---------------------------------------------------------------------------


class TestHealthz:
    """The health endpoint is always reachable, with or without a token."""

    def test_healthz_reachable_without_token_configured(
        self, monkeypatch
    ):
        monkeypatch.setattr(version, "release_sha", lambda: None)
        app = build_http_app(_make_mcp_server(), _make_server_config())
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {
            "status": "ok",
            "release": "unknown",
        }

    def test_healthz_reports_the_release_when_one_is_stamped(
        self, monkeypatch
    ):
        monkeypatch.setattr(version, "release_sha", lambda: "ab" * 20)
        app = build_http_app(_make_mcp_server(), _make_server_config())
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {
            "status": "ok",
            "release": "ab" * 20,
        }

    def test_healthz_release_is_readable_without_a_token(
        self, monkeypatch
    ):
        monkeypatch.setattr(version, "release_sha", lambda: "ab" * 20)
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(auth_token="secret"),
        )
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json()["release"] == "ab" * 20

    def test_healthz_reachable_without_auth_header_when_token_configured(
        self,
    ):
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(auth_token="secret"),
        )
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.get("/healthz")
        assert response.status_code == 200


# ---------------------------------------------------------------------------
# Bearer auth on the MCP endpoint
# ---------------------------------------------------------------------------


class TestBearerAuth:
    """BearerAuthMiddleware gating of the configured MCP path."""

    def test_no_token_configured_endpoint_is_open(self):
        app = build_http_app(_make_mcp_server(), _make_server_config())
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.post(
                "/mcp", json=_INITIALIZE_PAYLOAD, headers=_MCP_HEADERS
            )
        assert response.status_code == 200

    def test_missing_auth_header_rejected(self):
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(auth_token="secret"),
        )
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.post(
                "/mcp", json=_INITIALIZE_PAYLOAD, headers=_MCP_HEADERS
            )
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"

    def test_wrong_token_rejected(self):
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(auth_token="secret"),
        )
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.post(
                "/mcp",
                json=_INITIALIZE_PAYLOAD,
                headers={
                    **_MCP_HEADERS,
                    "Authorization": "Bearer wrong",
                },
            )
        assert response.status_code == 401

    def test_correct_token_accepted_and_returns_session_id(self):
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(auth_token="secret"),
        )
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.post(
                "/mcp",
                json=_INITIALIZE_PAYLOAD,
                headers={
                    **_MCP_HEADERS,
                    "Authorization": "Bearer secret",
                },
            )
        assert response.status_code == 200
        assert "mcp-session-id" in response.headers

    def test_initialize_reports_project_version_not_sdk_version(self):
        """Regression guard: create_initialization_options() must report
        the project version, not the mcp SDK's, which requires
        Server(..., version=__version__) in server.py."""
        app = build_http_app(_make_mcp_server(), _make_server_config())
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.post(
                "/mcp", json=_INITIALIZE_PAYLOAD, headers=_MCP_HEADERS
            )
        assert f'"version":"{__version__}"' in response.text


# ---------------------------------------------------------------------------
# OIDC per-user token requirement
# ---------------------------------------------------------------------------


class TestOidcTokenRequired:
    """OidcTokenRequiredMiddleware gating when oidc_rpc_url is configured.

    Mirrors TestBearerAuth's shape -- same no-op-when-unconfigured,
    healthz-exempt, missing-header-rejected pattern -- but there is no
    "correct value" to accept: the standard Authorization header only needs
    to carry *some* bearer token, since validating it is Trac's own Apache
    layer's job (see mcp/oidc.py). It's the same header
    BearerAuthMiddleware's static token would otherwise occupy -- the two
    modes are mutually exclusive (enforced in config.validate_server_config,
    not here), so a ServerConfig with both set never reaches this app in
    practice.
    """

    def test_not_configured_no_bearer_required(self):
        """oidc_rpc_url unset -> completely unaffected, same as before
        this mode existed."""
        app = build_http_app(_make_mcp_server(), _make_server_config())
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.post(
                "/mcp", json=_INITIALIZE_PAYLOAD, headers=_MCP_HEADERS
            )
        assert response.status_code == 200

    def test_healthz_exempt_when_configured(self):
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(
                oidc_rpc_url="https://trac.example.com/trac-api/login/xmlrpc"
            ),
        )
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.get("/healthz")
        assert response.status_code == 200

    def test_missing_authorization_header_rejected(self):
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(
                oidc_rpc_url="https://trac.example.com/trac-api/login/xmlrpc"
            ),
        )
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.post(
                "/mcp", json=_INITIALIZE_PAYLOAD, headers=_MCP_HEADERS
            )
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"

    def test_wrong_scheme_rejected(self):
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(
                oidc_rpc_url="https://trac.example.com/trac-api/login/xmlrpc"
            ),
        )
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.post(
                "/mcp",
                json=_INITIALIZE_PAYLOAD,
                headers={
                    **_MCP_HEADERS,
                    "Authorization": "Basic dXNlcjpwYXNz",
                },
            )
        assert response.status_code == 401

    def test_blank_bearer_token_rejected(self):
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(
                oidc_rpc_url="https://trac.example.com/trac-api/login/xmlrpc"
            ),
        )
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.post(
                "/mcp",
                json=_INITIALIZE_PAYLOAD,
                headers={**_MCP_HEADERS, "Authorization": "Bearer "},
            )
        assert response.status_code == 401

    def test_present_bearer_token_accepted(self):
        """Any non-empty bearer token is admitted at this layer -- it's
        forwarded to Trac as-is, which is what actually validates it."""
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(
                oidc_rpc_url="https://trac.example.com/trac-api/login/xmlrpc"
            ),
        )
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.post(
                "/mcp",
                json=_INITIALIZE_PAYLOAD,
                headers={
                    **_MCP_HEADERS,
                    "Authorization": "Bearer the-users-own-keycloak-token",
                },
            )
        assert response.status_code == 200


# ---------------------------------------------------------------------------
# BearerAuthMiddleware identities (ticket #102) -- exercised at the raw
# ASGI level, below the full MCP protocol machinery TestBearerAuth above
# drives, so a downstream ``scope["trac_identity"]`` is directly visible.
# ---------------------------------------------------------------------------


async def _noop_receive():
    return {"type": "http.disconnect"}


class _RecordingApp:
    """A minimal downstream ASGI app that records the scope it receives
    and always answers 200, so the middleware's forwarding decision and
    its scope mutation can both be asserted independently of any real
    session/routing logic."""

    def __init__(self):
        self.received_scope: dict | None = None

    async def __call__(self, scope, receive, send):
        self.received_scope = scope
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            }
        )
        await send({"type": "http.response.body", "body": b""})


async def _call_middleware(
    middleware: BearerAuthMiddleware, token: str | None
) -> list[dict]:
    """Drive ``middleware`` with one bare ASGI request, no header at all
    when ``token`` is ``None``. Returns the messages sent to ``send``."""
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    headers = (
        [(b"authorization", f"Bearer {token}".encode())]
        if token is not None
        else []
    )
    scope = {"type": "http", "path": "/mcp", "headers": headers}
    await middleware(scope, _noop_receive, send)
    return sent


async def _call_middleware_raw(
    middleware: BearerAuthMiddleware,
    raw_headers: list[tuple[bytes, bytes]],
) -> list[dict]:
    """Like ``_call_middleware`` but with the header list given as raw
    wire bytes, so a test can send bytes a ``str`` token cannot spell
    and duplicate headers."""
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "path": "/mcp", "headers": raw_headers}
    await middleware(scope, _noop_receive, send)
    return sent


class TestBearerAuthMiddlewareHeaderBytes:
    """Trac /trac_mcp_server #282: tokens compare as bytes, so a
    non-ASCII credential is a 401 (not a TypeError 500), and the first
    duplicate Authorization header is the one checked."""

    _ALICE = Identity(name="alice", username="a", password="a-pw")

    async def test_non_ascii_header_against_static_token_is_401(self):
        middleware = BearerAuthMiddleware(
            _RecordingApp(), token="token"
        )
        sent = await _call_middleware_raw(
            middleware, [(b"authorization", b"Bearer t\xc3\xa9st")]
        )
        assert sent[0]["status"] == 401

    async def test_non_ascii_header_with_identities_is_401(self):
        middleware = BearerAuthMiddleware(
            _RecordingApp(),
            token="token",
            identities={"tok-alice": self._ALICE},
        )
        sent = await _call_middleware_raw(
            middleware, [(b"authorization", b"Bearer t\xc3\xa9st")]
        )
        assert sent[0]["status"] == 401

    async def test_non_ascii_static_token_admitted_by_utf8_bytes(self):
        app = _RecordingApp()
        middleware = BearerAuthMiddleware(app, token="t\u00e9st")
        sent = await _call_middleware_raw(
            middleware, [(b"authorization", b"Bearer t\xc3\xa9st")]
        )
        assert sent[0]["status"] == 200
        assert app.received_scope["trac_auth"] == "static"

    async def test_non_ascii_identity_token_admitted_and_marked(self):
        app = _RecordingApp()
        middleware = BearerAuthMiddleware(
            app, token=None, identities={"t\u00e9st": self._ALICE}
        )
        sent = await _call_middleware_raw(
            middleware, [(b"authorization", b"Bearer t\xc3\xa9st")]
        )
        assert sent[0]["status"] == 200
        assert app.received_scope["trac_identity"] is self._ALICE
        assert app.received_scope["trac_auth"] == "identity"

    async def test_latin1_only_byte_is_401(self):
        middleware = BearerAuthMiddleware(
            _RecordingApp(),
            token="token",
            identities={"tok-alice": self._ALICE},
        )
        sent = await _call_middleware_raw(
            middleware, [(b"authorization", b"Bearer \xff")]
        )
        assert sent[0]["status"] == 401

    async def test_first_of_duplicate_headers_wrong_is_401(self):
        middleware = BearerAuthMiddleware(_RecordingApp(), token="good")
        sent = await _call_middleware_raw(
            middleware,
            [
                (b"authorization", b"Bearer wrong"),
                (b"authorization", b"Bearer good"),
            ],
        )
        assert sent[0]["status"] == 401

    async def test_first_of_duplicate_headers_good_is_admitted(self):
        middleware = BearerAuthMiddleware(_RecordingApp(), token="good")
        sent = await _call_middleware_raw(
            middleware,
            [
                (b"authorization", b"Bearer good"),
                (b"authorization", b"Bearer wrong"),
            ],
        )
        assert sent[0]["status"] == 200


class TestBearerAuthMiddlewareIdentities:
    """BearerAuthMiddleware resolving a bearer token to zero, one, or
    many identities (ticket #102)."""

    async def test_legacy_token_accepted_no_identity_in_scope(self):
        app = _RecordingApp()
        middleware = BearerAuthMiddleware(app, token="legacy-token")

        sent = await _call_middleware(middleware, "legacy-token")

        assert sent[0]["status"] == 200
        assert "trac_identity" not in app.received_scope

    async def test_identity_token_accepted_and_stored(self):
        app = _RecordingApp()
        alice = Identity(name="alice", username="a", password="a-pw")
        middleware = BearerAuthMiddleware(
            app, token="legacy-token", identities={"tok-alice": alice}
        )

        sent = await _call_middleware(middleware, "tok-alice")

        assert sent[0]["status"] == 200
        assert app.received_scope["trac_identity"] is alice

    async def test_unknown_token_rejected(self):
        app = _RecordingApp()
        alice = Identity(name="alice", username="a", password="a-pw")
        middleware = BearerAuthMiddleware(
            app, token="legacy-token", identities={"tok-alice": alice}
        )

        sent = await _call_middleware(middleware, "wrong-token")

        assert sent[0]["status"] == 401
        assert app.received_scope is None

    async def test_identities_only_no_static_token_rejects_missing_token(
        self,
    ):
        """No TRAC_MCP_AUTH_TOKEN configured, only identities -- the
        endpoint is still gated, not the falsy-token "no-op" open case."""
        app = _RecordingApp()
        alice = Identity(name="alice", username="a", password="a-pw")
        middleware = BearerAuthMiddleware(
            app, token=None, identities={"tok-alice": alice}
        )

        sent = await _call_middleware(middleware, None)

        assert sent[0]["status"] == 401
        assert app.received_scope is None

    async def test_identities_only_no_static_token_accepts_identity(
        self,
    ):
        app = _RecordingApp()
        alice = Identity(name="alice", username="a", password="a-pw")
        middleware = BearerAuthMiddleware(
            app, token=None, identities={"tok-alice": alice}
        )

        sent = await _call_middleware(middleware, "tok-alice")

        assert sent[0]["status"] == 200
        assert app.received_scope["trac_identity"] is alice


class TestBearerAuthMiddlewareMarksAdmittedRequests:
    """Trac /trac_mcp_server #268 (L27): every request admitted while
    auth is active carries ``scope["trac_auth"]``, so ``caller_identity``
    can tell an admitted static-token request from one that never went
    through the middleware."""

    async def test_static_token_is_marked_static(self):
        app = _RecordingApp()
        middleware = BearerAuthMiddleware(app, token="legacy-token")

        await _call_middleware(middleware, "legacy-token")

        assert app.received_scope["trac_auth"] == "static"

    async def test_identity_token_is_marked_identity(self):
        app = _RecordingApp()
        alice = Identity(name="alice", username="a", password="a-pw")
        middleware = BearerAuthMiddleware(
            app, token="legacy-token", identities={"tok-alice": alice}
        )

        await _call_middleware(middleware, "tok-alice")

        assert app.received_scope["trac_auth"] == "identity"

    async def test_static_token_with_identities_configured_is_static(
        self,
    ):
        app = _RecordingApp()
        alice = Identity(name="alice", username="a", password="a-pw")
        middleware = BearerAuthMiddleware(
            app, token="legacy-token", identities={"tok-alice": alice}
        )

        await _call_middleware(middleware, "legacy-token")

        assert app.received_scope["trac_auth"] == "static"
        assert "trac_identity" not in app.received_scope

    async def test_identity_wins_when_both_tokens_match(self):
        app = _RecordingApp()
        alice = Identity(name="alice", username="a", password="a-pw")
        middleware = BearerAuthMiddleware(
            app, token="same-token", identities={"same-token": alice}
        )

        await _call_middleware(middleware, "same-token")

        assert app.received_scope["trac_auth"] == "identity"
        assert app.received_scope["trac_identity"] is alice

    async def test_rejected_request_is_never_forwarded(self):
        app = _RecordingApp()
        middleware = BearerAuthMiddleware(app, token="legacy-token")

        sent = await _call_middleware(middleware, "wrong")

        assert sent[0]["status"] == 401
        assert app.received_scope is None

    async def test_no_auth_configured_leaves_scope_unmarked(self):
        app = _RecordingApp()
        middleware = BearerAuthMiddleware(app, token=None)

        await _call_middleware(middleware, None)

        assert "trac_auth" not in app.received_scope


class TestAppRecordsIdentitiesConfigured:
    def test_state_is_true_with_identities(self):
        alice = Identity(name="alice", username="a", password="a-pw")
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(identities={"tok-alice": alice}),
        )
        assert getattr(app.state, IDENTITIES_CONFIGURED_STATE) is True

    def test_state_is_false_without_identities(self):
        app = build_http_app(
            _make_mcp_server(), _make_server_config(auth_token="s")
        )
        assert getattr(app.state, IDENTITIES_CONFIGURED_STATE) is False


# ---------------------------------------------------------------------------
# DNS-rebinding / Host header validation
# ---------------------------------------------------------------------------


class TestHostValidation:
    """TransportSecuritySettings.allowed_hosts gates the MCP endpoint."""

    def test_unrecognized_host_header_rejected(self):
        app = build_http_app(_make_mcp_server(), _make_server_config())
        with TestClient(
            app, base_url="http://evil.example.com"
        ) as client:
            response = client.post(
                "/mcp", json=_INITIALIZE_PAYLOAD, headers=_MCP_HEADERS
            )
        assert response.status_code == 421

    def test_extra_allowed_host_from_config_accepted(self):
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(allowed_hosts=["extra.example.com:*"]),
        )
        with TestClient(
            app, base_url="http://extra.example.com:8080"
        ) as client:
            response = client.post(
                "/mcp", json=_INITIALIZE_PAYLOAD, headers=_MCP_HEADERS
            )
        assert response.status_code == 200


# ---------------------------------------------------------------------------
# Bare path (no trailing slash) is served directly, no redirect
# ---------------------------------------------------------------------------


class TestNoTrailingSlashRedirect:
    """A bare request at server_config.path must not 307-redirect.

    Regression guard: Mount() treats its path as a prefix and redirects
    "/mcp" -> "/mcp/"; most MCP HTTP clients won't replay a POST body
    across a redirect, so the endpoint must be reachable at the exact
    configured path.
    """

    def test_bare_path_post_is_not_redirected(self):
        app = build_http_app(_make_mcp_server(), _make_server_config())
        with TestClient(
            app, base_url=_BASE_URL, follow_redirects=False
        ) as client:
            response = client.post(
                "/mcp", json=_INITIALIZE_PAYLOAD, headers=_MCP_HEADERS
            )
        assert response.status_code == 200


class TestOidcDuplicateAuthorizationHeaders:
    """The middleware must gate on the header _resolve_client() then uses,
    which reads request.headers: Starlette returns the first duplicate."""

    def _run(self, headers: list[tuple[bytes, bytes]]):
        seen = []

        async def inner(scope, _receive, _send):
            seen.append(Request(scope).headers.get("authorization"))

        statuses = []

        async def send(message):
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        middleware = OidcTokenRequiredMiddleware(
            inner, "https://trac.example.com/trac-api/login/xmlrpc"
        )
        asyncio.run(
            middleware(
                {"type": "http", "path": "/mcp", "headers": headers},
                None,
                send,
            )
        )
        return seen, statuses

    def test_gates_on_the_first_header(self):
        seen, statuses = self._run(
            [
                (b"authorization", b"Basic not-a-bearer-token"),
                (b"authorization", b"Bearer BBB"),
            ]
        )
        assert seen == []
        assert statuses == [401]

    def test_the_gated_header_is_the_one_that_gets_used(self):
        seen, statuses = self._run(
            [
                (b"authorization", b"Bearer AAA"),
                (b"authorization", b"Bearer BBB"),
            ]
        )
        assert seen == ["Bearer AAA"]
        assert statuses == []


# ---------------------------------------------------------------------------
# Expired OIDC tokens
# ---------------------------------------------------------------------------


def _jwt(claims: dict) -> str:
    def part(obj: dict) -> str:
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{part({'alg': 'RS256', 'typ': 'JWT'})}.{part(claims)}.c2ln"


class TestOidcExpiredToken:
    """An expired JWT gets a 401 from the MCP endpoint, so the client
    refreshes it, instead of a tool result that only quotes Trac's 401."""

    _OIDC_URL = "https://trac.example.com/trac-api/login/xmlrpc"

    def _post(self, token: str):
        app = build_http_app(
            _make_mcp_server(),
            _make_server_config(oidc_rpc_url=self._OIDC_URL),
        )
        with TestClient(app, base_url=_BASE_URL) as client:
            return client.post(
                "/mcp",
                json=_INITIALIZE_PAYLOAD,
                headers={
                    **_MCP_HEADERS,
                    "Authorization": f"Bearer {token}",
                },
            )

    def test_expired_jwt_rejected_with_invalid_token(self):
        response = self._post(_jwt({"exp": int(time.time()) - 60}))
        assert response.status_code == 401
        assert (
            'error="invalid_token"'
            in response.headers["www-authenticate"]
        )

    def test_rejection_is_logged_without_the_token(self, caplog):
        token = _jwt({"exp": int(time.time()) - 60, "sub": "alice"})
        with caplog.at_level(
            logging.INFO, logger="trac_mcp_server.mcp.http_app"
        ):
            response = self._post(token)
        assert response.status_code == 401
        records = [
            r
            for r in caplog.records
            if r.name == "trac_mcp_server.mcp.http_app"
            and "expired" in r.getMessage()
        ]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO
        message = records[0].getMessage()
        assert token not in caplog.text
        assert token.split(".")[1] not in caplog.text
        assert "alice" not in caplog.text
        match = re.search(r"expired (\d+) s ago", message)
        assert match is not None
        assert 60 <= int(match.group(1)) <= 65

    def test_valid_jwt_accepted(self):
        response = self._post(_jwt({"exp": int(time.time()) + 3600}))
        assert response.status_code == 200

    def test_opaque_token_accepted(self):
        response = self._post("opaque-token-value")
        assert response.status_code == 200

    def test_not_configured_ignores_expiry(self):
        app = build_http_app(_make_mcp_server(), _make_server_config())
        with TestClient(app, base_url=_BASE_URL) as client:
            response = client.post(
                "/mcp",
                json=_INITIALIZE_PAYLOAD,
                headers={
                    **_MCP_HEADERS,
                    "Authorization": "Bearer "
                    + _jwt({"exp": int(time.time()) - 60}),
                },
            )
        assert response.status_code == 200


class TestBearerTokenExpired:
    def test_past_exp(self):
        assert _bearer_token_expired(_jwt({"exp": 1000}), now=2000)

    def test_future_exp(self):
        assert not _bearer_token_expired(_jwt({"exp": 5000}), now=2000)

    def test_within_leeway_counts_as_expired(self):
        assert _bearer_token_expired(_jwt({"exp": 2010}), now=2000)

    def test_leeway_is_thirty_seconds(self):
        assert _OIDC_EXPIRY_LEEWAY_SECONDS == 30

    def test_exp_exactly_at_the_leeway_edge_is_expired(self):
        exp = 2000 + _OIDC_EXPIRY_LEEWAY_SECONDS
        assert (
            _bearer_token_expired(_jwt({"exp": exp}), now=2000) is True
        )

    def test_exp_one_second_past_the_leeway_edge_is_not_expired(self):
        exp = 2000 + _OIDC_EXPIRY_LEEWAY_SECONDS + 1
        assert (
            _bearer_token_expired(_jwt({"exp": exp}), now=2000) is False
        )

    def test_characters_outside_base64url_are_not_a_jwt(self):
        # urlsafe_b64decode drops these silently, which decoded this to
        # {"exp":1} and answered 401.
        token = "x.eyJ~!*leHAiOjF9.y"
        assert _bearer_token_expired(token, now=2000) is False

    def test_no_exp(self):
        assert not _bearer_token_expired(_jwt({"sub": "x"}), now=2000)

    def test_non_numeric_exp(self):
        assert not _bearer_token_expired(
            _jwt({"exp": "soon"}), now=2000
        )
        assert not _bearer_token_expired(_jwt({"exp": True}), now=2000)

    def test_not_a_jwt(self):
        assert not _bearer_token_expired("abc", now=2000)
        assert not _bearer_token_expired("a.!!!.c", now=2000)
        assert not _bearer_token_expired("a.bm90IGpzb24.c", now=2000)

    def test_deeply_nested_payload_passes_through(self):
        nested = b"[" * 100000 + b"]" * 100000
        payload = base64.urlsafe_b64encode(nested).rstrip(b"=").decode()
        assert not _bearer_token_expired(f"a.{payload}.c", now=2000)
