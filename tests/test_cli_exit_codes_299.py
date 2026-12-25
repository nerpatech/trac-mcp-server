"""Exit codes of ``trac-mcp``'s local file errors and ``ticket-create``,
and ``trac-convert``'s non-UTF-8 input (Trac /trac_mcp_server #299)."""

import asyncio
import base64
import io
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from trac_mcp_server.cli import client as cli
from trac_mcp_server.cli.convert import EXIT_RUNTIME_ERROR, main
from trac_mcp_server.config import Config
from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.core.client import TracClient
from trac_mcp_server.mcp.server import advertised_specs
from trac_mcp_server.mcp.tools import (
    ToolRegistry,
    build_error_response,
)


def _result(text, *, structured=None, error=False):
    return SimpleNamespace(
        is_error=error,
        content=[SimpleNamespace(text=text)],
        structured_content=structured,
    )


class _Calls(list):
    replies: dict

    def __init__(self):
        super().__init__()
        self.replies = {}


@pytest.fixture
def sent(monkeypatch):
    calls = _Calls()
    replies = calls.replies

    async def _call(url, token, name, arguments):
        calls.append((name, dict(arguments)))
        if name in replies:
            return replies[name]
        if name == "ticket_get":
            return _result("t", structured={"_ts": "1"})
        return _result("ok", structured={})

    monkeypatch.setattr(cli, "call_tool", _call)
    return calls


def _main(tmp_path, *argv):
    return cli.main(
        ["--url", "http://x/mcp", *argv],
        cwd=tmp_path,
        environ={"TRAC_MCP_AUTH_TOKEN": "t"},
    )


# ---- CG6: local file errors are exit 2 ----


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root reads a mode-000 file"
)
def test_unreadable_file_is_usage_error(
    isolated_config, sent, tmp_path, capsys
):
    f = tmp_path / "p.txt"
    f.write_text("x", encoding="utf-8")
    f.chmod(0)
    try:
        rc = _main(tmp_path, "wiki-push", "P", str(f))
    finally:
        f.chmod(0o600)
    assert rc == cli.EXIT_USAGE_ERROR
    assert "cannot read" in capsys.readouterr().err
    assert sent == []


def test_attach_get_into_a_directory_fails_before_the_call(
    isolated_config, sent, tmp_path, capsys
):
    rc = _main(
        tmp_path, "attach-get", "--ticket", "1", "a.bin", str(tmp_path)
    )
    assert rc == cli.EXIT_USAGE_ERROR
    assert "directory" in capsys.readouterr().err
    assert sent == []


def test_write_failure_after_read_is_usage_error(
    isolated_config, sent, tmp_path, monkeypatch, capsys
):
    sent.replies["ticket_attachment_get"] = _result(
        "ok",
        structured={
            "content_base64": base64.b64encode(b"data").decode()
        },
    )

    def _boom(self, data):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "write_bytes", _boom)
    rc = _main(
        tmp_path,
        "attach-get",
        "--ticket",
        "1",
        "a.bin",
        str(tmp_path / "out.bin"),
    )
    assert rc == cli.EXIT_USAGE_ERROR
    assert "cannot write" in capsys.readouterr().err


# ---- CG8: ticket-create whose number cannot be read ----


def _create(tmp_path, result, sent):
    sent.replies["ticket_create"] = result
    body = tmp_path / "d.txt"
    body.write_text("text\n", encoding="utf-8")
    return _main(
        tmp_path,
        "ticket-create",
        "--summary",
        "S",
        "--description-file",
        str(body),
    )


def test_created_number_unreadable_is_exit_4(
    isolated_config, sent, tmp_path, capsys
):
    rc = _create(tmp_path, _result("Ticket created as #42"), sent)
    assert rc == cli.EXIT_STORED_INCOMPLETE == 4
    assert "WAS created" in capsys.readouterr().err


def test_created_number_from_structured_content(
    isolated_config, sent, tmp_path
):
    rc = _create(
        tmp_path,
        _result("odd text", structured={"ticket_id": 42}),
        sent,
    )
    assert rc == cli.EXIT_OK


def test_created_number_from_text(isolated_config, sent, tmp_path):
    rc = _create(tmp_path, _result("Created ticket #42: x"), sent)
    assert rc == cli.EXIT_OK


# ---- ticket-create whose create timed out (#334) ----


def _timed_out_create(monkeypatch, found):
    """What the real ``ticket_create`` tool answers when the create times
    out and the look-up for the ticket then gives ``found``."""
    client = TracClient(
        Config(
            trac_url="http://trac.invalid/env",
            username="u",
            password="p",
            write_gate=False,
        )
    )

    def time_out(*args):
        raise requests.exceptions.Timeout("read timed out")

    monkeypatch.setattr(client, "_rpc_request", time_out)
    monkeypatch.setattr(
        client, "_find_recently_created_ticket", lambda *args: found
    )
    registry = ToolRegistry(advertised_specs(ServerConfig(), []))
    return asyncio.run(
        registry.call_tool(
            "ticket_create",
            {"summary": "S", "description": "text"},
            client,
        )
    )


def test_timed_out_create_that_landed_is_exit_4(
    isolated_config, sent, tmp_path, monkeypatch, capsys
):
    result = _timed_out_create(monkeypatch, 77)
    rc = _create(tmp_path, result, sent)
    assert rc == cli.EXIT_STORED_INCOMPLETE
    err = capsys.readouterr().err
    assert result.content[0].text in err
    assert (
        "trac-mcp: the ticket WAS created as #77, though the create "
        "timed out; do not retry (exit 4)" in err
    )


def test_timed_out_create_without_a_number_is_exit_4(
    isolated_config, sent, tmp_path, capsys
):
    result = build_error_response(
        "timeout_ticket_created", "timed out", "Do NOT retry"
    )
    rc = _create(tmp_path, result, sent)
    assert rc == cli.EXIT_STORED_INCOMPLETE
    assert (
        "trac-mcp: the ticket WAS created, though the create timed out; "
        "do not retry (exit 4)" in capsys.readouterr().err
    )


def test_timed_out_create_that_did_not_land_is_exit_5(
    isolated_config, sent, tmp_path, monkeypatch, capsys
):
    result = _timed_out_create(monkeypatch, None)
    rc = _create(tmp_path, result, sent)
    assert rc == cli.EXIT_SENT_OUTCOME_UNKNOWN
    err = capsys.readouterr().err
    assert "Error (timeout_not_created)" in err
    assert "WAS created" not in err


# ---- CG7: trac-convert on non-UTF-8 input ----


def test_convert_input_file_not_utf8(tmp_path, capsys):
    f = tmp_path / "in.md"
    f.write_bytes(b"caf\xe9\n")
    rc = main([str(f), "--to", "tracwiki"])
    err = capsys.readouterr().err
    assert rc == EXIT_RUNTIME_ERROR
    assert "not valid UTF-8" in err and "offset 3" in err
    assert "0xe9" in err and "Traceback" not in err


def test_convert_from_file_not_utf8(tmp_path, capsys):
    f = tmp_path / "in.md"
    f.write_bytes(b"caf\xe9\n")
    rc = main(["--from-file", str(f), "--to", "tracwiki"])
    err = capsys.readouterr().err
    assert rc == EXIT_RUNTIME_ERROR
    assert "not valid UTF-8" in err and "offset 3" in err


def test_convert_stdin_not_utf8(monkeypatch, capsys):
    class _Bad:
        def read(self):
            return b"caf\xe9".decode("utf-8")

    monkeypatch.setattr("sys.stdin", _Bad())
    rc = main(["--to", "tracwiki"])
    err = capsys.readouterr().err
    assert rc == EXIT_RUNTIME_ERROR
    assert "cannot read standard input" in err
    assert "not valid UTF-8" in err


def test_convert_stdin_not_utf8_real_stream_c_locale(
    monkeypatch, capsys
):
    # What the C locale gives: ascii with surrogateescape, so read()
    # succeeds and only a later encode would raise.
    monkeypatch.setattr(
        "sys.stdin",
        io.TextIOWrapper(
            io.BytesIO(b"caf\xe9\n"),
            encoding="ascii",
            errors="surrogateescape",
        ),
    )
    rc = main(["--to", "tracwiki"])
    err = capsys.readouterr().err
    assert rc == EXIT_RUNTIME_ERROR
    assert "cannot read standard input" in err
    assert "not valid UTF-8" in err and "offset 3" in err


def test_convert_stdin_not_utf8_subprocess_c_locale():
    env = {**os.environ, "LANG": "C", "LC_ALL": "C"}
    env.pop("PYTHONUTF8", None)
    env.pop("PYTHONIOENCODING", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "trac_mcp_server.cli",
            "--to",
            "tracwiki",
        ],
        input=b"caf\xe9\n",
        capture_output=True,
        env=env,
        timeout=30,
    )
    err = proc.stderr.decode("utf-8", "replace")
    assert proc.returncode == EXIT_RUNTIME_ERROR
    assert "not valid UTF-8" in err
    assert "Traceback" not in err


def test_convert_stdin_keeps_line_endings(monkeypatch, capsys):
    # POSIX text-mode stdin (newline="\n") passes CR and CRLF through, so
    # the bytes path must too: same output as a stdin with no .buffer
    # that hands over the text unchanged (review round 2, #299).
    raw = "{{{\na\r\nb\rc\n}}}\n"
    outs = []
    for stdin in (
        io.TextIOWrapper(
            io.BytesIO(raw.encode("utf-8")),
            encoding="utf-8",
            newline="\n",
        ),
        io.StringIO(raw, newline=""),
    ):
        assert hasattr(stdin, "buffer") is isinstance(
            stdin, io.TextIOWrapper
        )
        monkeypatch.setattr("sys.stdin", stdin)
        assert main(["--from", "tracwiki", "--to", "tracwiki"]) == 0
        outs.append(capsys.readouterr().out)
    assert outs[0] == outs[1]
    assert "\r" in outs[0]
