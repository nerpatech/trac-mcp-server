"""How the restart notice and the hold tools are wired into the server
(Trac /trac_mcp_server #367)."""

import importlib.util
import logging
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx2
import mcp.types as types
import pytest

from trac_mcp_server.cli.client import _instance_line, _result_text
from trac_mcp_server.config import Config
from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.instances import (
    Identity,
    InstanceRegistry,
    current_request,
)
from trac_mcp_server.mcp import http_app, restart
from trac_mcp_server.mcp import server as server_module
from trac_mcp_server.mcp.tools import ALL_SPECS

from .test_http_identity import _client_session
from .wire_harness import TRAC_URL, fake_client, free_port, running_app

HOLD_TOOLS = {
    "restart_hold_take",
    "restart_hold_release",
    "restart_hold_list",
}
TAKE = {"minutes": 5, "reason": "writes", "holder": "t s m"}
FAR = 4_000_000_000


@pytest.fixture
def holds(tmp_path):
    path = tmp_path / "holds"
    path.mkdir()
    return path


@pytest.fixture
def notice(tmp_path):
    return tmp_path / "notice"


def write_notice(path, text="deploy soon"):
    path.write_text(f"text={text}\nends={FAR}\n")


@contextmanager
def served(server_config, notice=None, client=None, config=None):
    """The server module's state as ``main()`` sets it."""
    config = config or Config(
        trac_url=TRAC_URL, username="u", password="p"
    )
    instances = InstanceRegistry(config, {})
    instances.seed_default(client or fake_client())
    server_module.set_instances(instances)
    server_module.set_instance_registry(instances)
    server_module.set_registry(
        server_module.build_registry(
            server_module.advertised_specs(server_config, []),
            None,
            server_config,
        )
    )
    restart.configure(
        server_config.restart_holds_dir,
        str(notice) if notice else server_config.restart_notice_file,
    )
    try:
        yield
    finally:
        restart.configure(None, None)
        server_module.set_instances(None)
        server_module.set_instance_registry(None)
        server_module.set_registry(None)
        server_module.set_oidc_cache(None)


def on(holds, **kwargs):
    return ServerConfig(restart_holds_dir=str(holds), **kwargs)


def names(server_config):
    registry = server_module.build_registry(
        server_module.advertised_specs(server_config, []),
        None,
        server_config,
    )
    return [tool.name for tool in registry.list_tools()]


def texts(result):
    return [block.text for block in result.content]


# --- off --------------------------------------------------------------


async def test_off_lists_no_hold_tool_and_adds_no_notice(notice):
    assert names(ServerConfig()) == [
        spec.tool.name for spec in [server_module.PING_SPEC] + ALL_SPECS
    ]
    write_notice(notice)
    with served(ServerConfig()):
        result = await server_module.handle_call_tool("ping", {})
        refused = await server_module.handle_call_tool(
            "restart_hold_list", {}
        )
    assert "server_notice" not in result.structured_content
    assert not any("[notice:" in t for t in texts(result))
    assert "unknown_tool" in texts(refused)[0]


def _healthz_keys(server_config):
    port = free_port()
    config = server_config.model_copy(
        update={"transport": "http", "port": port}
    )
    with running_app(config):
        return httpx2.get(f"http://127.0.0.1:{port}/healthz").json()


def test_healthz_off_has_two_keys():
    assert set(_healthz_keys(ServerConfig())) == {"status", "release"}


def test_healthz_on_says_restart_holds(holds):
    body = _healthz_keys(on(holds))
    assert set(body) == {"status", "release", "restart_holds"}
    assert body["restart_holds"] is True


# --- on ---------------------------------------------------------------


def test_hold_tools_are_listed_without_instance(holds):
    specs = server_module.advertised_specs(on(holds), [])
    assert [s.tool.name for s in specs[-3:]] == [
        "restart_hold_take",
        "restart_hold_release",
        "restart_hold_list",
    ]
    for spec in specs[-3:]:
        schema = spec.tool.input_schema
        assert "instance" not in schema["properties"]
        assert schema["additionalProperties"] is False


def test_read_only_leaves_only_the_list(holds):
    served_names = set(names(on(holds, read_only=True)))
    assert served_names & HOLD_TOOLS == {"restart_hold_list"}


async def test_a_hold_tool_reaches_no_instance(holds):
    with served(on(holds)):
        with patch.object(server_module, "_resolve_client") as resolve:
            result = await server_module.handle_call_tool(
                "restart_hold_take", {**TAKE, "instance": "/nowhere"}
            )
    resolve.assert_not_called()
    assert not result.is_error
    assert "instance" not in result.structured_content
    assert not any("[instance:" in t for t in texts(result))


async def test_a_hold_tool_works_outside_the_allowlist(holds):
    config = Config(
        trac_url=TRAC_URL,
        username="u",
        password="p",
        allowed_instances=frozenset({"http://trac.invalid/other"}),
    )
    with served(on(holds), config=config):
        ping = await server_module.handle_call_tool("ping", {})
        listed = await server_module.handle_call_tool(
            "restart_hold_list", {}
        )
    assert "instance_not_allowed" in texts(ping)[0]
    assert not listed.is_error


@pytest.mark.parametrize(
    "name, args",
    [
        ("ping", {}),
        ("no_such_tool", {}),
        ("ping", {"instance": "nope"}),
    ],
)
async def test_every_result_carries_the_notice(notice, name, args):
    write_notice(notice)
    with served(ServerConfig(), notice=notice):
        result = await server_module.handle_call_tool(name, args)
    assert texts(result)[-1] == "[notice: deploy soon]"
    if result.structured_content is not None:
        assert result.structured_content["server_notice"] == (
            "deploy soon"
        )


async def test_a_notice_written_during_a_call_is_on_it(notice):
    client = fake_client()

    def validate():
        write_notice(notice)
        return [1, 2, 0]

    client.validate_connection.side_effect = validate
    with served(ServerConfig(), notice=notice, client=client):
        result = await server_module.handle_call_tool("ping", {})
    assert texts(result)[-1] == "[notice: deploy soon]"


async def test_the_readers_of_a_result_still_find_the_instance(notice):
    path = Path(__file__).parents[2] / "scripts" / "daemon_smoke.py"
    spec = importlib.util.spec_from_file_location("restart_smoke", path)
    assert spec and spec.loader
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    write_notice(notice)
    with served(ServerConfig(), notice=notice):
        result = await server_module.handle_call_tool("ping", {})
    assert texts(result)[-1] == "[notice: deploy soon]"
    expected = "[instance: /env (server_default)]"
    assert _instance_line(_result_text(result)) == expected
    assert smoke.answered_instance(result) == ("/env", "server_default")
    result.structured_content = None
    assert smoke.answered_instance(result) == ("/env", "server_default")


async def test_under_oidc_only_structured_content(notice):
    write_notice(notice)
    cache = MagicMock()
    cache.get_client.return_value = fake_client()
    request = MagicMock()
    request.headers = {"authorization": "Bearer abc"}
    with served(ServerConfig(), notice=notice):
        server_module.set_oidc_cache(cache)
        token = current_request.set(request)
        try:
            result = await server_module.handle_call_tool("ping", {})
        finally:
            current_request.reset(token)
    assert result.structured_content["server_notice"] == "deploy soon"
    assert not any("[notice:" in t for t in texts(result))


async def test_a_schema_error_has_no_notice(holds, notice):
    write_notice(notice)
    params = types.CallToolRequestParams(
        name="restart_hold_take", arguments={**TAKE, "minutes": 61}
    )
    with served(on(holds), notice=notice):
        result = await server_module._on_call_tool(MagicMock(), params)
    assert texts(result) == [
        "Input validation error: 61 is greater than the maximum of 60"
    ]
    assert result.structured_content is None


async def test_two_sessions_over_http(holds, notice):
    port = free_port()
    config = on(holds, transport="http", port=port)
    base = f"http://127.0.0.1:{port}"
    with served(config, notice=notice), running_app(config):
        async with _client_session(base, None) as first:
            async with _client_session(base, None) as second:
                listed = await first.list_tools()
                assert HOLD_TOOLS <= {t.name for t in listed.tools}
                taken = await first.call_tool("restart_hold_take", TAKE)
                assert not taken.is_error
                write_notice(notice)
                seen = await second.call_tool("restart_hold_list", {})
                again = await first.call_tool("ping", {})
    assert [h["id"] for h in seen.structured_content["holds"]] == [
        taken.structured_content["id"]
    ]
    for result in (seen, again):
        assert texts(result)[-1] == "[notice: deploy soon]"


# --- the caller's identity (#268) -------------------------------------


def _hold_calls(hold_id):
    return [
        ("restart_hold_take", TAKE),
        ("restart_hold_release", {"id": hold_id}),
        ("restart_hold_list", {}),
    ]


def _assert_refused(results, holds, hold_id):
    for result in results:
        assert result.is_error
        assert texts(result)[0].startswith("Error (permission_denied)")
    assert [p.name for p in holds.iterdir()] == [f"{hold_id}.hold"]


async def test_no_hold_tool_without_the_http_request(holds):
    with served(on(holds)):
        hold_id = restart.take_hold(5, "r", "h")[0].id
        call = server_module._in_request_context(
            server_module._on_call_tool
        )
        results = [
            await call(
                SimpleNamespace(request=None, lifespan_context={}),
                types.CallToolRequestParams(name=name, arguments=args),
            )
            for name, args in _hold_calls(hold_id)
        ]
    _assert_refused(results, holds, hold_id)


class _PassThrough:
    def __init__(self, app, token=None, identities=None):
        self._app = app

    async def __call__(self, scope, receive, send):
        await self._app(scope, receive, send)


async def test_no_hold_tool_for_an_unmarked_request(holds, monkeypatch):
    monkeypatch.setattr(http_app, "BearerAuthMiddleware", _PassThrough)
    port = free_port()
    config = on(
        holds,
        transport="http",
        port=port,
        identities={
            "token-alice": Identity(
                name="alice", username="alice-u", password="a"
            )
        },
    )
    with served(config), running_app(config):
        hold_id = restart.take_hold(5, "r", "h")[0].id
        async with _client_session(
            f"http://127.0.0.1:{port}", None
        ) as session:
            results = [
                await session.call_tool(name, args)
                for name, args in _hold_calls(hold_id)
            ]
    _assert_refused(results, holds, hold_id)


# --- main() -----------------------------------------------------------


async def _run_main(server_config, during):
    @asynccontextmanager
    async def _lifespan(config_overrides=None):
        yield {
            "instances": InstanceRegistry(
                Config(trac_url=TRAC_URL, username="u", password="p"),
                {},
            ),
            "client": MagicMock(),
        }

    async def _serve(_server, _config):
        during()

    with (
        patch.object(
            server_module,
            "bootstrap_server_config",
            return_value=server_config,
        ),
        patch.object(server_module, "setup_logging"),
        patch.object(
            server_module, "load_declared_instances", return_value=[]
        ),
        patch.object(server_module, "server_lifespan", _lifespan),
        patch.object(server_module, "run_http", _serve),
    ):
        await server_module.main()


async def test_main_sets_and_clears_the_state(holds, notice, caplog):
    write_notice(notice)
    seen = []
    config = on(
        holds, transport="http", restart_notice_file=str(notice)
    )
    with caplog.at_level(logging.INFO):
        await _run_main(
            config, lambda: seen.append(restart.current_notice())
        )
    assert seen[0].text == "deploy soon"
    assert restart.current_notice() is None
    lines = [
        r.getMessage()
        for r in caplog.records
        if "restart_holds_dir=" in r.getMessage()
    ]
    assert len(lines) == 1
    assert str(holds) in lines[0] and str(notice) in lines[0]
    # The test's notice directory is writable, which is warned about.
    assert any(
        r.levelno == logging.WARNING and str(notice) in r.getMessage()
        for r in caplog.records
    )


async def test_main_warns_and_creates_nothing(tmp_path, caplog):
    missing = tmp_path / "gone"
    seen = []
    with caplog.at_level(logging.INFO):
        await _run_main(
            on(missing, transport="http"), lambda: seen.append(True)
        )
    assert seen == [True]
    assert not missing.exists()
    assert any(
        r.levelno == logging.WARNING and str(missing) in r.getMessage()
        for r in caplog.records
    )
