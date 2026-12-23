"""``trac-mcp ... --dry-run`` (Trac /trac_mcp_server #256).

``--dry-run`` sends ``dry_run: true`` so the server runs its link gate
and stops before writing. What the CLI owes on top of that:

* no read-back after the write -- there is no write to read back, and a
  read-back that "could not find the comment" would read as a failure;
* exit codes: 0 passed, 1 refused, 6 unchecked (the gate was off, could
  not run, or the server predates ``dry_run``), 3 for a transport
  failure -- never 5, because a dry-run request cannot store anything;
* the reads BEFORE the write (the ``_ts`` lock token) still happen.
"""

import contextlib
from types import SimpleNamespace

import httpx2
import pytest

from trac_mcp_server.cli import client as cli

SERVER_ARGUMENT_ERROR = (
    "Input validation error: Additional properties are not allowed "
    "('dry_run' was unexpected)"
)


def _result(text, *, error=False, structured=None):
    return SimpleNamespace(
        is_error=error,
        content=[SimpleNamespace(text=text)],
        structured_content=structured,
    )


PASSED = _result(
    "dry run: link check passed; nothing written",
    structured={
        "dry_run": True,
        "written": False,
        "link_check": "passed",
    },
)
UNCHECKED = _result(
    "dry run: link check did NOT run (unchecked, not verified clean); "
    "nothing written\nNOTE: the write gate is OFF on this daemon",
    structured={
        "dry_run": True,
        "written": False,
        "link_check": "unchecked",
    },
)
REFUSED = _result(
    "Error [link_check_failed]: 1 blocking finding",
    error=True,
)
UNSUPPORTED = _result(SERVER_ARGUMENT_ERROR, error=True)


@pytest.fixture
def reply():
    return {"dry_run_result": PASSED}


@pytest.fixture
def sent(monkeypatch, reply):
    """Faked ``call_tool``; the write tool answers ``reply["dry_run_result"]``,
    reads answer plausibly."""
    calls: list[tuple[str, dict]] = []

    async def _call(url, token, name, arguments):
        calls.append((name, dict(arguments)))
        if name == "ticket_get":
            return _result("ticket", structured={"_ts": "100"})
        if name in ("ticket_changelog", "ticket_comment_history"):
            return _result("changelog", structured={"changelog": []})
        return reply["dry_run_result"]

    monkeypatch.setattr(cli, "call_tool", _call)
    return calls


COMMANDS = {
    "ticket-comment": (
        ["ticket-comment", "1", "BODY"],
        "ticket_update",
    ),
    "ticket-describe": (
        ["ticket-describe", "1", "BODY"],
        "ticket_update",
    ),
    "ticket-comment-edit": (
        ["ticket-comment-edit", "1", "2", "BODY"],
        "ticket_comment_edit",
    ),
    "ticket-create": (
        [
            "ticket-create",
            "--summary",
            "s",
            "--description-file",
            "BODY",
        ],
        "ticket_create",
    ),
    "wiki-push": (["wiki-push", "P", "BODY"], "wiki_file_push"),
}


def _main(tmp_path, argv, *flags):
    body = tmp_path / "body.txt"
    body.write_text("text\n", encoding="utf-8")
    argv = [a.replace("BODY", str(body)) for a in argv]
    return cli.main(
        ["--url", "http://x/mcp", *argv, *flags],
        cwd=tmp_path,
        environ={"TRAC_MCP_AUTH_TOKEN": "t"},
    )


def test_the_constant_is_6():
    assert cli.EXIT_UNCHECKED == 6


@pytest.mark.parametrize("name", COMMANDS)
def test_dry_run_sends_dry_run_true(
    isolated_config, sent, tmp_path, name
):
    argv, tool = COMMANDS[name]
    assert _main(tmp_path, argv, "--dry-run") == cli.EXIT_OK
    writes = [a for n, a in sent if n == tool]
    assert len(writes) == 1
    assert writes[0]["dry_run"] is True


@pytest.mark.parametrize("name", COMMANDS)
def test_without_the_flag_no_dry_run_key_is_sent(
    isolated_config, sent, tmp_path, name
):
    argv, tool = COMMANDS[name]
    _main(tmp_path, argv)
    writes = [a for n, a in sent if n == tool]
    assert "dry_run" not in writes[0]


@pytest.mark.parametrize("name", COMMANDS)
def test_passed_prints_the_text_to_stdout_and_exits_0(
    isolated_config, sent, tmp_path, capsys, name
):
    argv, _ = COMMANDS[name]
    assert _main(tmp_path, argv, "--dry-run") == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "dry run: link check passed; nothing written" in out


@pytest.mark.parametrize("name", COMMANDS)
def test_refused_exits_1_and_prints_as_a_refusal_does(
    isolated_config, sent, reply, tmp_path, capsys, name
):
    reply["dry_run_result"] = REFUSED
    argv, _ = COMMANDS[name]
    assert _main(tmp_path, argv, "--dry-run") == cli.EXIT_TOOL_ERROR
    captured = capsys.readouterr()
    assert (
        captured.err.strip()
        == "Error [link_check_failed]: 1 blocking finding"
    )
    assert captured.out == ""


@pytest.mark.parametrize("name", COMMANDS)
def test_unchecked_exits_6_and_shows_the_note(
    isolated_config, sent, reply, tmp_path, capsys, name
):
    reply["dry_run_result"] = UNCHECKED
    argv, _ = COMMANDS[name]
    assert _main(tmp_path, argv, "--dry-run") == cli.EXIT_UNCHECKED
    assert "write gate is OFF" in capsys.readouterr().out


@pytest.mark.parametrize("name", COMMANDS)
def test_a_server_without_dry_run_is_6_with_its_message(
    isolated_config, sent, reply, tmp_path, capsys, name
):
    reply["dry_run_result"] = UNSUPPORTED
    argv, _ = COMMANDS[name]
    assert _main(tmp_path, argv, "--dry-run") == cli.EXIT_UNCHECKED
    err = capsys.readouterr().err
    assert "server does not support --dry-run" in err
    assert SERVER_ARGUMENT_ERROR in err


# What a pre-#256 daemon actually answered for ticket_update (mcp_lan,
# 2026-12-11): that schema has patternProperties for action_*, so
# jsonschema reports an extra key as matching none of the patterns, not
# as an additional property.
SERVER_PATTERN_ERROR = (
    "Input validation error: 'dry_run' does not match any of the "
    "regexes: '^action_[A-Za-z0-9_]+$'"
)


@pytest.mark.parametrize("name", ["ticket-comment", "ticket-describe"])
def test_a_pattern_schema_refusing_dry_run_is_also_6(
    isolated_config, sent, reply, tmp_path, capsys, name
):
    reply["dry_run_result"] = _result(SERVER_PATTERN_ERROR, error=True)
    argv, _ = COMMANDS[name]
    assert _main(tmp_path, argv, "--dry-run") == cli.EXIT_UNCHECKED
    err = capsys.readouterr().err
    assert "server does not support --dry-run" in err
    assert SERVER_PATTERN_ERROR in err


def test_an_unrelated_validation_error_is_a_plain_refusal(
    isolated_config, sent, reply, tmp_path, capsys
):
    """Only the dry_run argument being unexpected means 'unsupported'."""
    reply["dry_run_result"] = _result(
        "Input validation error: 'ticket_id' is a required property",
        error=True,
    )
    argv, _ = COMMANDS["ticket-comment"]
    assert _main(tmp_path, argv, "--dry-run") == cli.EXIT_TOOL_ERROR
    assert "does not support" not in capsys.readouterr().err


def test_a_pass_without_the_structured_field_is_not_a_pass(
    isolated_config, sent, reply, tmp_path
):
    """Unchecked must never read as passed: anything but an explicit
    link_check of "passed" is 6."""
    reply["dry_run_result"] = _result("ok", structured={})
    argv, _ = COMMANDS["ticket-comment"]
    assert _main(tmp_path, argv, "--dry-run") == cli.EXIT_UNCHECKED


def test_the_lock_token_read_before_the_write_stays(
    isolated_config, sent, tmp_path
):
    argv, _ = COMMANDS["ticket-comment"]
    _main(tmp_path, argv, "--dry-run")
    names = [n for n, _ in sent]
    assert names == ["ticket_get", "ticket_update"]
    assert sent[1][1]["base_ts"] == "100"


@pytest.mark.parametrize(
    "name", ["ticket-comment", "ticket-comment-edit", "wiki-push"]
)
def test_no_read_back_after_a_dry_run(
    isolated_config, sent, tmp_path, name
):
    """ticket-comment would ask ticket_changelog for the new number (the
    reply carries no comment_number); ticket-comment-edit would re-read
    the comment to compare it. A dry run stored nothing to find."""
    argv, tool = COMMANDS[name]
    assert _main(tmp_path, argv, "--dry-run") == cli.EXIT_OK
    names = [n for n, _ in sent]
    assert "ticket_changelog" not in names
    assert "ticket_comment_history" not in names
    assert names.count(tool) == 1
    assert names[-1] == tool


def test_the_read_back_still_runs_without_the_flag(
    isolated_config, sent, tmp_path
):
    """The guard above is only meaningful if the same fake DOES reach the
    read-back on a real write."""
    argv, _ = COMMANDS["ticket-comment"]
    _main(tmp_path, argv)
    assert "ticket_changelog" in [n for n, _ in sent]


def test_comment_edit_expect_file_pre_read_stays(
    isolated_config, sent, tmp_path
):
    expect = tmp_path / "expect.txt"
    expect.write_text("old\n", encoding="utf-8")
    argv, _ = COMMANDS["ticket-comment-edit"]
    # The fake changelog is empty, so the edit is refused before the
    # write -- which is the point: that read still ran under --dry-run.
    rc = _main(
        tmp_path, argv, "--dry-run", "--expect-file", str(expect)
    )
    assert rc == cli.EXIT_TOOL_ERROR
    assert "ticket_comment_edit" not in [n for n, _ in sent]


# -- transport: a dry run cannot store anything, so a failure is 3 ------


def _session(monkeypatch, *, fail_on):
    calls: list[str] = []

    class _Session:
        async def call_tool(self, name, arguments):
            calls.append(name)
            if name == fail_on:
                raise httpx2.ReadError("connection reset")
            return _result("ok", structured={"_ts": "1"})

    @contextlib.asynccontextmanager
    async def _open(url, token):
        yield _Session()

    monkeypatch.setattr(cli, "_mcp_session", _open)
    return calls


@pytest.mark.parametrize("name", COMMANDS)
def test_a_transport_failure_during_a_dry_run_is_3_not_5(
    isolated_config, monkeypatch, tmp_path, capsys, name
):
    argv, tool = COMMANDS[name]
    calls = _session(monkeypatch, fail_on=tool)
    rc = _main(tmp_path, argv, "--dry-run")
    assert rc == cli.EXIT_CONNECT_ERROR
    assert tool in calls
    assert "may be stored" not in capsys.readouterr().err


def test_the_same_failure_without_the_flag_is_still_5(
    isolated_config, monkeypatch, tmp_path
):
    argv, tool = COMMANDS["ticket-create"]
    _session(monkeypatch, fail_on=tool)
    assert _main(tmp_path, argv) == cli.EXIT_SENT_OUTCOME_UNKNOWN


def test_help_documents_dry_run_and_exit_6(capsys):
    with pytest.raises(SystemExit):
        cli.main(["ticket-comment", "--help"])
    out = capsys.readouterr().out
    assert "--dry-run" in out
    assert "6" in out
