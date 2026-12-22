"""``trac-mcp wiki-push --base-version`` (Trac /trac_mcp_server #292).

What the CLI puts in the ``wiki_file_push`` call (a faked ``call_tool``),
and how it reports a server that predates the argument, in the style of
``test_cli_client_force``.
"""

from types import SimpleNamespace

import pytest

from trac_mcp_server.cli import client as cli


@pytest.fixture
def reply():
    return {}


@pytest.fixture
def sent(monkeypatch, reply):
    calls: list[tuple[str, dict]] = []

    async def _call(url, token, name, arguments):
        calls.append((name, dict(arguments)))
        if "result" in reply:
            return reply["result"]
        return SimpleNamespace(
            is_error=False,
            content=[SimpleNamespace(text="Updated wiki page 'P'")],
            structured_content={"version": 4},
        )

    monkeypatch.setattr(cli, "call_tool", _call)
    return calls


def _error(text):
    return SimpleNamespace(
        is_error=True,
        content=[SimpleNamespace(text=text)],
        structured_content=None,
    )


def _push(tmp_path, *flags):
    src = tmp_path / "p.wiki"
    src.write_text("= P =\n\nBody.\n", encoding="utf-8")
    return cli.main(
        ["--url", "http://x/mcp", "wiki-push", "P", str(src), *flags],
        cwd=tmp_path,
        environ={"TRAC_MCP_AUTH_TOKEN": "t"},
    )


def test_base_version_is_sent_as_an_integer(
    isolated_config, sent, tmp_path
):
    assert _push(tmp_path, "--base-version", "5") == cli.EXIT_OK
    assert sent[0][0] == "wiki_file_push"
    assert sent[0][1]["base_version"] == 5
    assert isinstance(sent[0][1]["base_version"], int)


def test_without_the_flag_no_base_version_key_is_sent(
    isolated_config, sent, tmp_path
):
    assert _push(tmp_path) == cli.EXIT_OK
    assert "base_version" not in sent[0][1]


def test_a_non_integer_base_version_is_a_usage_error(
    isolated_config, sent, tmp_path
):
    with pytest.raises(SystemExit) as exc:
        _push(tmp_path, "--base-version", "five")
    assert exc.value.code == 2
    assert sent == []


@pytest.mark.parametrize("value", ["0", "-1"])
def test_a_base_version_below_one_is_a_usage_error(
    isolated_config, sent, tmp_path, capsys, value
):
    rc = _push(tmp_path, "--base-version", value)
    assert rc == cli.EXIT_USAGE_ERROR
    assert sent == []
    assert "--base-version" in capsys.readouterr().err


def test_the_help_text_names_what_the_number_is(capsys):
    with pytest.raises(SystemExit):
        cli.main(["wiki-push", "--help"], cwd=None, environ={})
    out = " ".join(capsys.readouterr().out.split())
    assert "--base-version" in out
    assert (
        "the page version this file was pulled at (wiki-pull reports "
        "it); the push is refused if the page has changed since"
    ) in out


def test_an_old_daemon_refusing_base_version_is_named(
    isolated_config, sent, reply, tmp_path, capsys
):
    reply["result"] = _error(
        "Input validation error: Additional properties are not allowed "
        "('base_version' was unexpected)"
    )
    rc = _push(tmp_path, "--base-version", "5")
    assert rc == cli.EXIT_TOOL_ERROR
    err = capsys.readouterr().err
    assert "the server does not know --base-version" in err
    assert "predates" in err
    assert "#292" in err
    assert "nothing was written" in err
    assert "push without --base-version" in err


def test_a_version_conflict_is_reported_like_any_tool_error(
    isolated_config, sent, reply, tmp_path, capsys
):
    reply["result"] = _error(
        "Error (version_conflict): Page 'P' is at version 6, this push "
        "was based on version 5. Trac stored nothing."
    )
    rc = _push(tmp_path, "--base-version", "5")
    assert rc == cli.EXIT_TOOL_ERROR
    err = capsys.readouterr().err
    assert "predates" not in err
    assert "version_conflict" in err


def test_a_base_version_error_without_the_flag_is_plain(
    isolated_config, sent, reply, tmp_path, capsys
):
    reply["result"] = _error(
        "Input validation error: Additional properties are not allowed "
        "('base_version' was unexpected)"
    )
    assert _push(tmp_path) == cli.EXIT_TOOL_ERROR
    assert "predates" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "Additional properties are not allowed "
            "('base_version' was unexpected)",
            True,
        ),
        ("'base_version' is an unexpected key", True),
        ("base_version was unexpected", False),
        (
            "Additional properties are not allowed ('x' was unexpected)",
            False,
        ),
        ("'base_version' must be an integer", False),
    ],
)
def test_refuses_base_version(text, expected):
    assert cli._refuses_base_version(text) is expected
