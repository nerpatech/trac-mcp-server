"""Which credentials a request is served with, through a real HTTP server
and the production ``server`` (Trac /trac_mcp_server #343).

Real ``InstanceRegistry`` and ``TracClient`` objects; only the RPC methods
are replaced, to answer with the credentials of the client they were
called on. So an answer names whose credentials served the request.
"""

import contextlib
import threading
from types import SimpleNamespace

import anyio
import mcp.types as types
import pytest
from mcp.server import Server
from mcp.server import streamable_http as sdk_transport
from starlette.requests import Request

from trac_mcp_server import instances as instances_module
from trac_mcp_server.config import Config
from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.core.client import TracClient
from trac_mcp_server.instances import (
    MISSING_REQUEST,
    Identity,
    InstanceRegistry,
    caller_identity,
    current_request,
)
from trac_mcp_server.mcp import http_app
from trac_mcp_server.mcp import server as server_module
from trac_mcp_server.mcp.oidc import OidcClientCache

from .wire_harness import (
    TRAC_URL,
    free_port,
    http_request,
    open_session,
    rpc,
    running_app,
)

ALICE, BOB, STATIC = "token-alice", "token-bob", "token-static"
IDENTITIES = {
    ALICE: Identity(name="alice", username="alice-u", password="a"),
    BOB: Identity(name="bob", username="bob-u", password="b"),
}
RPC_URL = "http://trac.invalid/env-api/login/xmlrpc"


def _who(client: TracClient) -> str:
    return client.config.bearer_token or client.config.username


@pytest.fixture(autouse=True)
def _answer_with_credentials(monkeypatch):
    monkeypatch.setattr(TracClient, "validate_connection", _who)
    monkeypatch.setattr(
        TracClient,
        "list_wiki_pages",
        lambda self, *a, **k: [_who(self)],
    )


@contextlib.contextmanager
def _served(
    *,
    permissions: frozenset[str] | None = None,
    read_only: bool = False,
    oidc: bool = False,
):
    """The production server over HTTP, its globals filled as ``main()``
    fills them. Yields the port."""
    config = Config(trac_url=TRAC_URL, username="default", password="p")
    instances = InstanceRegistry(config, {})
    auth: dict = (
        {"oidc_rpc_url": RPC_URL}
        if oidc
        else {"auth_token": STATIC, "identities": IDENTITIES}
    )
    server_config = ServerConfig(
        transport="http",
        host="127.0.0.1",
        port=free_port(),
        read_only=read_only,
        **auth,
    )
    server_module.set_instances(instances)
    server_module.set_instance_registry(instances)
    server_module.set_registry(
        server_module.build_registry(
            server_module.advertised_specs(server_config, []),
            permissions,
            server_config,
        )
    )
    if oidc:
        server_module.set_oidc_cache(OidcClientCache(config, RPC_URL))
    try:
        with running_app(server_config) as port:
            yield port
    finally:
        server_module.set_instances(None)
        server_module.set_instance_registry(None)
        server_module.set_registry(None)
        server_module.set_oidc_cache(None)


def _bearer(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def _call(port, session, token, name="ping", request_id=1) -> str:
    """``tools/call`` on ``session`` with ``token``'s bearer; the text of
    the answer's first block."""
    status, _, answer = http_request(
        port,
        rpc("tools/call", {"name": name, "arguments": {}}, request_id),
        {**session, **_bearer(token)},
    )
    assert status == 200, (status, answer)
    assert answer["id"] == request_id
    return answer["result"]["content"][0]["text"]


def _read_index(port, session, token, request_id=1) -> str:
    status, _, answer = http_request(
        port,
        rpc(
            "resources/read",
            {"uri": "trac://wiki/_index"},
            request_id,
        ),
        {**session, **_bearer(token)},
    )
    assert status == 200, (status, answer)
    return answer["result"]["contents"][0]["text"]


def _served_as(who: str) -> str:
    return f"API version: {who}\n"


def _session_for(port, token):
    return open_session(port, headers=_bearer(token))[1]


@pytest.mark.parametrize(
    "token, who",
    [(ALICE, "alice-u"), (BOB, "bob-u"), (STATIC, "default")],
)
def test_token_selects_the_credentials(token, who):
    with _served() as port:
        session = _session_for(port, token)
        assert _served_as(who) in _call(port, session, token)
        assert who in _read_index(port, session, token)


class _PassThrough:
    def __init__(self, app, token=None, identities=None):
        self._app = app

    async def __call__(self, scope, receive, send):
        await self._app(scope, receive, send)


def test_unmarked_request_is_refused(monkeypatch):
    monkeypatch.setattr(http_app, "BearerAuthMiddleware", _PassThrough)
    with _served() as port:
        session = _session_for(port, None)
        for text in (
            _call(port, session, None),
            _read_index(port, session, None),
        ):
            assert text.startswith("Error (permission_denied)"), text
            assert "API version" not in text
            assert "# Wiki Pages" not in text


def _interleaved(monkeypatch, parties: int) -> None:
    """Hold every call between the wrapper setting the current request and
    the handler reading it until ``parties`` calls are there."""
    original = server_module._resolve_client
    arrived: list[int] = []

    async def gated(instance):
        arrived.append(1)
        round_end = -(-len(arrived) // parties) * parties
        with anyio.fail_after(10):
            while len(arrived) < round_end:
                await anyio.sleep(0.002)
        return await original(instance)

    monkeypatch.setattr(server_module, "_resolve_client", gated)


def _concurrently(*calls) -> list:
    results: list = [None] * len(calls)

    def run(i, call):
        try:
            results[i] = call()
        except BaseException as e:  # reported by the assertion
            results[i] = e

    threads = [
        threading.Thread(target=run, args=(i, c))
        for i, c in enumerate(calls)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return results


def _assert_no_crossing(
    port, sessions, tokens, expected, rounds=10
) -> None:
    for n in range(rounds):
        answers = _concurrently(
            *[
                lambda s=s, t=t, i=i, n=n: _call(
                    port, s, t, request_id=100 * (n + 1) + i
                )
                for i, (s, t) in enumerate(
                    zip(sessions, tokens, strict=True)
                )
            ]
        )
        for answer, who in zip(answers, expected, strict=True):
            assert _served_as(who) in str(answer), answers


def test_two_identities_on_separate_sessions(monkeypatch):
    _interleaved(monkeypatch, 2)
    with _served() as port:
        sessions = [_session_for(port, t) for t in (ALICE, BOB)]
        _assert_no_crossing(
            port, sessions, [ALICE, BOB], ["alice-u", "bob-u"]
        )


def _same_session_check(monkeypatch) -> None:
    _interleaved(monkeypatch, 2)
    with _served() as port:
        session = _session_for(port, ALICE)
        session.pop("Authorization")
        _assert_no_crossing(
            port,
            [session, session],
            [BOB, ALICE],
            ["bob-u", "alice-u"],
        )
        _assert_no_crossing(
            port,
            [session, session],
            [STATIC, BOB],
            ["default", "bob-u"],
        )


def test_each_bearer_is_served_on_one_session_id(monkeypatch):
    _same_session_check(monkeypatch)


def test_oidc_tokens_never_cross(monkeypatch):
    _interleaved(monkeypatch, 2)
    with _served(oidc=True) as port:
        sessions = [
            _session_for(port, t) for t in ("oidc-one", "oidc-two")
        ]
        _assert_no_crossing(
            port,
            sessions,
            ["oidc-one", "oidc-two"],
            ["oidc-one", "oidc-two"],
        )
        shared = dict(sessions[0])
        shared.pop("Authorization")
        _assert_no_crossing(
            port,
            [shared, shared],
            ["oidc-two", "oidc-one"],
            ["oidc-two", "oidc-one"],
        )
        answers = _concurrently(
            lambda: _read_index(port, shared, "oidc-two", 1001),
            lambda: _read_index(port, shared, "oidc-one", 1002),
        )
        assert "oidc-two" in str(answers[0]), answers
        assert "oidc-one" in str(answers[1]), answers


def test_read_only_mode_keeps_the_callers_credentials():
    with _served(read_only=True) as port:
        session = _session_for(port, ALICE)
        assert _served_as("alice-u") in _call(port, session, ALICE)
        assert "unknown_tool" in _call(
            port, session, ALICE, name="ticket_create"
        )


def test_permissions_filter_keeps_the_callers_credentials():
    with _served(permissions=frozenset({"WIKI_VIEW"})) as port:
        session = _session_for(port, BOB)
        assert "bob-u" in _read_index(port, session, BOB)
        assert "unknown_tool" in _call(
            port, session, BOB, name="ticket_get"
        )


def test_the_identity_reaches_worker_threads(monkeypatch):
    monkeypatch.setattr(
        TracClient,
        "validate_connection",
        lambda self: getattr(caller_identity(), "name", "none"),
    )
    with _served() as port:
        session = _session_for(port, ALICE)
        assert _served_as("alice") in _call(port, session, ALICE)


# -- the request object itself ------------------------------------------


def _fake_ctx(lifespan_context, request=None):
    return SimpleNamespace(
        request=request, lifespan_context=lifespan_context
    )


@pytest.mark.parametrize(
    "state, expected",
    [
        ({}, MISSING_REQUEST),
        (None, MISSING_REQUEST),
        ({server_module._STDIO_STATE: True}, None),
    ],
)
def test_a_missing_request_object_is_not_taken_for_stdio(
    state, expected
):
    seen = []

    async def handler(ctx, params):
        seen.append(current_request.get())

    anyio.run(
        server_module._in_request_context(handler),
        _fake_ctx(state),
        None,
    )
    assert seen == [expected]
    assert current_request.get() is None


@pytest.mark.parametrize("oidc", [False, True])
def test_a_missing_request_object_gets_no_credentials(oidc):
    config = Config(trac_url=TRAC_URL, username="default", password="p")
    server_module.set_instances(InstanceRegistry(config, {}))
    server_module.set_registry(
        server_module.build_registry(
            server_module.advertised_specs(ServerConfig(), []),
            None,
            ServerConfig(),
        )
    )
    if oidc:
        server_module.set_oidc_cache(OidcClientCache(config, RPC_URL))
    try:
        result = anyio.run(
            server_module._in_request_context(
                server_module._on_call_tool
            ),
            _fake_ctx({}),
            types.CallToolRequestParams(name="ping", arguments={}),
        )
    finally:
        server_module.set_instances(None)
        server_module.set_registry(None)
        server_module.set_oidc_cache(None)
    assert result.is_error
    assert result.content[0].text.startswith(
        "Error (permission_denied)"
    )


def test_the_context_is_reset_when_a_handler_raises():
    async def handler(ctx, params):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        anyio.run(
            server_module._in_request_context(handler),
            _fake_ctx({}),
            None,
        )
    assert current_request.get() is None


def test_every_request_handler_is_wrapped():
    """Only the SDK's own ``ping`` and ``server/discover``, which reach no
    Trac client, may be registered without the wrapper."""
    registered = server_module.server._request_handlers
    sdk_own = Server("probe")._request_handlers
    assert set(sdk_own) == {"ping", "server/discover"}
    for method, entry in registered.items():
        if method in sdk_own:
            own = sdk_own[method].handler
            assert getattr(
                entry.handler, "__func__", entry.handler
            ) is getattr(own, "__func__", own), method
        else:
            assert getattr(
                entry.handler, "sets_current_request", False
            ), f"{method} is not wrapped by _in_request_context"
    assert not server_module.server._notification_handlers


# -- the break the design guards against --------------------------------


def _set_in_asgi_middleware(monkeypatch) -> None:
    """Set the current request below the auth middleware instead of in the
    adapters' wrapper."""
    real = instances_module.current_request
    monkeypatch.setattr(
        server_module,
        "current_request",
        SimpleNamespace(
            get=real.get,
            set=lambda value: None,
            reset=lambda token: None,
        ),
    )
    original = http_app._SessionManagerASGIApp.__call__

    async def call(self, scope, receive, send):
        real.set(Request(scope))
        await original(self, scope, receive, send)

    monkeypatch.setattr(
        http_app._SessionManagerASGIApp, "__call__", call
    )


def test_setting_the_context_in_asgi_middleware_leaks_identities(
    monkeypatch,
):
    """A session's task keeps the context of the request that started it.
    mcp 2.4 copies each sending request's context onto its message, so the
    leak also needs that copy gone: plain anyio streams, as in 1.x."""

    class PlainStreams:
        def __class_getitem__(cls, item):
            return anyio.create_memory_object_stream

    _set_in_asgi_middleware(monkeypatch)
    monkeypatch.setattr(
        sdk_transport, "create_context_streams", PlainStreams
    )
    with pytest.raises(AssertionError):
        _same_session_check(monkeypatch)
