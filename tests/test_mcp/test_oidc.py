"""Tests for mcp/oidc.py -- the per-user OIDC bearer-token client cache.

Covers extract_bearer_token() and OidcClientCache in isolation: header
parsing, token -> Config/TracClient wiring, missing-token rejection, and
caching/eviction. The transport-level "is a bearer token even present"
enforcement is tested separately in
test_http_app.py::TestOidcTokenRequired.
"""

import asyncio
import base64
import calendar
import hashlib
import http.server
import json
import logging
import threading
from unittest.mock import MagicMock, patch

import pytest
import requests

from trac_mcp_server.config import Config
from trac_mcp_server.core.client import TracClient
from trac_mcp_server.mcp import oidc as oidc_module
from trac_mcp_server.mcp.oidc import (
    MissingOidcTokenError,
    OidcClientCache,
    extract_bearer_token,
)
from trac_mcp_server.mcp.tools.ticket_write import _find_posted_comment


class TestExtractBearerToken:
    def test_none_header(self):
        assert extract_bearer_token(None) is None

    def test_empty_header(self):
        assert extract_bearer_token("") is None

    def test_missing_scheme(self):
        assert extract_bearer_token("just-a-token") is None

    def test_wrong_scheme(self):
        assert extract_bearer_token("Basic dXNlcjpwYXNz") is None

    def test_scheme_is_case_insensitive(self):
        assert extract_bearer_token("bearer the-token") == "the-token"
        assert extract_bearer_token("BEARER the-token") == "the-token"

    def test_extracts_token(self):
        assert extract_bearer_token("Bearer the-token") == "the-token"

    def test_blank_token_after_scheme(self):
        assert extract_bearer_token("Bearer ") is None
        assert extract_bearer_token("Bearer    ") is None

    def test_strips_whitespace(self):
        assert (
            extract_bearer_token("Bearer   the-token  ") == "the-token"
        )


@pytest.fixture
def base_config() -> Config:
    return Config(
        trac_url="https://trac.example.com/trac",
        username="service-account",
        password="service-secret",
    )


class TestOidcClientCache:
    def test_none_token_raises(self, base_config):
        cache = OidcClientCache(
            base_config,
            "https://trac.example.com/trac-api/login/xmlrpc",
        )
        with pytest.raises(MissingOidcTokenError):
            cache.get_client(None)

    def test_empty_token_raises(self, base_config):
        cache = OidcClientCache(
            base_config,
            "https://trac.example.com/trac-api/login/xmlrpc",
        )
        with pytest.raises(MissingOidcTokenError):
            cache.get_client("")

    def test_blank_token_raises(self, base_config):
        cache = OidcClientCache(
            base_config,
            "https://trac.example.com/trac-api/login/xmlrpc",
        )
        with pytest.raises(MissingOidcTokenError):
            cache.get_client("   ")

    def test_client_uses_bearer_auth_and_oidc_rpc_url(
        self, base_config
    ):
        oidc_rpc_url = "https://trac.example.com/trac-api/login/xmlrpc"
        cache = OidcClientCache(base_config, oidc_rpc_url)

        client = cache.get_client("the-users-token")

        assert client.rpc_url == oidc_rpc_url
        assert client.session.auth is None
        assert (
            client.session.headers["Authorization"]
            == "Bearer the-users-token"
        )

    def test_client_never_carries_the_shared_service_account(
        self, base_config
    ):
        """The whole point of this mode: the base Config's real
        username/password must never reach a per-user client."""
        cache = OidcClientCache(
            base_config,
            "https://trac.example.com/trac-api/login/xmlrpc",
        )

        client = cache.get_client("the-users-token")

        assert client.config.username == ""
        assert client.config.password == ""
        assert client.config.oidc_only is True

    def test_same_token_returns_cached_client(self, base_config):
        cache = OidcClientCache(
            base_config,
            "https://trac.example.com/trac-api/login/xmlrpc",
        )

        first = cache.get_client("token-a")
        second = cache.get_client("token-a")

        assert first is second

    def test_different_tokens_get_different_clients(self, base_config):
        cache = OidcClientCache(
            base_config,
            "https://trac.example.com/trac-api/login/xmlrpc",
        )

        client_a = cache.get_client("token-a")
        client_b = cache.get_client("token-b")

        assert client_a is not client_b
        assert (
            client_a.session.headers["Authorization"]
            == "Bearer token-a"
        )
        assert (
            client_b.session.headers["Authorization"]
            == "Bearer token-b"
        )

    def test_token_is_stripped(self, base_config):
        cache = OidcClientCache(
            base_config,
            "https://trac.example.com/trac-api/login/xmlrpc",
        )

        cached_via_raw = cache.get_client("  token-a  ")
        cached_via_stripped = cache.get_client("token-a")

        assert cached_via_raw is cached_via_stripped

    def test_cache_bounded_by_fifo_eviction(self, base_config):
        """A long-running process seeing many distinct short-lived
        Keycloak tokens must not grow this cache unboundedly."""
        from trac_mcp_server.mcp.oidc import _MAX_CACHED_CLIENTS

        cache = OidcClientCache(
            base_config,
            "https://trac.example.com/trac-api/login/xmlrpc",
        )

        for i in range(_MAX_CACHED_CLIENTS + 10):
            cache.get_client(f"token-{i}")

        assert len(cache._clients) == _MAX_CACHED_CLIENTS
        # The earliest tokens were evicted first.
        assert "token-0" not in cache._clients
        assert f"token-{_MAX_CACHED_CLIENTS + 9}" in cache._clients


class _Hello(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *_args):
        pass


class TestEviction:
    def _session_in_new_thread(self, client) -> requests.Session:
        sessions = []
        worker = threading.Thread(
            target=lambda: sessions.append(client.session)
        )
        worker.start()
        worker.join()
        return sessions[0]

    def test_evicting_a_client_closes_the_sessions_of_all_its_threads(
        self, base_config
    ):
        cache = OidcClientCache(base_config, "https://example.com/rpc")
        with patch("trac_mcp_server.mcp.oidc._MAX_CACHED_CLIENTS", 1):
            evicted = cache.get_client("first")
            sessions = [
                evicted.session,
                self._session_in_new_thread(evicted),
            ]
            assert sessions[0] is not sessions[1]
            with patch.object(requests.Session, "close") as close:
                cache.get_client("second")
        assert close.call_count == 2

    def test_a_client_that_stays_cached_is_not_closed(
        self, base_config
    ):
        cache = OidcClientCache(base_config, "https://example.com/rpc")
        _ = cache.get_client("first").session
        with patch.object(requests.Session, "close") as close:
            cache.get_client("second")
            cache.get_client("first")
        close.assert_not_called()

    def test_a_closed_client_can_still_finish_its_work(
        self, base_config
    ):
        """A call may still be running on the client when it is evicted."""
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _Hello
        )
        thread = threading.Thread(
            target=server.serve_forever, daemon=True
        )
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/rpc"
        try:
            client = OidcClientCache(base_config, url).get_client(
                "token"
            )
            assert client.session.get(url, timeout=5).status_code == 200
            client.close()
            assert client.session.get(url, timeout=5).status_code == 200
        finally:
            server.shutdown()
            server.server_close()


class TestCommentLookup:
    """ticket_update reads a new comment's number off the changelog. Under
    OIDC the client has no username to filter that changelog by."""

    _WHEN = "20261104T07:29:00"
    _EPOCH = str(calendar.timegm((2026, 11, 4, 7, 29, 0)) * 1_000_000)

    def _client(self, changelog) -> MagicMock:
        client = MagicMock()
        client.config = Config(
            trac_url="https://example.com/trac",
            username="",
            password="",
            bearer_token="token",
            oidc_only=True,
        )
        client.get_ticket_changelog.return_value = changelog
        return client

    def _find(self, changelog, comment="mine"):
        return asyncio.run(
            _find_posted_comment(
                self._client(changelog), 1, comment, None, self._EPOCH
            )
        )

    def test_the_number_is_found_without_a_username(self):
        posted = self._find(
            [[self._WHEN, "bob", "comment", "3", "mine", 1]]
        )
        assert posted.failure is None
        assert posted.number == 3

    def test_another_users_comment_in_the_same_second_is_told_apart(
        self,
    ):
        posted = self._find(
            [
                [self._WHEN, "alice", "comment", "3", "theirs", 1],
                [self._WHEN, "bob", "comment", "4", "mine", 1],
            ]
        )
        assert posted.number == 4


class TestRejectedTokens:
    """The reject list: tokens Trac answered 401 to (Trac /trac_mcp_server
    #205). Only a digest is kept, the list is bounded, and an entry
    expires."""

    _URL = "https://trac.example.com/trac-api/login/xmlrpc"

    def test_a_marked_token_is_rejected(self, base_config):
        cache = OidcClientCache(base_config, self._URL)
        assert not cache.is_rejected("tokA")
        cache.mark_rejected("tokA")
        assert cache.is_rejected("tokA")

    def test_an_unrelated_token_is_unaffected(self, base_config):
        cache = OidcClientCache(base_config, self._URL)
        cache.mark_rejected("tokA")
        assert not cache.is_rejected("tokB")

    def test_only_the_digest_is_stored(self, base_config):
        token = "secret-opaque-token-value"
        cache = OidcClientCache(base_config, self._URL)
        cache.mark_rejected(token)
        assert list(cache._rejected) == [
            hashlib.sha256(token.encode()).hexdigest()
        ]
        for key, value in cache._rejected.items():
            assert token not in key
            assert token not in repr(value)

    def test_marking_drops_the_cached_client_without_closing_it(
        self, base_config
    ):
        cache = OidcClientCache(base_config, self._URL)
        dead = cache.get_client("tokA")
        other = cache.get_client("tokB")
        with patch.object(TracClient, "close") as close:
            cache.mark_rejected("tokA")
        close.assert_not_called()
        assert cache.get_client("tokA") is not dead
        assert cache.get_client("tokB") is other

    def test_marking_a_token_with_no_client_is_fine(self, base_config):
        cache = OidcClientCache(base_config, self._URL)
        cache.mark_rejected("never-seen")
        assert cache.is_rejected("never-seen")

    def test_the_list_is_bounded_by_fifo_eviction(
        self, base_config, monkeypatch
    ):
        monkeypatch.setattr(oidc_module, "_MAX_REJECTED_TOKENS", 3)
        cache = OidcClientCache(base_config, self._URL)
        for i in range(5):
            cache.mark_rejected(f"token-{i}")
        assert len(cache._rejected) == 3
        assert not cache.is_rejected("token-0")
        assert not cache.is_rejected("token-1")
        assert cache.is_rejected("token-2")
        assert cache.is_rejected("token-4")

    def test_an_entry_expires_after_the_ttl(self, base_config):
        now = [1000.0]
        cache = OidcClientCache(
            base_config, self._URL, clock=lambda: now[0]
        )
        cache.mark_rejected("tokA")
        now[0] += oidc_module._REJECTED_TTL_SECONDS - 1
        assert cache.is_rejected("tokA")
        now[0] += 1
        assert not cache.is_rejected("tokA")
        assert cache._rejected == {}

    def test_marking_again_refreshes_the_timestamp(self, base_config):
        now = [1000.0]
        cache = OidcClientCache(
            base_config, self._URL, clock=lambda: now[0]
        )
        cache.mark_rejected("tokA")
        now[0] += oidc_module._REJECTED_TTL_SECONDS - 10
        cache.mark_rejected("tokA")
        now[0] += oidc_module._REJECTED_TTL_SECONDS - 10
        assert cache.is_rejected("tokA")
        now[0] += 10
        assert not cache.is_rejected("tokA")


class _Stub(http.server.BaseHTTPRequestHandler):
    """Answers 401 to every request, except that ``/redirect/307`` and
    ``/redirect/308`` answer a POST with that redirect to ``/denied``
    (which answers 401, like the rest)."""

    def _drain(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)

    def _deny(self):
        self.send_response(401)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        self._drain()
        if self.path.startswith("/redirect/"):
            self.send_response(int(self.path.rsplit("/", 1)[1]))
            self.send_header("Location", "/denied")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._deny()

    def do_GET(self):
        self._deny()

    def log_message(self, *_args):
        pass


@pytest.fixture
def stub_origin():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def always_401_url(stub_origin):
    return f"{stub_origin}/rpc"


class TestUnauthorizedCallback:
    """TracClient reports a 401 from its RPC endpoint to
    ``on_unauthorized``, against a real HTTP server. Only that: a 401 on
    any other request the session makes is not a statement about the
    token."""

    def _bearer_config(self, url: str) -> Config:
        return Config(
            trac_url=url,
            username="",
            password="",
            bearer_token="tokA",
            rpc_url_override=url,
            oidc_only=True,
        )

    def test_a_401_fires_the_callback_once_and_still_raises(
        self, always_401_url
    ):
        calls = []
        client = TracClient(
            self._bearer_config(always_401_url),
            on_unauthorized=lambda: calls.append(1),
        )
        with pytest.raises(requests.HTTPError):
            client.get_ticket(1)
        assert calls == [1]

    def test_basic_auth_client_does_not_fire_the_callback(
        self, always_401_url
    ):
        calls = []
        client = TracClient(
            Config(
                trac_url=always_401_url,
                username="user",
                password="pass",
            ),
            on_unauthorized=lambda: calls.append(1),
        )
        with pytest.raises(requests.HTTPError):
            client.get_ticket(1)
        assert calls == []

    def test_a_raising_callback_does_not_replace_the_error(
        self, always_401_url, caplog
    ):
        def boom():
            raise RuntimeError("bookkeeping failed")

        client = TracClient(
            self._bearer_config(always_401_url), on_unauthorized=boom
        )
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(requests.HTTPError):
                client.get_ticket(1)
        assert "bookkeeping failed" in caplog.text

    def test_no_callback_still_raises(self, always_401_url):
        client = TracClient(self._bearer_config(always_401_url))
        with pytest.raises(requests.HTTPError):
            client.get_ticket(1)

    def test_every_thread_reports(self, always_401_url):
        calls = []
        client = TracClient(
            self._bearer_config(always_401_url),
            on_unauthorized=lambda: calls.append(1),
        )

        def call():
            with pytest.raises(requests.HTTPError):
                client.get_ticket(1)

        call()
        worker = threading.Thread(target=call)
        worker.start()
        worker.join()
        assert calls == [1, 1]

    def test_a_401_on_a_non_rpc_get_does_not_fire_the_callback(
        self, stub_origin
    ):
        """The link probes and the render fetch GET pages on the session;
        this host answers a permission denial there with 401."""
        calls = []
        client = TracClient(
            self._bearer_config(f"{stub_origin}/rpc"),
            on_unauthorized=lambda: calls.append(1),
        )
        response = client.session.get(
            f"{stub_origin}/ticket/1", timeout=5
        )
        assert response.status_code == 401
        assert calls == []

    @pytest.mark.parametrize("code", [307, 308])
    def test_a_401_after_a_redirect_does_not_fire_the_callback(
        self, stub_origin, code
    ):
        """The 401 came from the redirect's target, not from the RPC
        URL."""
        calls = []
        client = TracClient(
            self._bearer_config(f"{stub_origin}/redirect/{code}"),
            on_unauthorized=lambda: calls.append(1),
        )
        with pytest.raises(requests.HTTPError) as raised:
            client.get_ticket(1)
        assert raised.value.response.history
        assert raised.value.response.url == f"{stub_origin}/denied"
        assert calls == []

    def test_a_cached_client_marks_its_own_token(self, always_401_url):
        cache = OidcClientCache(
            Config(trac_url=always_401_url, username="", password=""),
            always_401_url,
        )
        client = cache.get_client("tokA")
        cache.get_client("tokB")
        with pytest.raises(requests.HTTPError):
            client.get_ticket(1)
        assert cache.is_rejected("tokA")
        assert not cache.is_rejected("tokB")


def _jwt(claims: dict) -> str:
    def part(obj: dict) -> str:
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{part({'alg': 'RS256', 'typ': 'JWT'})}.{part(claims)}.c2ln"


class TestExpiredTokenPrune:
    """Clients of expired JWTs are dropped (Trac /trac_mcp_server #327)."""

    URL = "https://example.com/rpc"
    NOW = 1_800_000_000.0

    def _cache(self, base_config, now):
        return OidcClientCache(
            base_config, self.URL, wall_clock=lambda: now[0]
        )

    def test_an_expired_entry_is_dropped_and_its_client_closed(
        self, base_config
    ):
        now = [self.NOW]
        cache = self._cache(base_config, now)
        old = _jwt({"exp": self.NOW + 300})
        client = cache.get_client(old)
        now[0] = self.NOW + 400
        with patch.object(client, "close") as close:
            cache.get_client(_jwt({"exp": self.NOW + 700}))
        assert old not in cache._clients
        close.assert_called_once_with()

    def test_leeway_boundary(self, base_config):
        now = [self.NOW]
        cache = self._cache(base_config, now)
        inside = _jwt({"exp": self.NOW + 30})
        outside = _jwt({"exp": self.NOW + 31})
        cache.get_client(inside)
        cache.get_client(outside)
        cache.get_client("other-token")
        assert inside not in cache._clients
        assert outside in cache._clients

    def test_the_requested_token_is_not_pruned_in_its_own_call(
        self, base_config
    ):
        # The gate let the token through a moment ago; crossing into the
        # leeway between the gate's check and this one must not cost it its
        # warm client.
        now = [self.NOW]
        cache = self._cache(base_config, now)
        token = _jwt({"exp": self.NOW + 31})
        client = cache.get_client(token)
        now[0] = self.NOW + 1
        with patch.object(client, "close") as close:
            assert cache.get_client(token) is client
        close.assert_not_called()
        assert token in cache._clients

    def test_tokens_without_a_readable_exp_are_never_pruned(
        self, base_config
    ):
        now = [self.NOW]
        cache = self._cache(base_config, now)
        opaque = "opaque-token"
        no_exp = _jwt({"sub": "someone"})
        cache.get_client(opaque)
        cache.get_client(no_exp)
        now[0] = self.NOW + 10**9
        cache.get_client("another-opaque-token")
        assert opaque in cache._clients
        assert no_exp in cache._clients

    def test_refreshing_tokens_do_not_fill_the_cache(self, base_config):
        now = [self.NOW]
        cache = self._cache(base_config, now)
        for i in range(300):
            cache.get_client(_jwt({"exp": now[0] + 300, "n": i}))
            now[0] += 400
        assert len(cache._clients) == 1

    def test_a_live_client_is_returned_and_not_closed(
        self, base_config
    ):
        now = [self.NOW]
        cache = self._cache(base_config, now)
        live = _jwt({"exp": self.NOW + 3600})
        dying = _jwt({"exp": self.NOW + 100})
        client = cache.get_client(live)
        cache.get_client(dying)
        now[0] = self.NOW + 200
        with patch.object(client, "close") as close:
            again = cache.get_client(live)
            cache.get_client("a-third-token")
        assert again is client
        close.assert_not_called()
        assert dying not in cache._clients

    def test_mark_rejected_drops_the_entry(self, base_config):
        now = [self.NOW]
        cache = self._cache(base_config, now)
        token = _jwt({"exp": self.NOW + 3600})
        cache.get_client(token)
        assert token in cache._clients
        cache.mark_rejected(token)
        assert token not in cache._clients
