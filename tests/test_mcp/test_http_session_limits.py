"""The session manager's limits over streamable HTTP: an idle session is
closed after 24 hours (30 minutes in OIDC mode) and at most 10,000 are
open (Trac /trac_mcp_server
#345, GHSA-84m7-p3x7-pcfv). Attachments are uploaded inline, so a body
over the SDK's 4 MiB is served; the body limits are in
``test_http_body_limits.py`` (#355)."""

import http.client
import time
from contextlib import contextmanager

import pytest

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

# Short enough to wait out, long enough that back-to-back requests on a
# loaded machine stay inside it.
IDLE = 1.0
OIDC_URL = "https://trac.invalid/env/login/xmlrpc"


@contextmanager
def _serving(oidc_rpc_url: str | None = None):
    config = ServerConfig(
        transport="http",
        host="127.0.0.1",
        port=free_port(),
        oidc_rpc_url=oidc_rpc_url,
    )
    with served_globals(), running_app(config) as port:
        yield port


def _ping(port: int, session: dict[str, str]) -> int:
    status, _, _ = http_request(port, rpc("ping"), session)
    return status


@pytest.mark.parametrize(
    "oidc_rpc_url, idle_timeout",
    [(None, 24 * 60 * 60), (OIDC_URL, 30 * 60)],
)
def test_the_manager_gets_the_idle_timeout_and_the_session_cap(
    monkeypatch, oidc_rpc_url, idle_timeout
):
    made = []

    class Recording(http_app.StreamableHTTPSessionManager):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(
        http_app, "StreamableHTTPSessionManager", Recording
    )
    http_app.build_http_app(
        http_app.Server("t"),
        ServerConfig(
            transport="http",
            host="127.0.0.1",
            port=1,
            oidc_rpc_url=oidc_rpc_url,
        ),
    )
    assert made[0].session_idle_timeout == idle_timeout
    assert made[0].max_sessions == 10_000


def test_an_idle_session_expires_and_a_new_one_can_be_opened(
    monkeypatch,
):
    monkeypatch.setattr(http_app, "_SESSION_IDLE_TIMEOUT", IDLE)
    with _serving() as port:
        _, session = open_session(port)
        deadline = time.monotonic() + 10
        while True:
            # A probe restarts the idle clock, so each wait is longer
            # than the timeout.
            time.sleep(IDLE * 1.5)
            status = _ping(port, session)
            if status == 404 or time.monotonic() > deadline:
                break
        assert status == 404
        _, renewed = open_session(port)
        assert _ping(port, renewed) == 200


def test_a_session_with_an_open_get_stream_does_not_expire(monkeypatch):
    monkeypatch.setattr(http_app, "_SESSION_IDLE_TIMEOUT", IDLE)
    with _serving() as port:
        _, session = open_session(port)
        stream = http.client.HTTPConnection(
            "127.0.0.1", port, timeout=10
        )
        try:
            stream.request(
                "GET",
                "/mcp",
                headers={"Accept": "text/event-stream", **session},
            )
            assert stream.getresponse().status == 200
            time.sleep(IDLE * 2.5)
            assert _ping(port, session) == 200
        finally:
            stream.close()


def test_the_session_cap_refuses_new_sessions_only(monkeypatch):
    monkeypatch.setattr(http_app, "_MAX_SESSIONS", 2)
    with _serving() as port:
        _, first = open_session(port)
        _, second = open_session(port)
        status, _, answer = http_request(port, INITIALIZE)
        assert status == 503, answer
        assert _ping(port, first) == 200
        status, _, _ = http_request(
            port, headers=second, method="DELETE"
        )
        assert status == 200
        _, third = open_session(port)
        assert _ping(port, third) == 200


def test_made_up_tokens_fill_the_cap_only_until_they_idle_out(
    monkeypatch,
):
    """OIDC mode does not verify the token, so anyone can fill the cap."""
    monkeypatch.setattr(http_app, "_OIDC_SESSION_IDLE_TIMEOUT", IDLE)
    monkeypatch.setattr(http_app, "_MAX_SESSIONS", 2)
    with _serving(oidc_rpc_url=OIDC_URL) as port:
        for token in ("made-up-1", "made-up-2"):
            open_session(
                port, headers={"Authorization": f"Bearer {token}"}
            )
        newcomer = {"Authorization": "Bearer newcomer"}
        status, _, answer = http_request(port, INITIALIZE, newcomer)
        assert status == 503, answer
        # A refused initialize opens nothing, so polling does not keep
        # the two sessions alive.
        deadline = time.monotonic() + 10
        while status == 503 and time.monotonic() < deadline:
            time.sleep(0.1)
            status, _, answer = http_request(port, INITIALIZE, newcomer)
        assert status == 200, answer


def test_a_request_body_over_4_mib_is_served():
    config = ServerConfig(
        transport="http", host="127.0.0.1", port=free_port()
    )
    with served_globals(), running_app(config) as port:
        _, session = open_session(port)
        # Unknown tool: the answer proves the body was read and dispatched.
        status, _, answer = http_request(
            port,
            rpc(
                "tools/call",
                {
                    "name": "no_such_tool",
                    "arguments": {"content": "x" * (5 * 1024 * 1024)},
                },
            ),
            session,
        )
    assert status == 200, answer
    assert "no_such_tool" in answer["result"]["content"][0]["text"]
