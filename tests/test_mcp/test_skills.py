"""The ``trac-tickets`` skill over MCP (Trac /trac_mcp_server #340).

A real SDK client against the production server: over HTTP and stdio, on
2026-07-28 and 2025-11-25. The skill is served exactly when
``ticket_update`` is, because it tells the client how to write; the
filters here are built by the real ``build_registry``, from the shipped
scenario permission files.
"""

import contextlib
import os
import sys
from pathlib import Path

import anyio
import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.extensions.skills.client import SkillsClientExtension
from mcp.shared.exceptions import MCPError

from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.mcp import server as server_module

from .wire_harness import (
    MODERN,
    free_port,
    running_app,
    served_globals,
)

REPO = Path(__file__).resolve().parents[2]
SKILL_DIR = REPO / "src" / "trac_mcp_server" / "skills" / "trac-tickets"
SCENARIOS = REPO / "scripts" / "scenarios"
EXTENSION = "io.modelcontextprotocol/skills"
SKILL_URI = "skill://trac-tickets/SKILL.md"
FILES = ("SKILL.md", "references/tracwiki-syntax.md")
URIS = sorted(f"skill://trac-tickets/{path}" for path in FILES)
WIKI_INDEX = "trac://wiki/_index"
HANDSHAKE = "2025-11-25"

_STDIO_SERVER = """
import asyncio, sys
sys.path.insert(0, {tests!r})
from test_mcp.wire_harness import served_globals
from trac_mcp_server.mcp import server

with served_globals():
    asyncio.run(server._run_stdio(modern=True))
"""


def _registry(profile: str | None = None, **config):
    server_config = ServerConfig(**config)
    allowed = (
        server_module.load_permissions_file(
            str(SCENARIOS / f"{profile}.permissions")
        )
        if profile
        else None
    )
    return server_module.build_registry(
        server_module.advertised_specs(server_config, []),
        allowed,
        server_config,
    )


@contextlib.contextmanager
def _http(version: str, **filters):
    """The production server over HTTP; yields its URL."""
    server_config = ServerConfig(
        transport="http",
        host="127.0.0.1",
        port=free_port(),
        modern_protocol=version == MODERN,
    )
    with served_globals():
        server_module.set_registry(_registry(**filters))
        with running_app(server_config) as port:
            yield f"http://127.0.0.1:{port}/mcp"


@contextlib.contextmanager
def _stdio(version: str):
    yield StdioServerParameters(
        command=sys.executable,
        args=["-c", _STDIO_SERVER.format(tests=str(REPO / "tests"))],
        env={**os.environ, "PYTHONPATH": str(REPO / "src")},
    )


def _with_client(target, version: str, body) -> None:
    async def run():
        with anyio.fail_after(60):
            async with Client(
                target,
                mode="auto" if version == MODERN else "legacy",
                extensions=[SkillsClientExtension()],
            ) as client:
                assert client.protocol_version == version
                await body(
                    client, client.extension(SkillsClientExtension)
                )

    anyio.run(run)


@pytest.mark.parametrize("version", [MODERN, HANDSHAKE])
@pytest.mark.parametrize("transport", [_http, _stdio])
def test_the_skill_is_listed_and_read(transport, version):
    async def body(client, skills):
        listed = (await skills.list_skills()).skills
        assert [skill.uri for skill in listed] == [SKILL_URI]
        skill = (await skills.get_skill(SKILL_URI)).skill
        assert skill == listed[0]
        assert skill.frontmatter["name"] == "trac-tickets"
        assert sorted(r.uri for r in skill.resources) == URIS
        for path in FILES:
            # read_file verifies the digest and the size.
            file = await skills.read_file(skill, path)
            assert file.content == (SKILL_DIR / path).read_bytes()
        uris = [
            r.uri for r in (await client.list_resources()).resources
        ]
        assert sorted(uris) == sorted([*URIS, WIKI_INDEX])

    with transport(version) as target:
        _with_client(target, version, body)


# (id, registry kwargs, skill served, wiki resources served)
FILTERS = [
    pytest.param({}, True, True, id="no_filter"),
    pytest.param({"read_only": True}, False, True, id="read_only"),
    pytest.param({"profile": "readonly"}, False, True, id="readonly"),
    pytest.param(
        {"profile": "wiki_editor"}, False, True, id="wiki_editor"
    ),
    pytest.param(
        {"profile": "ticket_manager"}, True, False, id="ticket_manager"
    ),
    pytest.param(
        {"profile": "full_access"}, True, True, id="full_access"
    ),
    pytest.param(
        {"disabled_tools": ["ticket_update"]},
        False,
        True,
        id="disabled_ticket_update",
    ),
    pytest.param(
        {"disabled_tools": ["ticket_create"]},
        True,
        True,
        id="disabled_other",
    ),
]


@pytest.mark.parametrize(("filters", "served", "wiki"), FILTERS)
def test_the_skill_follows_ticket_update(filters, served, wiki):
    assert _registry(**filters).has_tool("ticket_update") is served

    async def body(client, skills):
        # Advertised either way; a withdrawn skill leaves an empty list.
        assert EXTENSION in client.server_capabilities.extensions
        listed = (await skills.list_skills()).skills
        assert [s.uri for s in listed] == (
            [SKILL_URI] if served else []
        )
        uris = [
            r.uri for r in (await client.list_resources()).resources
        ]
        assert sorted(uris) == sorted(
            [*(URIS if served else []), *([WIKI_INDEX] if wiki else [])]
        )
        if served:
            await skills.get_skill(SKILL_URI)
            for uri in URIS:
                await client.read_resource(uri)
        else:
            with pytest.raises(MCPError, match="Unknown skill"):
                await skills.get_skill(SKILL_URI)
            for uri in URIS:
                with pytest.raises(
                    MCPError, match="Unsupported URI scheme: skill"
                ):
                    await client.read_resource(uri)
        if wiki:
            result = await client.read_resource(WIKI_INDEX)
            assert result.contents[0].text.startswith("# Wiki Pages")
        else:
            with pytest.raises(
                MCPError, match="Unknown resource type: wiki"
            ):
                await client.read_resource(WIKI_INDEX)

    with _http(MODERN, **filters) as url:
        _with_client(url, MODERN, body)
