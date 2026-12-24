"""``dry_run`` on the seven single-write tools (Trac /trac_mcp_server #256).

``dry_run=true`` runs a write's preconditions and the write-time link
gate and stops before anything is stored. What these tests pin, per tool:

* a refusal is the SAME ``link_check_failed`` result the real write
  gives (compared against a real call, not a hand-written string);
* a clean pass writes nothing: the write RPC methods of the mock client
  are asserted not called, not merely "the result looks right";
* a gate that did not run (switched off, or the render failed) reads as
  ``unchecked``, never as ``passed``.

The seeded defect is the same dead wiki link ``test_write_gate`` uses.
"""

import asyncio
import xmlrpc.client
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import jsonschema
import mcp.types as types
import pytest

from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.mcp import server as server_module
from trac_mcp_server.mcp.tools import ALL_SPECS
from trac_mcp_server.mcp.tools.registry import with_strict_schema
from trac_mcp_server.mcp.tools.ticket_comment import (
    _handle_edit as _handle_comment_edit,
)
from trac_mcp_server.mcp.tools.ticket_comment import (
    _handle_reply as _handle_comment_reply,
)
from trac_mcp_server.mcp.tools.ticket_write import (
    _handle_create as _handle_ticket_create,
)
from trac_mcp_server.mcp.tools.ticket_write import (
    _handle_update as _handle_ticket_update,
)
from trac_mcp_server.mcp.tools.wiki_file import (
    _handle_push as _handle_wiki_file_push,
)
from trac_mcp_server.mcp.tools.wiki_write import (
    _handle_create as _handle_wiki_create,
)
from trac_mcp_server.mcp.tools.wiki_write import (
    _handle_update as _handle_wiki_update,
)
from trac_mcp_server.mcp.tools.write_gate import (
    DRY_RUN_SCHEMA,
    GATE_OFF_LINE,
)

BROKEN_HTML = (
    '<p>\nSee <a class="missing wiki" '
    'href="https://trac.example.org/trac_mcp_server/wiki/'
    'NoSuchPageHereAtAll" rel="nofollow">NoSuchPageHereAtAll</a> '
    "for detail.\n</p>\n"
)
BROKEN_SOURCE = "See [[NoSuchPageHereAtAll]] for detail."
CLEAN_HTML = "<p>\nNothing to see here.\n</p>\n"
CLEAN_SOURCE = "Nothing to see here."

PASSED = {"dry_run": True, "written": False, "link_check": "passed"}
UNCHECKED = {
    "dry_run": True,
    "written": False,
    "link_check": "unchecked",
}


def _client(html=CLEAN_HTML):
    client = MagicMock()
    client.config = MagicMock()
    client.config.write_gate = True
    client.config.max_batch_size = 500
    client.config.max_parallel_requests = 5
    client.wiki_to_html.return_value = html
    # The wiki_create existence check wants "no such page".
    client.get_wiki_page.side_effect = xmlrpc.client.Fault(
        404, "Page not found"
    )
    client.get_wiki_page_info.return_value = {"name": "P", "version": 1}
    client.get_ticket.return_value = [1, "c", "m", {"_ts": "100"}]
    client.get_ticket_comment_history.return_value = []
    return client


def _text(result):
    return "\n".join(
        c.text for c in result.content if hasattr(c, "text")
    )


async def _direct(fn, *args, **kwargs):
    """Stands in for ``run_sync``: runs the client method right here, so
    what the handler asked of the (mock) client is on the mock."""
    return fn(*args, **kwargs)


def _run(handler, modules, client, args):
    with ExitStack() as stack:
        for module in modules:
            stack.enter_context(
                patch(
                    f"trac_mcp_server.mcp.tools.{module}.run_sync",
                    _direct,
                )
            )
        return asyncio.run(handler(client, args))


# name -> (handler, modules whose run_sync to replace, args for a
# given text, the client methods that WRITE)
def _args_ticket_create(text):
    return {"summary": "S", "description": text}


CASES = {
    "ticket_update": (
        _handle_ticket_update,
        ["ticket_write"],
        lambda text: {"ticket_id": 1, "comment": text},
        ["update_ticket"],
    ),
    "ticket_create": (
        _handle_ticket_create,
        ["ticket_write"],
        _args_ticket_create,
        ["create_ticket"],
    ),
    "ticket_comment_edit": (
        _handle_comment_edit,
        ["ticket_comment", "preconditions"],
        lambda text: {
            "ticket_id": 1,
            "cnum": 1,
            "comment": text,
            "base_ts": "100",
        },
        ["edit_ticket_comment"],
    ),
    "ticket_comment_reply": (
        _handle_comment_reply,
        ["ticket_comment"],
        lambda text: {"ticket_id": 1, "cnum": 1, "comment": text},
        ["reply_to_ticket_comment"],
    ),
    "wiki_create": (
        _handle_wiki_create,
        ["wiki_write"],
        lambda text: {"page_name": "P", "content": text},
        ["put_wiki_page"],
    ),
    "wiki_update": (
        _handle_wiki_update,
        ["wiki_write"],
        lambda text: {"page_name": "P", "content": text, "version": 1},
        ["put_wiki_page"],
    ),
    "wiki_file_push": (
        _handle_wiki_file_push,
        ["wiki_file"],
        lambda text: {
            "page_name": "P",
            "content": text,
            "format": "tracwiki",
        },
        ["put_wiki_page"],
    ),
}

NAMES = list(CASES)


def _call(name, client, text, **extra):
    handler, modules, make_args, _ = CASES[name]
    return _run(handler, modules, client, {**make_args(text), **extra})


def _assert_nothing_written(name, client):
    for method in CASES[name][3]:
        getattr(client, method).assert_not_called()


@pytest.mark.parametrize("name", NAMES)
def test_dry_run_refusal_is_the_same_result_the_write_gives(name):
    real = _call(name, _client(BROKEN_HTML), BROKEN_SOURCE)
    dry = _call(name, _client(BROKEN_HTML), BROKEN_SOURCE, dry_run=True)
    assert real.is_error, f"{name}: the seed no longer refuses"
    assert dry.is_error
    assert "link_check_failed" in _text(dry)
    assert _text(dry) == _text(real)


@pytest.mark.parametrize("name", NAMES)
def test_dry_run_refusal_writes_nothing(name):
    client = _client(BROKEN_HTML)
    _call(name, client, BROKEN_SOURCE, dry_run=True)
    _assert_nothing_written(name, client)


@pytest.mark.parametrize("name", NAMES)
def test_dry_run_clean_writes_nothing_and_says_passed(name):
    client = _client(CLEAN_HTML)
    result = _call(name, client, CLEAN_SOURCE, dry_run=True)
    assert not result.is_error, _text(result)
    _assert_nothing_written(name, client)
    assert result.structured_content == PASSED
    assert "dry run: link check passed; nothing written" in _text(
        result
    )


@pytest.mark.parametrize("name", NAMES)
def test_dry_run_false_still_writes(name):
    """The flag's off value must not become a dry run: the write RPC is
    called, so the 'nothing written' assertions above are not vacuous."""
    client = _client(CLEAN_HTML)
    result = _call(name, client, CLEAN_SOURCE, dry_run=False)
    assert not result.is_error, _text(result)
    assert any(
        getattr(client, method).called for method in CASES[name][3]
    )
    assert "dry run" not in _text(result)


@pytest.mark.parametrize("name", NAMES)
def test_dry_run_with_the_gate_off_is_unchecked_not_passed(name):
    client = _client(BROKEN_HTML)
    client.config.write_gate = False
    result = _call(name, client, BROKEN_SOURCE, dry_run=True)
    assert not result.is_error, _text(result)
    assert result.structured_content == UNCHECKED
    assert GATE_OFF_LINE in _text(result)
    assert "link check passed" not in _text(result)
    _assert_nothing_written(name, client)


@pytest.mark.parametrize("name", NAMES)
def test_dry_run_with_a_render_failure_is_unchecked_not_passed(name):
    client = _client()
    client.wiki_to_html.side_effect = xmlrpc.client.Fault(1, "boom")
    result = _call(name, client, BROKEN_SOURCE, dry_run=True)
    assert not result.is_error, _text(result)
    assert result.structured_content == UNCHECKED
    assert "UNCHECKED" in _text(result)
    assert "link check passed" not in _text(result)
    _assert_nothing_written(name, client)


def test_dry_run_of_a_field_only_ticket_update_says_no_text():
    client = _client()
    result = _run(
        _handle_ticket_update,
        ["ticket_write"],
        client,
        {"ticket_id": 1, "priority": "major", "dry_run": True},
    )
    assert not result.is_error, _text(result)
    assert result.structured_content == PASSED
    assert "no text to check" in _text(result)
    client.update_ticket.assert_not_called()
    client.wiki_to_html.assert_not_called()


def test_dry_run_still_runs_the_base_ts_precondition():
    """Everything before the gate still runs: a stale base_ts is refused
    with version_conflict, not waved through as a dry-run pass."""
    client = _client()
    result = _run(
        _handle_comment_edit,
        ["ticket_comment", "preconditions"],
        client,
        {
            "ticket_id": 1,
            "cnum": 1,
            "comment": CLEAN_SOURCE,
            "base_ts": "99",
            "dry_run": True,
        },
    )
    assert result.is_error
    assert "version_conflict" in _text(result)


def test_dry_run_wiki_create_still_refuses_an_existing_page():
    client = _client()
    client.get_wiki_page.side_effect = None
    client.get_wiki_page.return_value = "text"
    result = _call("wiki_create", client, CLEAN_SOURCE, dry_run=True)
    assert result.is_error
    assert "already_exists" in _text(result)


def test_dry_run_advisory_lines_follow_the_headline():
    """A pass still shows the advisory findings the real write would."""
    client = _client(CLEAN_HTML)
    client.config.write_gate = False  # supplies one known extra line
    result = _call("wiki_update", client, CLEAN_SOURCE, dry_run=True)
    lines = _text(result).splitlines()
    assert lines[-1] == GATE_OFF_LINE


# ---------------------------------------------------------------------
# Refusals the write makes itself, answered by a read (review finding):
# a dry run must not say "passed" for a write that would be refused.
# ---------------------------------------------------------------------


def test_dry_run_ticket_update_refuses_a_stale_base_ts():
    client = _client()  # get_ticket answers _ts "100"
    result = _call(
        "ticket_update",
        client,
        CLEAN_SOURCE,
        dry_run=True,
        base_ts="99",
    )
    assert result.is_error
    assert "version_conflict" in _text(result)
    _assert_nothing_written("ticket_update", client)


def test_dry_run_ticket_update_passes_a_current_base_ts():
    client = _client()
    result = _call(
        "ticket_update",
        client,
        CLEAN_SOURCE,
        dry_run=True,
        base_ts="100",
    )
    assert result.structured_content == PASSED
    _assert_nothing_written("ticket_update", client)


def test_dry_run_ticket_update_refuses_an_over_cap_comment():
    client = _client()
    result = _call("ticket_update", client, "x" * 10001, dry_run=True)
    assert result.is_error
    assert "validation_error" in _text(result)
    assert "Comment exceeds maximum length of 10000" in _text(result)
    _assert_nothing_written("ticket_update", client)


def test_dry_run_ticket_update_allows_a_comment_at_the_cap():
    result = _call(
        "ticket_update", _client(), "x" * 10000, dry_run=True
    )
    assert not result.is_error, _text(result)


def _client_with_long_comment_3():
    client = _client()
    client.get_ticket_changelog.return_value = [
        (1700000000, "alice", "comment", "3", "q" * 9990, 1),
    ]
    return client


def test_dry_run_ticket_update_cap_leaves_out_the_reply_quote():
    client = _client_with_long_comment_3()
    result = _call(
        "ticket_update",
        client,
        CLEAN_SOURCE,
        dry_run=True,
        reply_to=3,
    )
    assert not result.is_error, _text(result)
    assert result.structured_content == PASSED
    _assert_nothing_written("ticket_update", client)


def test_dry_run_ticket_update_refuses_an_over_cap_reply():
    client = _client_with_long_comment_3()
    result = _call(
        "ticket_update",
        client,
        "x" * 10001,
        dry_run=True,
        reply_to=3,
    )
    assert result.is_error
    assert "validation_error" in _text(result)
    assert "Comment exceeds maximum length of 10000" in _text(result)
    _assert_nothing_written("ticket_update", client)


def test_dry_run_ticket_update_link_refusal_comes_before_the_conflict():
    """The real write gates first, then conflicts; so does the dry run."""
    client = _client(BROKEN_HTML)
    result = _call(
        "ticket_update",
        client,
        BROKEN_SOURCE,
        dry_run=True,
        base_ts="99",
    )
    assert "link_check_failed" in _text(result)


def test_dry_run_wiki_update_refuses_a_stale_version():
    client = _client()
    client.get_wiki_page_info.return_value = {"name": "P", "version": 5}
    result = _call("wiki_update", client, CLEAN_SOURCE, dry_run=True)
    assert result.is_error
    assert "version_conflict" in _text(result)
    assert (
        "Current version is 5, you tried to update version 1"
        in _text(result)
    )
    _assert_nothing_written("wiki_update", client)


def test_dry_run_wiki_update_refuses_a_missing_page():
    client = _client()
    client.get_wiki_page_info.return_value = {}
    result = _call("wiki_update", client, CLEAN_SOURCE, dry_run=True)
    assert result.is_error
    assert "does not exist" in _text(result)
    _assert_nothing_written("wiki_update", client)


def test_dry_run_wiki_update_passes_the_current_version():
    client = _client()
    result = _call("wiki_update", client, CLEAN_SOURCE, dry_run=True)
    assert result.structured_content == PASSED


@pytest.mark.parametrize(
    "name", ["wiki_create", "wiki_update", "wiki_file_push"]
)
def test_dry_run_refuses_an_invalid_page_name(name):
    handler, modules, make_args, writes = CASES[name]
    client = _client()
    args = {
        **make_args(CLEAN_SOURCE),
        "page_name": "a//b",
        "dry_run": True,
    }
    result = _run(handler, modules, client, args)
    assert result.is_error
    assert "validation_error" in _text(result)
    _assert_nothing_written(name, client)


def test_dry_run_wiki_file_push_refuses_a_stale_base_version():
    client = _client()  # the page is at version 1
    result = _call(
        "wiki_file_push",
        client,
        CLEAN_SOURCE,
        dry_run=True,
        base_version=3,
    )
    assert result.is_error
    assert "version_conflict" in _text(result)
    assert "is at version 1" in _text(result)
    _assert_nothing_written("wiki_file_push", client)


def test_dry_run_wiki_file_push_refuses_base_version_on_a_missing_page():
    client = _client()
    client.get_wiki_page_info.return_value = {}
    result = _call(
        "wiki_file_push",
        client,
        CLEAN_SOURCE,
        dry_run=True,
        base_version=1,
    )
    assert result.is_error
    assert "does not exist" in _text(result)
    _assert_nothing_written("wiki_file_push", client)


def test_dry_run_wiki_file_push_passes_the_current_base_version():
    client = _client()
    result = _call(
        "wiki_file_push",
        client,
        CLEAN_SOURCE,
        dry_run=True,
        base_version=1,
    )
    assert result.structured_content == PASSED
    _assert_nothing_written("wiki_file_push", client)


# ---------------------------------------------------------------------
# The schema: every tool declares it; an old daemon refuses it.
# ---------------------------------------------------------------------


def _served_schemas():
    return {
        spec.tool.name: spec.tool.input_schema
        for spec in with_strict_schema(list(ALL_SPECS))
    }


@pytest.mark.parametrize("name", NAMES)
def test_every_dry_run_tool_declares_the_shared_schema(name):
    schema = _served_schemas()[name]
    assert schema["properties"]["dry_run"] == DRY_RUN_SCHEMA
    assert DRY_RUN_SCHEMA["type"] == "boolean"
    assert DRY_RUN_SCHEMA["default"] is False
    jsonschema.validate({**_min_args(name), "dry_run": True}, schema)


def _min_args(name):
    schema = _served_schemas()[name]
    return {
        key: {"string": "x", "integer": 1}.get(
            schema["properties"][key].get("type"), "x"
        )
        for key in schema["required"]
    }


@pytest.mark.parametrize("name", NAMES)
def test_a_schema_without_dry_run_refuses_it_as_an_unknown_argument(
    name,
):
    """What an old daemon does with ``dry_run``: its strict schema has
    no such property, so the SDK's validation refuses the call before any
    handler runs -- the CLI maps that refusal to 'unsupported'."""
    schema = dict(_served_schemas()[name])
    schema["properties"] = {
        k: v for k, v in schema["properties"].items() if k != "dry_run"
    }
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(
            {**_min_args(name), "dry_run": True}, schema
        )


def test_an_undeclared_argument_never_reaches_a_handler(monkeypatch):
    """The old-daemon safety rests on this: an argument the schema does
    not declare is refused before any handler runs."""

    async def must_not_run(name, arguments):
        raise AssertionError("the handler ran")

    registry = server_module.build_registry(
        server_module.advertised_specs(ServerConfig(), []),
        None,
        ServerConfig(),
    )
    monkeypatch.setattr(server_module, "_registry", registry)
    monkeypatch.setattr(server_module, "handle_call_tool", must_not_run)
    entry = server_module.server.get_request_handler("tools/call")
    assert entry is not None
    result = asyncio.run(
        entry.handler(
            SimpleNamespace(request=None, lifespan_context={}),
            types.CallToolRequestParams(
                name="ticket_update",
                arguments={"ticket_id": 1, "not_declared": True},
            ),
        )
    )
    assert result.is_error
    assert result.content[0].text.startswith("Input validation error:")
    assert "not_declared" in result.content[0].text


def test_batch_tools_do_not_take_dry_run():
    schemas = _served_schemas()
    for name in ("ticket_batch_create", "ticket_batch_update"):
        assert "dry_run" not in schemas[name]["properties"]


# ---------------------------------------------------------------------
# Live: a real ticket on /trac_test, before and after a dry run.
# ---------------------------------------------------------------------


@pytest.mark.live
class TestDryRunLive:
    """The dry run watched against a REAL ticket: a refusal and a pass,
    and in both cases nothing stored -- the comment count and the
    change token are what they were."""

    @pytest.fixture
    def ticket(self):
        from tests.live_helpers import TEST_INSTANCE, trac_test_registry
        from trac_mcp_server.config_bootstrap import bootstrap_config
        from trac_mcp_server.core.client import TracClient

        config, _ = bootstrap_config()
        client = TracClient(
            trac_test_registry(config).resolve(TEST_INSTANCE)
        )
        ticket_id = client.create_ticket(
            "Ticket256DryRunLive",
            "Seeded for the ticket 256 live dry-run rows.",
        )
        client.update_ticket(ticket_id, "the only comment")
        try:
            yield client, ticket_id
        finally:
            try:
                client.delete_ticket(ticket_id)
            except Exception:
                pass

    @staticmethod
    def _state(client, ticket_id):
        comments = [
            entry
            for entry in client.get_ticket_changelog(ticket_id)
            if entry[2] == "comment" and entry[4]
        ]
        return len(comments), client.get_ticket(ticket_id)[3]["_ts"]

    def _dry_update(self, client, ticket_id, comment):
        _, ts = self._state(client, ticket_id)
        return asyncio.run(
            _handle_ticket_update(
                client,
                {
                    "ticket_id": ticket_id,
                    "comment": comment,
                    "base_ts": ts,
                    "dry_run": True,
                },
            )
        )

    def test_a_dangling_comment_ref_is_refused_and_nothing_is_stored(
        self, ticket
    ):
        client, ticket_id = ticket
        before = self._state(client, ticket_id)
        result = self._dry_update(
            client, ticket_id, "See comment:9999 for context."
        )
        assert result.is_error, _text(result)
        assert "link_check_failed" in _text(result)
        assert "dangling_comment_ref" in _text(result)
        assert self._state(client, ticket_id) == before

    def test_a_clean_comment_passes_and_nothing_is_stored(self, ticket):
        client, ticket_id = ticket
        before = self._state(client, ticket_id)
        result = self._dry_update(
            client, ticket_id, "See comment:1 for context."
        )
        assert not result.is_error, _text(result)
        assert result.structured_content == PASSED
        assert self._state(client, ticket_id) == before
