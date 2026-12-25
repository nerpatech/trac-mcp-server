"""Exit codes of ``trac-mcp``'s writes whose outcome is unknown (Trac
/trac_mcp_server #360)."""

from types import SimpleNamespace

import pytest

from trac_mcp_server.cli import client as cli
from trac_mcp_server.mcp.tools import build_error_response


def _answer_writes(monkeypatch, error_type):
    """Every write call is answered with ``error_type``; returns the names
    of the calls made."""
    calls = []

    async def _call(url, token, name, arguments):
        calls.append(name)
        if name == "ticket_get":
            return SimpleNamespace(
                is_error=False,
                content=[SimpleNamespace(text="t")],
                structured_content={"_ts": "1"},
            )
        return build_error_response(error_type, "the text", "Read it")

    monkeypatch.setattr(cli, "call_tool", _call)
    return calls


def _main(tmp_path, *argv):
    return cli.main(
        ["--url", "http://x/mcp", *argv],
        cwd=tmp_path,
        environ={"TRAC_MCP_AUTH_TOKEN": "t"},
    )


_COMMANDS = {
    "ticket-comment": (
        ["ticket-comment", "42", "{f}"],
        "ticket_update",
    ),
    "ticket-describe": (
        ["ticket-describe", "42", "{f}"],
        "ticket_update",
    ),
    "ticket-comment-edit": (
        ["ticket-comment-edit", "42", "3", "{f}"],
        "ticket_comment_edit",
    ),
    "ticket-create": (
        [
            "ticket-create",
            "--summary",
            "S",
            "--description-file",
            "{f}",
        ],
        "ticket_create",
    ),
    "attach-put-ticket": (
        ["attach-put", "--ticket", "1", "{f}"],
        "ticket_attachment_put",
    ),
    "attach-put-wiki": (
        ["attach-put", "--page", "P", "{f}"],
        "wiki_attachment_put",
    ),
}


def _run(monkeypatch, tmp_path, command, error_type):
    calls = _answer_writes(monkeypatch, error_type)
    body = tmp_path / "body.txt"
    body.write_text("text\n", encoding="utf-8")
    argv, tool = _COMMANDS[command]
    rc = _main(tmp_path, *[a.replace("{f}", str(body)) for a in argv])
    assert tool in calls
    return rc


@pytest.mark.parametrize("command", _COMMANDS)
def test_write_outcome_unknown_is_exit_5(
    isolated_config, monkeypatch, tmp_path, capsys, command
):
    rc = _run(monkeypatch, tmp_path, command, "write_outcome_unknown")
    assert rc == cli.EXIT_SENT_OUTCOME_UNKNOWN == 5
    assert "Error (write_outcome_unknown): the text" in (
        capsys.readouterr().err
    )


def test_timeout_not_created_is_exit_5(
    isolated_config, monkeypatch, tmp_path, capsys
):
    rc = _run(
        monkeypatch, tmp_path, "ticket-create", "timeout_not_created"
    )
    assert rc == cli.EXIT_SENT_OUTCOME_UNKNOWN
    assert "Error (timeout_not_created)" in capsys.readouterr().err


@pytest.mark.parametrize("command", _COMMANDS)
def test_server_error_stays_exit_1(
    isolated_config, monkeypatch, tmp_path, command
):
    rc = _run(monkeypatch, tmp_path, command, "server_error")
    assert rc == cli.EXIT_TOOL_ERROR == 1
