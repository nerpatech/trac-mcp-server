"""Tests for Phase 20-24 CLI Trac wiring:
- Phase 20: --trac-* flags, --check-trac diagnostic, EXIT_TRAC.
- Phase 21: --from-wiki fetch path + mutex validation.
- Phase 22: --to-wiki write path + --wiki-comment + mutex validation.
- Phase 23: refined error classification via _classify_trac_error().
- Phase 24: full integration coverage (mocked round-trip conversion +
  env-var-gated live integration test).
"""

import io
import sys
import uuid
import xmlrpc.client
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests.exceptions  # noqa: F401

from trac_mcp_server.cli.convert import (
    EXIT_OK,
    EXIT_RUNTIME_ERROR,
    EXIT_TRAC,
    EXIT_TRAC_STORED,
    EXIT_USAGE_ERROR,
    main,
)
from trac_mcp_server.config import Config
from trac_mcp_server.converters.front_matter import split_front_matter
from trac_mcp_server.core.client import TracClient

# ---------------------------------------------------------------------------
# Local helpers
# ---------------------------------------------------------------------------

_TEST_URL = "https://trac.example.com"
_TEST_USER = "testuser"
_TEST_PASS = "testpass"

# Default success return value for put_wiki_page mock
_PUT_OK = {
    "name": "MyPage",
    "version": 2,
    "author": _TEST_USER,
    "lastModified": "2026-07-26T12:00:00",
    "url": f"{_TEST_URL}/wiki/MyPage",
}


def _mock_valid_env(monkeypatch):
    """Set valid Trac env vars to safe test values."""
    monkeypatch.setenv("TRAC_URL", _TEST_URL)
    monkeypatch.setenv("TRAC_USERNAME", _TEST_USER)
    monkeypatch.setenv("TRAC_PASSWORD", _TEST_PASS)


def _mock_tracclient(
    validate_return="1.2.0",
    validate_side_effect=None,
    get_wiki_page_return=None,
    get_wiki_page_side_effect=None,
    put_wiki_page_return=None,
    put_wiki_page_side_effect=None,
    get_wiki_page_html_return=None,
    get_wiki_page_html_side_effect=None,
    wiki_to_html_return=None,
    wiki_to_html_side_effect=None,
    get_wiki_page_info_return=None,
):
    """Return a MagicMock(spec=TracClient) with configurable validate_connection.

    Args:
        validate_return: The value validate_connection() should return on success.
        validate_side_effect: If set, validate_connection() raises this instead.
        get_wiki_page_return: The value get_wiki_page() should return.
        get_wiki_page_side_effect: If set, get_wiki_page() raises this instead.
        put_wiki_page_return: The value put_wiki_page() should return on success.
        put_wiki_page_side_effect: If set, put_wiki_page() raises this instead.
        get_wiki_page_html_return / get_wiki_page_html_side_effect: what
            get_wiki_page_html() returns or raises (--from-wiki to
            Markdown reads Trac's HTML, Trac #210).
        wiki_to_html_return / wiki_to_html_side_effect: the same for
            wiki_to_html() (file, stdin and clipboard input to Markdown).
        get_wiki_page_info_return: what get_wiki_page_info() returns
            (--from-wiki to Markdown pins its reads to that version,
            Trac #210); defaults to version ``_PAGE_VERSION``.
    """
    mock_client_instance = MagicMock(spec=TracClient)
    # --to-wiki reads the config and renders the page first (#318).
    mock_client_instance.config = Config(
        trac_url=_TEST_URL, username=_TEST_USER, password=_TEST_PASS
    )
    mock_client_instance.wiki_to_html.return_value = ""
    mock_client_instance.get_wiki_page_info.return_value = (
        {"version": _PAGE_VERSION}
        if get_wiki_page_info_return is None
        else get_wiki_page_info_return
    )
    if validate_side_effect is not None:
        mock_client_instance.validate_connection.side_effect = (
            validate_side_effect
        )
    else:
        mock_client_instance.validate_connection.return_value = (
            validate_return
        )
    if get_wiki_page_side_effect is not None:
        mock_client_instance.get_wiki_page.side_effect = (
            get_wiki_page_side_effect
        )
    elif get_wiki_page_return is not None:
        mock_client_instance.get_wiki_page.return_value = (
            get_wiki_page_return
        )
    if put_wiki_page_side_effect is not None:
        mock_client_instance.put_wiki_page.side_effect = (
            put_wiki_page_side_effect
        )
    elif put_wiki_page_return is not None:
        mock_client_instance.put_wiki_page.return_value = (
            put_wiki_page_return
        )
    if get_wiki_page_html_side_effect is not None:
        mock_client_instance.get_wiki_page_html.side_effect = (
            get_wiki_page_html_side_effect
        )
    elif get_wiki_page_html_return is not None:
        mock_client_instance.get_wiki_page_html.return_value = (
            get_wiki_page_html_return
        )
    if wiki_to_html_side_effect is not None:
        mock_client_instance.wiki_to_html.side_effect = (
            wiki_to_html_side_effect
        )
    elif wiki_to_html_return is not None:
        mock_client_instance.wiki_to_html.return_value = (
            wiki_to_html_return
        )
    return mock_client_instance


# The page version a default mock's get_wiki_page_info() reports.
_PAGE_VERSION = 7

# The HTML Trac renders for "= Heading =\n\nsome tracwiki body".
_HEADING_HTML = (
    '<h1 id="Heading">Heading</h1>\n<p>\nsome tracwiki body\n</p>\n'
)


# ---------------------------------------------------------------------------
# 1. Help output & parser structure
# ---------------------------------------------------------------------------


def test_help_shows_all_five_trac_flags(capsys):
    """--help output includes all five --trac-* / --check-trac flags."""
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "--trac-url" in out
    assert "--trac-username" in out
    assert "--trac-password" in out
    assert "--trac-password-file" in out
    assert "--check-trac" in out


def test_help_shows_from_wiki_and_to_wiki(capsys):
    """REGRESSION GUARD: both --from-wiki and --to-wiki must appear in --help.

    This test protects against regression that removes either wiki flag.
    Updated in Phase 22 to assert both flags are present (previously only
    guarded --from-wiki presence and --to-wiki absence).
    """
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    assert "--from-wiki" in out
    assert "--to-wiki" in out


def test_exit_trac_constant_is_4():
    """EXIT_TRAC must equal 4."""
    assert EXIT_TRAC == 4


# ---------------------------------------------------------------------------
# 4-6. --check-trac happy path (mocked TracClient)
# ---------------------------------------------------------------------------


def test_check_trac_success_prints_url_user_sources_and_exits_ok(
    monkeypatch, capsys
):
    """Happy path: prints URL/username/sources/OK and returns EXIT_OK."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(validate_return="1.2.0")
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--check-trac"])

    assert result == EXIT_OK
    out = capsys.readouterr().out
    assert "URL:" in out
    assert _TEST_URL in out
    assert "Username:" in out
    assert _TEST_USER in out
    assert "Sources:" in out
    assert "environment variables" in out
    assert "OK (Trac API version 1.2.0)" in out


def test_check_trac_success_never_prints_password(monkeypatch, capsys):
    """CRITICAL (Pitfall 3): the password must never appear in stdout or stderr."""
    secret = "s3cret_XY!zz"
    monkeypatch.setenv("TRAC_URL", _TEST_URL)
    monkeypatch.setenv("TRAC_USERNAME", _TEST_USER)
    monkeypatch.setenv("TRAC_PASSWORD", secret)
    mock_instance = _mock_tracclient(validate_return="1.2.0")
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    main(["--check-trac"])

    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err


def test_check_trac_shows_insecure_warning_when_config_insecure(
    monkeypatch, capsys
):
    """When config.insecure is True, --check-trac prints 'verification DISABLED'."""
    _mock_valid_env(monkeypatch)
    monkeypatch.setenv("TRAC_INSECURE", "true")
    mock_instance = _mock_tracclient(validate_return="1.2.0")
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--check-trac"])

    assert result == EXIT_OK
    out = capsys.readouterr().out
    assert "verification DISABLED" in out


# ---------------------------------------------------------------------------
# 7-10. --check-trac failure paths
# ---------------------------------------------------------------------------


def test_check_trac_auth_missing_prints_friendly_error_and_exits_4(
    monkeypatch, tmp_path, capsys
):
    """No credentials: friendly two-line error to stderr, exit 4, no Traceback."""
    for var in (
        "TRAC_URL",
        "TRAC_USERNAME",
        "TRAC_PASSWORD",
        "TRAC_MCP_CONFIG",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)  # avoid picking up a real YAML

    # Suppress load_dotenv() so a real .env file in the repo root cannot
    # re-inject credentials that monkeypatch.delenv() just removed.
    monkeypatch.setattr(
        "trac_mcp_server.config_bootstrap.load_dotenv",
        lambda *_args, **_kwargs: None,
    )

    result = main(["--check-trac"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert err.startswith("trac-convert: no Trac credentials found.")
    assert "TRAC_URL" in err
    assert "TRAC_USERNAME" in err
    assert "TRAC_PASSWORD" in err
    assert ".trac_mcp/config.yaml" in err
    assert "Traceback" not in err


def test_check_trac_ping_auth_fault_classified(monkeypatch, capsys):
    """A fault with no recognised code or text is the generic 'Trac fault'.

    Here that is Fault(500, "Forbidden"). A 403 is permission denied:
    see test_check_trac_ping_403_fault_is_permission_denied.
    """
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        validate_side_effect=xmlrpc.client.Fault(500, "Forbidden")
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--check-trac"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "Trac fault" in err
    assert "Forbidden" in err


def test_check_trac_ping_403_fault_is_permission_denied(
    monkeypatch, capsys
):
    """A bare Fault(403, "Forbidden") -- TracXMLRPC's PermissionError
    code, with no permission word in its text -- is classified by its
    code as 'Trac permission denied', not the generic 'Trac fault' it
    gave before classify_fault (Trac #189)."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        validate_side_effect=xmlrpc.client.Fault(403, "Forbidden")
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--check-trac"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "Trac permission denied" in err
    assert "Forbidden" in err


def test_check_trac_ping_ssl_error_classified(monkeypatch, capsys):
    """SSL error is classified and mentions 'SSL'."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        validate_side_effect=requests.exceptions.SSLError("bad cert")
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--check-trac"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "SSL" in err


def test_check_trac_ping_connection_error_classified(
    monkeypatch, capsys
):
    """Connection error is classified and mentions 'cannot reach' and the URL."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        validate_side_effect=requests.exceptions.ConnectionError(
            "refused"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--check-trac"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "cannot reach" in err
    assert _TEST_URL in err


# ---------------------------------------------------------------------------
# 11-12. Password-file precedence
# ---------------------------------------------------------------------------


def test_password_file_precedes_password_flag(monkeypatch, tmp_path):
    """--trac-password-file takes precedence over --trac-password."""
    pw_file = tmp_path / "pw.txt"
    pw_file.write_text("filepass\n", encoding="utf-8")

    monkeypatch.setenv("TRAC_URL", _TEST_URL)
    monkeypatch.setenv("TRAC_USERNAME", _TEST_USER)
    # No TRAC_PASSWORD env - password comes from file or flag

    captured_config = []

    def mock_client_factory(cfg):
        captured_config.append(cfg)
        return _mock_tracclient(validate_return="1.2.0")

    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        mock_client_factory,
    )

    result = main(
        [
            "--check-trac",
            "--trac-password",
            "flagpass",
            "--trac-password-file",
            str(pw_file),
        ]
    )

    assert result == EXIT_OK
    assert len(captured_config) == 1
    assert captured_config[0].password == "filepass"


def test_password_file_read_failure_exits_4(monkeypatch, capsys):
    """Non-existent password file exits 4 with a diagnostic on stderr."""
    _mock_valid_env(monkeypatch)

    result = main(
        ["--check-trac", "--trac-password-file", "/nonexistent/path"]
    )

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "cannot read --trac-password-file" in err


# ---------------------------------------------------------------------------
# 13-14. Dispatch and regression guards
# ---------------------------------------------------------------------------


def test_check_trac_does_not_require_to_flag(monkeypatch):
    """--check-trac works without --to (dispatch happens before --to check)."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(validate_return="1.2.0")
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--check-trac"])  # no --to

    assert result == EXIT_OK


def test_check_trac_with_from_wiki_exits_error(capsys):
    """--check-trac + --from-wiki is rejected with EXIT_RUNTIME_ERROR."""
    result = main(["--check-trac", "--from-wiki", "WikiStart"])

    assert result == EXIT_RUNTIME_ERROR
    err = capsys.readouterr().err
    assert "--check-trac" in err
    assert "--from-wiki" in err


def test_check_trac_with_to_wiki_exits_error(capsys):
    """--check-trac + --to-wiki is rejected with EXIT_RUNTIME_ERROR."""
    result = main(["--check-trac", "--to-wiki", "WikiStart"])

    assert result == EXIT_RUNTIME_ERROR
    err = capsys.readouterr().err
    assert "--check-trac" in err
    assert "--to-wiki" in err


def test_normal_conversion_still_requires_to_flag(capsys):
    """REGRESSION GUARD: normal conversion without --to exits EXIT_USAGE_ERROR."""
    result = main(["--from", "md"])  # no --to, no --check-trac

    assert result == EXIT_USAGE_ERROR
    err = capsys.readouterr().err
    assert "--to" in err


# ---------------------------------------------------------------------------
# --- Phase 21: --from-wiki tests ---
# ---------------------------------------------------------------------------


def test_help_shows_from_wiki_page_metavar(capsys):
    """--from-wiki entry in --help shows PAGE as the metavar."""
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    assert "PAGE" in out


def test_from_wiki_mutex_with_positional_file_exits_1_runtime_error(
    capsys,
):
    """--from-wiki and FILE positional are mutually exclusive (exit 1)."""
    from trac_mcp_server.cli.convert import EXIT_RUNTIME_ERROR

    result = main(["--from-wiki", "Foo", "somefile.md", "--to", "md"])

    assert result == EXIT_RUNTIME_ERROR
    err = capsys.readouterr().err
    assert "--from-wiki and FILE are mutually exclusive" in err


def test_from_wiki_mutex_with_from_clipboard_exits_1_runtime_error(
    capsys,
):
    """--from-wiki and --from-clipboard are mutually exclusive (exit 1)."""
    from trac_mcp_server.cli.convert import EXIT_RUNTIME_ERROR

    result = main(
        ["--from-wiki", "Foo", "--from-clipboard", "--to", "md"]
    )

    assert result == EXIT_RUNTIME_ERROR
    err = capsys.readouterr().err
    assert (
        "--from-wiki and --from-clipboard are mutually exclusive" in err
    )


def test_from_wiki_happy_path_prints_converted_markdown_to_stdout(
    monkeypatch, capsys
):
    """--from-wiki fetches TracWiki, converts to Markdown, prints to stdout."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_return="= Heading =\n\nsome tracwiki body",
        get_wiki_page_html_return=_HEADING_HTML,
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "MyPage", "--to", "md"])

    assert result == EXIT_OK
    out = capsys.readouterr().out
    # Ticket #212: an exported page starts with front matter.
    assert out.startswith('---\ntitle: "Heading"\n')
    assert split_front_matter(out)[1].startswith("# Heading")
    # The page's own HTML, not a render of its source, read at the
    # version the source was read at.
    mock_instance.get_wiki_page_html.assert_called_once_with(
        "MyPage", _PAGE_VERSION
    )
    mock_instance.wiki_to_html.assert_not_called()


def test_from_wiki_to_tracwiki_is_passthrough_no_conversion(
    monkeypatch, capsys
):
    """--from-wiki + --to tracwiki is a pass-through (source == target)."""
    raw_page = "= Heading =\n\nsome tracwiki body"
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(get_wiki_page_return=raw_page)
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "MyPage", "--to", "tracwiki"])

    assert result == EXIT_OK
    out = capsys.readouterr().out
    assert out == raw_page


def test_from_wiki_silently_overrides_explicit_from_md(
    monkeypatch, capsys
):
    """--from-wiki forces source_format=tracwiki, silently ignoring --from md."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_return="= Heading =\n\nbody",
        get_wiki_page_html_return='<h1 id="Heading">Heading</h1>\n',
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    # --from md is explicitly set but should be silently overridden
    result = main(
        ["--from-wiki", "MyPage", "--from", "md", "--to", "md"]
    )

    assert result == EXIT_OK
    out = capsys.readouterr().out
    # If --from md were honoured, tracwiki "= Heading =" would be treated
    # as markdown and output "= Heading =" verbatim (passthrough or literal).
    # With override to tracwiki→md, it must become "# Heading".
    assert "# Heading" in out


def test_from_wiki_auth_missing_prints_friendly_error_and_exits_4(
    monkeypatch, tmp_path, capsys
):
    """No Trac credentials: friendly error, exit 4, no Traceback."""
    for var in (
        "TRAC_URL",
        "TRAC_USERNAME",
        "TRAC_PASSWORD",
        "TRAC_MCP_CONFIG",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "trac_mcp_server.config_bootstrap.load_dotenv",
        lambda *_args, **_kwargs: None,
    )

    result = main(["--from-wiki", "MyPage", "--to", "md"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "no Trac credentials found" in err
    assert "docs/reference/cli.md" in err
    assert "Traceback" not in err


def test_from_wiki_page_not_found_prints_friendly_error_and_exits_4(
    monkeypatch, capsys
):
    """Fault(404, 'Wiki page "<name>" does not exist') -> 'wiki page
    not found: <page name>': the real TracXMLRPC shape for a missing
    page, classified by its code."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_side_effect=xmlrpc.client.Fault(
            404, 'Wiki page "NoSuchPage" does not exist'
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "NoSuchPage", "--to", "md"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "wiki page not found: NoSuchPage" in err


def test_from_wiki_code_1_fault_naming_a_notfound_page_is_not_missing(
    monkeypatch, capsys
):
    """TracXMLRPC sends code 1 for ANY TracError, so code 1 is no
    evidence of a missing page, and a quoted page name containing
    'NotFound' is no evidence either (Trac #188, #189): the generic
    fault message, not 'wiki page not found'."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_side_effect=xmlrpc.client.Fault(
            1,
            "'Invalid Wiki page name 'NotFoundHandling'' while "
            "executing 'wiki.getPage()'",
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "NotFoundHandling", "--to", "md"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "wiki page not found" not in err
    assert "Trac fault (" in err


def test_from_wiki_code_1_fault_naming_a_permission_page_is_not_denied(
    monkeypatch, capsys
):
    """A quoted page name containing 'Permission' is no permission
    fault (Trac #188, #189)."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_side_effect=xmlrpc.client.Fault(
            1,
            "'Invalid Wiki page name 'PermissionNotes'' while "
            "executing 'wiki.getPage()'",
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "PermissionNotes", "--to", "md"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "permission denied" not in err
    assert "wiki page not found" not in err
    assert "Trac fault (" in err


def test_from_wiki_other_fault_reports_fault_string_and_exits_4(
    monkeypatch, capsys
):
    """Fault(403, 'permission denied') -> 'permission denied' message (Phase 23:
    faultString contains 'denied', so the permission-denied branch fires instead
    of the generic 'Trac fault' branch)."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_side_effect=xmlrpc.client.Fault(
            403, "permission denied"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "SomePage", "--to", "md"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "permission denied" in err
    assert "wiki page not found" not in err


def test_from_wiki_connection_error_reports_reach_and_exits_4(
    monkeypatch, capsys
):
    """ConnectionError -> 'cannot reach Trac at <url>' message."""
    import requests.exceptions

    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_side_effect=requests.exceptions.ConnectionError(
            "connection refused"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "SomePage", "--to", "md"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "cannot reach Trac at" in err
    assert _TEST_URL in err


def test_from_wiki_ssl_error_reports_ssl_and_exits_4(
    monkeypatch, capsys
):
    """SSLError -> 'SSL error' message."""
    import requests.exceptions

    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_side_effect=requests.exceptions.SSLError(
            "bad cert"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "SomePage", "--to", "md"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "SSL error" in err


def test_from_wiki_password_never_printed(monkeypatch, capsys):
    """CRITICAL: password must never appear in stdout or stderr."""
    secret = "s3cret_XY!zz"
    monkeypatch.setenv("TRAC_URL", _TEST_URL)
    monkeypatch.setenv("TRAC_USERNAME", _TEST_USER)
    monkeypatch.setenv("TRAC_PASSWORD", secret)
    mock_instance = _mock_tracclient(
        get_wiki_page_return="= Heading =\n\nbody",
        get_wiki_page_html_return='<h1 id="Heading">Heading</h1>\n',
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    assert main(["--from-wiki", "MyPage", "--to", "md"]) == EXIT_OK

    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err


def test_from_wiki_output_to_clipboard_writes_converted_text(
    monkeypatch,
):
    """--from-wiki + --to-clipboard writes converted markdown to clipboard."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_return="= Heading =\n\nbody",
        get_wiki_page_html_return='<h1 id="Heading">Heading</h1>\n',
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    clipboard_calls = []
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.write_clipboard",
        lambda text: clipboard_calls.append(text),
    )

    result = main(
        ["--from-wiki", "MyPage", "--to", "md", "--to-clipboard"]
    )

    assert result == EXIT_OK
    assert len(clipboard_calls) == 1
    assert clipboard_calls[0].startswith('---\ntitle: "Heading"\n')
    assert split_front_matter(clipboard_calls[0])[1].startswith(
        "# Heading"
    )


# ---------------------------------------------------------------------------
# --- Phase 22: --to-wiki tests ---
# ---------------------------------------------------------------------------


def test_help_shows_to_wiki_page_metavar(capsys):
    """--to-wiki entry in --help shows PAGE as the metavar."""
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    assert "--to-wiki PAGE" in out


def test_help_shows_wiki_comment_flag_with_default(capsys):
    """--wiki-comment appears in --help with default value described."""
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    assert "--wiki-comment" in out
    assert "Updated via trac-convert" in out


def test_to_wiki_mutex_with_output_file_exits_1_runtime_error(capsys):
    """--to-wiki and -o/--output are mutually exclusive (exit 1)."""
    result = main(["--to-wiki", "P", "-o", "/tmp/x.md"])

    assert result == EXIT_RUNTIME_ERROR
    err = capsys.readouterr().err
    assert "--to-wiki and --output are mutually exclusive" in err


def test_to_wiki_mutex_with_to_clipboard_exits_1_runtime_error(capsys):
    """--to-wiki and --to-clipboard are mutually exclusive (exit 1)."""
    result = main(["--to-wiki", "P", "--to-clipboard"])

    assert result == EXIT_RUNTIME_ERROR
    err = capsys.readouterr().err
    assert "--to-wiki and --to-clipboard are mutually exclusive" in err


def test_to_wiki_alone_does_not_require_to_flag(monkeypatch):
    """--to-wiki without --to does not fail with '--to is required'."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(put_wiki_page_return=_PUT_OK)
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "MyPage", "--from", "tracwiki"])

    assert result == EXIT_OK
    assert mock_instance.put_wiki_page.called is True


def test_to_wiki_happy_path_writes_converted_tracwiki_via_put_wiki_page(
    monkeypatch, capsys
):
    """--to-wiki converts md input to TracWiki and writes via put_wiki_page."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(put_wiki_page_return=_PUT_OK)
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("# Heading\n\nBody"))

    result = main(["--to-wiki", "MyPage", "--from", "md"])

    assert result == EXIT_OK
    call_args = mock_instance.put_wiki_page.call_args
    assert call_args.args[0] == "MyPage"
    assert call_args.args[1].startswith("= Heading =")
    assert call_args.args[2] == "Updated via trac-convert"
    assert capsys.readouterr().out == ""


def test_to_wiki_legacy_export_fence_is_refused_and_nothing_written(
    monkeypatch, capsys
):
    """--to-wiki on Markdown holding a ``tracwiki-unconverted`` fence is a
    one-line refusal (#214) and put_wiki_page is never called."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(put_wiki_page_return=_PUT_OK)
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO("# T\n\n```tracwiki-unconverted\n= x =\n```\n"),
    )

    result = main(["--to-wiki", "MyPage", "--from", "md"])

    assert result != EXIT_OK
    captured = capsys.readouterr()
    lines = captured.err.splitlines()
    assert len(lines) == 1
    assert "tracwiki-unconverted" in lines[0]
    assert "Traceback" not in captured.err
    assert mock_instance.put_wiki_page.called is False


def test_to_wiki_from_tracwiki_is_passthrough(monkeypatch):
    """--to-wiki with tracwiki input passes content verbatim (source==target)."""
    raw = "= Existing =\n\nAs-is"
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(put_wiki_page_return=_PUT_OK)
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))

    result = main(["--to-wiki", "P", "--from", "tracwiki"])

    assert result == EXIT_OK
    assert mock_instance.put_wiki_page.call_args.args[1] == raw


def test_to_wiki_silently_overrides_explicit_to_md(monkeypatch):
    """--to-wiki silently overrides --to md: content is TracWiki, not Markdown."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(put_wiki_page_return=_PUT_OK)
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("# Heading\n\nBody"))

    result = main(["--to-wiki", "P", "--from", "md", "--to", "md"])

    assert result == EXIT_OK
    # Despite --to md, content must start with TracWiki heading syntax
    content = mock_instance.put_wiki_page.call_args.args[1]
    assert content.startswith("= ")


def test_to_wiki_default_comment_is_updated_via_trac_convert(
    monkeypatch,
):
    """Default --wiki-comment is 'Updated via trac-convert'."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(put_wiki_page_return=_PUT_OK)
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "MyPage", "--from", "tracwiki"])

    assert result == EXIT_OK
    assert (
        mock_instance.put_wiki_page.call_args.args[2]
        == "Updated via trac-convert"
    )


def test_to_wiki_wiki_comment_flag_overrides_default_comment(
    monkeypatch,
):
    """--wiki-comment overrides the default comment string."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(put_wiki_page_return=_PUT_OK)
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(
        [
            "--to-wiki",
            "P",
            "--wiki-comment",
            "my custom msg",
            "--from",
            "tracwiki",
        ]
    )

    assert result == EXIT_OK
    assert (
        mock_instance.put_wiki_page.call_args.args[2] == "my custom msg"
    )


def test_to_wiki_auth_missing_prints_friendly_error_and_exits_4(
    monkeypatch, tmp_path, capsys
):
    """No Trac credentials: friendly error to stderr, exit 4, no Traceback."""
    for var in (
        "TRAC_URL",
        "TRAC_USERNAME",
        "TRAC_PASSWORD",
        "TRAC_MCP_CONFIG",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "trac_mcp_server.config_bootstrap.load_dotenv",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "P", "--from", "tracwiki"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "no Trac credentials found" in err
    assert "docs/reference/cli.md" in err
    assert "Traceback" not in err


def test_to_wiki_permission_denied_fault_reports_and_exits_4(
    monkeypatch, capsys
):
    """Fault(403, 'PERMISSION_DENIED') from put_wiki_page -> 'permission denied'
    message, exit 4. (Phase 23: faultString contains 'DENIED', so permission-
    denied branch fires instead of the old generic 'Trac fault' branch.)"""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=xmlrpc.client.Fault(
            403, "PERMISSION_DENIED"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "P", "--from", "tracwiki"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "permission denied" in err
    assert "PERMISSION_DENIED" in err


def test_to_wiki_stored_but_readback_failed_exits_5_not_4(
    monkeypatch, capsys
):
    """Trac /trac_mcp_server #140: put_wiki_page stored the page and only
    its read-back failed. Exit 4 means nothing was stored, so this is 5,
    and the message says the page WAS stored."""
    from trac_mcp_server.core.client import WikiPageStoredReadbackFailed

    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=WikiPageStoredReadbackFailed(
            "Page 'P' was stored, but reading back its new version "
            "failed: Internal error",
            "P",
            f"{_TEST_URL}/wiki/P",
            xmlrpc.client.Fault(1, "Internal error"),
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "P", "--from", "tracwiki"])

    assert result == EXIT_TRAC_STORED == 5
    assert result != EXIT_TRAC
    err = capsys.readouterr().err
    assert "wiki page P WAS stored" in err
    assert "do not retry" in err
    assert "Internal error" in err
    mock_instance.put_wiki_page.assert_called_once()


def test_to_wiki_stored_but_readback_failed_still_prints_the_warnings(
    monkeypatch, capsys
):
    """Trac /trac_mcp_server #140 review: on exit 5 the page WAS stored, so
    the conversion warnings (what the converter altered) must still be
    printed, as on a clean write."""
    import types as _types

    from trac_mcp_server.core.client import WikiPageStoredReadbackFailed

    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=WikiPageStoredReadbackFailed(
            "Page 'P' was stored, but reading back its new version failed",
            "P",
            f"{_TEST_URL}/wiki/P",
            None,
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.convert_text",
        lambda *a, **k: _types.SimpleNamespace(
            text="x\n",
            warnings=["macro [[Foo]] was dropped"],
            indentation_losses=[],
            source_format="markdown",
        ),
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    assert main(["--to-wiki", "P"]) == EXIT_TRAC_STORED
    assert (
        "warning: macro [[Foo]] was dropped" in capsys.readouterr().err
    )


def test_to_wiki_outcome_unknown_exits_6_and_prints_the_warnings(
    monkeypatch, capsys
):
    """Trac /trac_mcp_server #354: the write was sent and no answer came
    back. Exit 4 means nothing was stored, so this is 6."""
    import types as _types

    from trac_mcp_server.core import client as client_module

    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=client_module.WikiPageWriteOutcomeUnknown(
            "The write of page 'P' was sent, but no answer came back: "
            "reset. The page may be stored.",
            "P",
            ConnectionError("reset"),
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.convert_text",
        lambda *a, **k: _types.SimpleNamespace(
            text="x\n",
            warnings=["macro [[Foo]] was dropped"],
            indentation_losses=[],
            source_format="markdown",
        ),
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "P"])

    err = capsys.readouterr().err
    assert result == 6, err
    assert "wiki page P may be stored" in err
    assert "check it before retrying" in err
    assert "warning: macro [[Foo]] was dropped" in err
    mock_instance.put_wiki_page.assert_called_once()


def test_to_wiki_not_modified_value_error_reports_and_exits_4(
    monkeypatch, capsys
):
    """ValueError('Page not modified') -> 'wiki write failed' with reason, exit 4.
    (Phase 23: ValueError goes through helper fallback which uses 'wiki write
    failed' prefix instead of the old 'wiki write rejected' prefix.)"""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=ValueError(
            "Page not modified (content identical)"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "P", "--from", "tracwiki"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "wiki write" in err
    assert "Page not modified" in err


def test_to_wiki_invalid_page_name_value_error_reports_and_exits_4(
    monkeypatch, capsys
):
    """ValueError('Invalid page name') -> 'wiki write failed' with reason, exit 4.
    (Phase 23: ValueError goes through helper fallback which uses 'wiki write
    failed' prefix instead of the old 'wiki write rejected' prefix.)"""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=ValueError(
            "Invalid page name: contains illegal characters"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "P", "--from", "tracwiki"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "wiki write" in err
    assert "Invalid page name" in err


def test_to_wiki_connection_error_reports_reach_and_exits_4(
    monkeypatch, capsys
):
    """ConnectionError -> 'cannot reach Trac at <url>', exit 4."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=requests.exceptions.ConnectionError(
            "refused"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "P", "--from", "tracwiki"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "cannot reach Trac at" in err
    assert _TEST_URL in err


def test_to_wiki_ssl_error_reports_ssl_and_exits_4(monkeypatch, capsys):
    """SSLError -> 'SSL error' message, exit 4."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=requests.exceptions.SSLError(
            "bad cert"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "P", "--from", "tracwiki"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "SSL error" in err


def test_to_wiki_password_never_printed(monkeypatch, capsys):
    """CRITICAL: password must never appear in stdout or stderr on --to-wiki."""
    secret = "s3cret_XY!zz"
    _mock_valid_env(monkeypatch)
    monkeypatch.setenv("TRAC_PASSWORD", secret)
    mock_instance = _mock_tracclient(put_wiki_page_return=_PUT_OK)
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "P", "--from", "tracwiki"])

    # The write ran, so its output is what is checked below.
    assert result == EXIT_OK
    mock_instance.put_wiki_page.assert_called_once()
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err


def test_to_wiki_verbose_prints_wrote_info_line_with_name_and_version(
    monkeypatch, capsys
):
    """--verbose emits 'info: wrote ... to wiki page NAME (vN)' on stderr."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(put_wiki_page_return=_PUT_OK)
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "MyPage", "-v", "--from", "tracwiki"])

    assert result == EXIT_OK
    err = capsys.readouterr().err
    assert "info: wrote" in err
    assert "MyPage" in err
    assert "v2" in err


def test_to_wiki_stdout_is_empty_on_success(monkeypatch, capsys):
    """--to-wiki success produces no stdout output (mirrors --to-clipboard)."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(put_wiki_page_return=_PUT_OK)
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "MyPage", "--from", "tracwiki"])

    assert result == EXIT_OK
    assert capsys.readouterr().out == ""


def test_from_wiki_to_to_wiki_end_to_end_copies_page_verbatim(
    monkeypatch,
):
    """Phase 21+22 round-trip: --from-wiki + --to-wiki copies page verbatim.

    source==target==tracwiki triggers the passthrough branch, so content
    is byte-for-byte identical.
    """
    source_content = "= Source =\n\nbody"
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_return=source_content,
        put_wiki_page_return=_PUT_OK,
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(
        ["--from-wiki", "SourcePage", "--to-wiki", "DestPage"]
    )

    assert result == EXIT_OK
    assert mock_instance.get_wiki_page.call_args.args[0] == "SourcePage"
    assert mock_instance.put_wiki_page.call_args.args[0] == "DestPage"
    assert (
        mock_instance.put_wiki_page.call_args.args[1] == source_content
    )


# ---------------------------------------------------------------------------
# Phase 23: refined error classification tests
# ---------------------------------------------------------------------------


def test_from_wiki_timeout_reports_timed_out_and_exits_4(
    monkeypatch, capsys
):
    """ReadTimeout from get_wiki_page -> 'timed out' message, exit 4."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_side_effect=requests.exceptions.ReadTimeout(
            "slow"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "MyPage", "--to", "md"])

    assert result == EXIT_TRAC
    captured = capsys.readouterr()
    assert "trac-convert:" in captured.err
    assert "timed out" in captured.err
    assert _TEST_URL in captured.err


def test_from_wiki_connect_timeout_classified_as_timeout(
    monkeypatch, capsys
):
    """ConnectTimeout from get_wiki_page -> 'timed out' (NOT 'cannot reach').

    Pins MRO ordering: ConnectTimeout inherits from both ConnectionError and
    Timeout; the Timeout branch in _classify_trac_error must fire first.
    """
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_side_effect=requests.exceptions.ConnectTimeout(
            "slow-connect"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "MyPage", "--to", "md"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "timed out" in err
    assert "cannot reach Trac" not in err


def test_from_wiki_permission_denied_fault_classified(
    monkeypatch, capsys
):
    """Fault(403, 'PERMISSION_DENIED: WIKI_VIEW required') -> 'permission denied'."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_side_effect=xmlrpc.client.Fault(
            403, "PERMISSION_DENIED: WIKI_VIEW required"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "MyPage", "--to", "md"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "permission denied" in err
    assert "PERMISSION_DENIED: WIKI_VIEW required" in err


def test_to_wiki_fault_not_found_reports_page_not_found(
    monkeypatch, capsys
):
    """Fault(1, 'does not exist') from put_wiki_page -> 'wiki page not found: <page>'."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=xmlrpc.client.Fault(
            1, "does not exist"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "TargetPage", "--from", "tracwiki"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "wiki page not found:" in err
    assert "TargetPage" in err


def test_to_wiki_code_1_fault_naming_a_notfound_page_is_not_missing(
    monkeypatch, capsys
):
    """The write-path counterpart: a code-1 fault whose quoted page
    name contains 'NotFound' is the generic fault message, not 'wiki
    page not found' (Trac #189)."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=xmlrpc.client.Fault(
            1,
            "'Invalid Wiki page name 'NotFoundHandling'' while "
            "executing 'wiki.putPage()'",
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(
        ["--to-wiki", "NotFoundHandling", "--from", "tracwiki"]
    )

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "wiki page not found" not in err
    assert "Trac fault (" in err


def test_to_wiki_permission_denied_fault_classified(
    monkeypatch, capsys
):
    """Fault(403, 'PERMISSION_DENIED: WIKI_MODIFY required') -> 'permission denied'."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=xmlrpc.client.Fault(
            403, "PERMISSION_DENIED: WIKI_MODIFY required"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "MyPage", "--from", "tracwiki"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "permission denied" in err
    assert "PERMISSION_DENIED: WIKI_MODIFY required" in err


def test_to_wiki_timeout_reports_timed_out_and_exits_4(
    monkeypatch, capsys
):
    """ReadTimeout from put_wiki_page -> 'timed out' and URL host, exit 4."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=requests.exceptions.ReadTimeout(
            "slow-write"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "MyPage", "--from", "tracwiki"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "timed out" in err
    assert _TEST_URL in err


def test_to_wiki_value_error_still_reports_write_rejected(
    monkeypatch, capsys
):
    """ValueError('Page not modified ...') -> fallback preserves the exception string.

    Pins Phase 22's ValueError-write-rejected path after Phase 23 refactor:
    the fallback branch of _classify_trac_error preserves the full exception
    string so users still see the actual rejection reason.
    """
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        put_wiki_page_side_effect=ValueError(
            "Page not modified (content identical)"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    result = main(["--to-wiki", "MyPage", "--from", "tracwiki"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "Page not modified" in err


def test_check_trac_permission_denied_ping_classified(
    monkeypatch, capsys
):
    """Fault(403, 'permission denied') from validate_connection -> 'permission denied'.

    Pins that _check_trac uses the same classifier as the wiki paths (not the
    old hard-coded 'authentication failed' message).
    """
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        validate_side_effect=xmlrpc.client.Fault(
            403, "permission denied"
        )
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--check-trac"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "permission denied" in err
    assert "authentication failed" not in err


def test_check_trac_timeout_ping_classified(monkeypatch, capsys):
    """Timeout from validate_connection -> 'timed out', exit 4."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        validate_side_effect=requests.exceptions.Timeout("ping timeout")
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--check-trac"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "timed out" in err


def test_check_trac_generic_fault_still_reports_fault_string(
    monkeypatch, capsys
):
    """Fault(500, 'Backend on fire') -> generic fault branch preserves faultString."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        validate_side_effect=xmlrpc.client.Fault(500, "Backend on fire")
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--check-trac"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "Backend on fire" in err


def test_classify_trac_error_timeout_precedes_connection_error():
    """Direct unit test: ConnectTimeout classified as 'timed out', not 'cannot reach'.

    ConnectTimeout inherits from both ConnectionError and Timeout. The helper
    must check Timeout first (MRO ordering constraint).
    """
    from trac_mcp_server.cli.convert import _classify_trac_error

    exc = requests.exceptions.ConnectTimeout("x")
    msg = _classify_trac_error(exc, "https://trac.example")
    assert "timed out" in msg
    assert "cannot reach" not in msg


def test_classify_trac_error_password_never_included():
    """Direct unit test: helper signature is password-free.

    The helper receives no password argument. This test verifies that the
    faultString is included (expected) but no fabricated credential leak is
    possible — the helper simply has no parameter for it.
    """
    from trac_mcp_server.cli.convert import _classify_trac_error

    exc = xmlrpc.client.Fault(0, "secret-hunter-2000 rejected")
    msg = _classify_trac_error(
        exc, "https://trac.example", page_name="SomePage"
    )
    # faultString is preserved in the returned message
    assert "secret-hunter-2000" in msg
    # No password argument exists in the helper signature — this call
    # proves the contract: password cannot come out because it never goes in.


# ---------------------------------------------------------------------------
# Phase 24: full integration test coverage
# ---------------------------------------------------------------------------


def test_from_wiki_convert_edit_to_wiki_end_to_end_exercises_conversion(
    monkeypatch, capsys
):
    """Trac→MD→edit→Trac round-trip: fetch tracwiki, convert to MD,
    edit the MD text, convert back to tracwiki, put it — with a
    mocked TracClient. Pins the goal wording of Phase 24
    ('Trac→MD→edit→Trac roundtrip') by exercising the CONVERTER
    on both legs (not just the passthrough case Phase 22 covered).

    Strategy: run two main() calls sharing the same mocked TracClient.
      1. main(["--from-wiki", "SourcePage", "--to", "md"]) →
         captured stdout is TracWiki-of-SourcePage converted to MD.
      2. Locally 'edit' by appending a marker line.
      3. main(["--to-wiki", "DestPage", "--from", "md"]) with the
         edited MD on stdin → mocked put_wiki_page receives
         TracWiki-of-edited-MD.

    Assertions verify:
    - Leg 1 exit 0, stdout starts with "# " (proves tracwiki→md ran).
    - Leg 2 exit 0.
    - put_wiki_page was called with the DEST page name.
    - The content argument to put_wiki_page:
        * starts with "= " (proves md→tracwiki ran — not the raw MD).
        * contains the marker line from the edit step (proves the
          edited text, not the original, was written).
    - The comment argument is the default "Updated via trac-convert".
    """
    source_tracwiki = "= Source Heading =\n\nOriginal body.\n"
    marker = "Edited line added by test\n"

    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_return=source_tracwiki,
        get_wiki_page_html_return=(
            '<h1 id="SourceHeading">Source Heading</h1>\n'
            "<p>\nOriginal body.\n</p>\n"
        ),
        put_wiki_page_return=_PUT_OK,
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    # Leg 1: fetch + convert tracwiki → md, capture on stdout.
    result1 = main(["--from-wiki", "SourcePage", "--to", "md"])
    assert result1 == EXIT_OK
    md_from_leg1 = capsys.readouterr().out
    # Trac's HTML <h1> comes out as "# X", after the front matter.
    assert split_front_matter(md_from_leg1)[1].startswith("# ")
    assert "Source Heading" in md_from_leg1

    # Edit: append a marker line to the MD.
    edited_md = md_from_leg1 + marker

    # Leg 2: convert md → tracwiki + put via --to-wiki, edited MD on stdin.
    monkeypatch.setattr("sys.stdin", io.StringIO(edited_md))
    # (--force: the export's front matter names SourcePage, so without
    # it this conversion is refused, Trac #212.)
    result2 = main(["--to-wiki", "DestPage", "--from", "md", "--force"])
    assert result2 == EXIT_OK

    put_args = mock_instance.put_wiki_page.call_args.args
    assert put_args[0] == "DestPage"
    # convert_with_warnings turns "# X" into "= X ="
    assert put_args[1].startswith("= ")
    assert "trac_page" not in put_args[1]
    # The edited marker survives the md → tracwiki conversion.
    assert marker.strip() in put_args[1]
    # Default comment is the Phase 22 constant.
    assert put_args[2] == "Updated via trac-convert"


# ---------------------------------------------------------------------------
# TracWiki -> Markdown translates Trac's rendered HTML (Trac #210)
# ---------------------------------------------------------------------------

_NEEDS_TRAC = (
    "trac-convert: TracWiki -> Markdown needs a Trac connection: Trac"
    " renders the text and trac-convert translates its HTML. Set"
    " TRAC_URL, TRAC_USERNAME, TRAC_PASSWORD (or"
    " .trac_mcp/config.yaml), or pass --trac-url. Markdown -> TracWiki"
    " works offline.\n"
)

# bootstrap_config's own ValueError for an unconfigured Trac, which the
# refusal now carries (a bad TRAC_URL would show its own text instead).
_NO_URL_CONFIG_ERROR = (
    "  config error: Trac URL not found. Set TRAC_URL environment"
    " variable, pass --url CLI argument, or add 'url' to config.yaml.\n"
)

# What an undecided ``--from`` adds to the refusal.
_AUTO_NOTE = (
    "  the input was auto-detected as TracWiki; if it is Markdown,"
    " pass --from md\n"
)

# stock_TracCgi: Trac's HTML and the TracWiki it was rendered from, with
# two ``{{{#!python`` blocks (#208 fixture).
_FIXTURES = Path(__file__).parent / "fixtures" / "trac_html"


def _fixture_pair(slug="stock_TracCgi"):
    return (
        (_FIXTURES / f"{slug}.html").read_text(encoding="utf-8"),
        (_FIXTURES / f"{slug}.tracwiki").read_text(encoding="utf-8"),
    )


def _no_trac_args(source, tmp_path, monkeypatch):
    """argv and stdin for a TracWiki -> Markdown run, by input route."""
    if source == "file":
        path = tmp_path / "in.wiki"
        path.write_text("= Hello =\n", encoding="utf-8")
        return ["--from", "tracwiki", "--to", "md", str(path)]
    monkeypatch.setattr("sys.stdin", io.StringIO("= Hello =\n"))
    if source == "stdin":
        return ["--from", "tracwiki", "--to", "md"]
    assert source == "auto"
    return ["--to", "md"]


@pytest.mark.parametrize("source", ["file", "stdin", "auto"])
def test_tracwiki_to_md_with_no_trac_exits_4_and_writes_nothing(
    source, no_trac_configured, tmp_path, monkeypatch, capsys
):
    """File, stdin and --from auto detection alike: exit 4 (EXIT_TRAC),
    the message that says what to set, and an empty stdout."""
    argv = _no_trac_args(source, tmp_path, monkeypatch)

    result = main(argv)

    assert result == EXIT_TRAC
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        _NEEDS_TRAC
        + _NO_URL_CONFIG_ERROR
        + (_AUTO_NOTE if source == "auto" else "")
    )


def test_tracwiki_to_md_with_no_trac_writes_no_output_file(
    no_trac_configured, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr("sys.stdin", io.StringIO("= Hello =\n"))
    out = tmp_path / "out.md"

    result = main(["--from", "tracwiki", "--to", "md", "-o", str(out)])

    assert result == EXIT_TRAC
    assert not out.exists()


@pytest.mark.parametrize("from_flag", [["--from", "md"], []])
def test_md_to_tracwiki_still_runs_with_no_trac(
    from_flag, no_trac_configured, monkeypatch, capsys
):
    """Markdown -> TracWiki never opens Trac, even with --from auto
    (which resolves first)."""
    monkeypatch.setattr("sys.stdin", io.StringIO("# Hello\n"))

    result = main([*from_flag, "--to", "tracwiki"])

    assert result == EXIT_OK
    captured = capsys.readouterr()
    assert captured.out.startswith("= Hello")
    assert captured.err == ""


def test_md_to_tracwiki_never_calls_the_renderer(
    fake_trac, monkeypatch, capsys
):
    monkeypatch.setattr("sys.stdin", io.StringIO("# Hello\n"))

    assert main(["--from", "md", "--to", "tracwiki"]) == EXIT_OK

    fake_trac.wiki_to_html.assert_not_called()
    fake_trac.get_wiki_page_html.assert_not_called()


def test_to_wiki_from_md_with_no_trac_reports_credentials_not_render(
    no_trac_configured, monkeypatch, capsys
):
    """--to-wiki needs Trac for the write; its own message, unchanged."""
    monkeypatch.setattr("sys.stdin", io.StringIO("# Hello\n"))

    result = main(["--from", "md", "--to-wiki", "MyPage"])

    assert result == EXIT_TRAC
    assert "no Trac credentials found" in capsys.readouterr().err


def test_file_input_is_rendered_by_wiki_to_html_with_the_files_text(
    fake_trac, tmp_path, capsys
):
    path = tmp_path / "in.wiki"
    text = "= Hello =\n\nsome tracwiki body\n"
    path.write_text(text, encoding="utf-8")
    fake_trac.wiki_to_html.return_value = _HEADING_HTML

    result = main([str(path), "--from", "tracwiki", "--to", "md"])

    assert result == EXIT_OK
    fake_trac.wiki_to_html.assert_called_once_with(text)
    fake_trac.get_wiki_page_html.assert_not_called()
    assert capsys.readouterr().out.startswith("# Heading")


def test_stdin_input_is_rendered_by_wiki_to_html(
    fake_trac, monkeypatch, capsys
):
    text = "= Hello =\n"
    fake_trac.wiki_to_html.return_value = _HEADING_HTML
    monkeypatch.setattr("sys.stdin", io.StringIO(text))

    assert main(["--from", "tracwiki", "--to", "md"]) == EXIT_OK

    fake_trac.wiki_to_html.assert_called_once_with(text)


def test_code_block_language_comes_from_the_source(
    fake_trac, tmp_path, capsys
):
    """The translator is given the source text, so a block Trac's HTML
    does not name comes out fenced with its language."""
    html, source = _fixture_pair()
    path = tmp_path / "in.wiki"
    path.write_text(source, encoding="utf-8")
    fake_trac.wiki_to_html.return_value = html

    assert main([str(path), "--from", "tracwiki", "--to", "md"]) == 0

    assert "```python\n" in capsys.readouterr().out


def test_from_wiki_code_block_language_comes_from_the_page_source(
    fake_trac, capsys
):
    html, source = _fixture_pair()
    fake_trac.get_wiki_page_info.return_value = {"version": 4}
    fake_trac.get_wiki_page.return_value = source
    fake_trac.get_wiki_page_html.return_value = html

    assert main(["--from-wiki", "TracCgi", "--to", "md"]) == EXIT_OK

    assert "```python\n" in capsys.readouterr().out
    fake_trac.get_wiki_page_html.assert_called_once_with("TracCgi", 4)
    fake_trac.wiki_to_html.assert_not_called()


def test_from_wiki_to_tracwiki_never_reads_the_html(fake_trac, capsys):
    fake_trac.get_wiki_page.return_value = "= Heading =\n"

    result = main(["--from-wiki", "MyPage", "--to", "tracwiki"])

    assert result == EXIT_OK
    fake_trac.get_wiki_page_html.assert_not_called()
    fake_trac.wiki_to_html.assert_not_called()


def test_from_wiki_opens_one_client(monkeypatch, capsys):
    """Fetching the source and reading the HTML share one connection."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_return="= Heading =\n",
        get_wiki_page_html_return='<h1 id="Heading">Heading</h1>\n',
    )
    made = []
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda config: made.append(config) or mock_instance,
    )

    assert main(["--from-wiki", "MyPage", "--to", "md"]) == EXIT_OK

    assert len(made) == 1


@pytest.mark.parametrize(
    "side_effect, expected",
    [
        (
            xmlrpc.client.Fault(403, "permission denied"),
            "trac-convert: Trac permission denied (wiki render):"
            " permission denied\n",
        ),
        (
            xmlrpc.client.Fault(1, "render exploded"),
            "trac-convert: Trac fault (wiki render): render exploded\n",
        ),
        (
            requests.exceptions.ConnectionError("connection refused"),
            f"trac-convert: cannot reach Trac at {_TEST_URL}:"
            " connection refused\n",
        ),
    ],
)
def test_a_render_failure_exits_4_with_the_classified_message(
    side_effect, expected, monkeypatch, capsys
):
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        wiki_to_html_side_effect=side_effect
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("= Hello =\n"))

    result = main(["--from", "tracwiki", "--to", "md"])

    assert result == EXIT_TRAC
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == expected


def test_from_wiki_html_read_failure_exits_4(monkeypatch, capsys):
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_return="= Heading =\n",
        get_wiki_page_html_side_effect=xmlrpc.client.Fault(
            1, "render exploded"
        ),
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "MyPage", "--to", "md"])

    assert result == EXIT_TRAC
    captured = capsys.readouterr()
    assert captured.out == ""
    assert (
        "trac-convert: Trac fault (wiki render): render exploded"
        in captured.err
    )


def test_unreadable_password_file_is_reported_once_and_exits_4(
    no_trac_configured, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr("sys.stdin", io.StringIO("= Hello =\n"))
    missing = tmp_path / "no_such_password"

    result = main(
        [
            "--from",
            "tracwiki",
            "--to",
            "md",
            "--trac-password-file",
            str(missing),
        ]
    )

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert err.count("cannot read --trac-password-file") == 1
    assert "needs a Trac connection" not in err


def test_convert_text_without_a_renderer_raises_for_tracwiki_to_md():
    from trac_mcp_server.cli.convert import (
        TracConnectionRequired,
        convert_text,
    )

    with pytest.raises(TracConnectionRequired):
        convert_text("= Hello =", "tracwiki", "md")


def test_convert_text_never_calls_the_renderer_for_md_or_passthrough():
    from trac_mcp_server.cli.convert import convert_text

    def boom(_text):
        raise AssertionError("renderer must not be called")

    convert_text("# Hello", "md", "tracwiki", render_html=boom)
    convert_text("= Hello =", "tracwiki", "tracwiki", render_html=boom)
    convert_text("# Hello", "md", "md", render_html=boom)


# ---------------------------------------------------------------------------
# Phase 24: live integration test (gated by --run-live)
#
# Requires:
#   - `pytest --run-live` on the command line
#   - TRAC_URL, TRAC_USERNAME, TRAC_PASSWORD env vars pointing at a
#     real Trac host. Every CLI call in the test passes --trac-url
#     for that host's /trac_test instance, so it never writes to the
#     project TRAC_URL itself names (Trac #173).
#   - The scratch page is per-run (Scratch/TracConvertLive<hex8>),
#     created by the test and deleted when it ends; there is no page
#     to configure.
#   - Optional: TRAC_INSECURE=1 to disable SSL verification for
#     self-signed test servers
#
# Mirrors the convention used by
# tests/test_mcp/tools/test_wiki_attachment.py:578-644.
# ---------------------------------------------------------------------------


# Body the scratch page is reset to at the start of every live run,
# followed by a per-run nonce line (_run_nonce_line()).
# Authored as Markdown because it is written through --from md.
_LIVE_SEED_BODY = (
    "Scratch page for `trac-convert`'s live round-trip test in\n"
    "`tests/test_cli_convert_trac.py`.\n"
    "\n"
    "Everything below this line is machine-appended by that test\n"
    "and carries no meaning. The page is reset to this header at\n"
    "the start of every run.\n"
    "\n"
    "Created for auto_pm:#93.\n"
)


def _run_nonce_line():
    """A line unique to this run, appended to the live seed (Trac #159).

    Trac refuses a save that changes nothing, so a seed identical to
    the page's last write (another run's seed) fails with "Page not
    modified". Colon-free like `make_nonce()` in
    scripts/daemon_smoke.py (uuid hex plus a compact UTC stamp), and
    clean for conversion: no link, no CamelCase word, no ``#N``.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"Run nonce {uuid.uuid4().hex} {stamp}\n"


def _main_with_stdin(argv, text):
    """Run main(argv) with `text` on stdin, restoring stdin after."""
    original_stdin = sys.stdin
    sys.stdin = io.StringIO(text)
    try:
        return main(argv)
    finally:
        sys.stdin = original_stdin


@pytest.mark.live
def test_live_round_trip_check_from_edit_to(capsys, monkeypatch):
    """Live round-trip: --check-trac → --from-wiki → edit → --to-wiki.

    Requires --run-live and TRAC_URL/USERNAME/PASSWORD env vars
    pointing at a real Trac host. Runs on /trac_test ONLY:
    `trac-convert` has no --instance, but it has --trac-url, the
    highest-precedence override of the Trac URL, and every CLI call
    in this row passes it the /trac_test URL of that host (TRAC_URL
    is also re-pointed, as a second layer). The scratch target is a
    per-run page,
    Scratch/TracConvertLive<hex8>, deleted at the end, so no existing
    page, WikiStart included, and no other instance is written.

    Sequence:
      1. --check-trac → exit 0, stdout mentions "OK (Trac API version".
      2. --to-wiki <page> with the seed body plus a per-run nonce
         line → exit 0. Creates the page when absent and resets it
         when present, so the test is self-contained and the page
         cannot grow run over run. The nonce keeps the seed from
         being identical to another run's last write (#159).
      3. --from-wiki <page> --to md → exit 0, MD content captured.
      4. Append a timestamped marker to the MD (proves edit fidelity).
      5. --to-wiki <page> --from md with edited MD on stdin →
         exit 0, verbose stderr line mentions the page name.
      6. --from-wiki <page> --to md (re-read) → exit 0, MD contains
         the marker written in step 5 (proves the round-trip actually
         persisted).

    The page is created by step 2 and deleted in a finally, so the
    instance is left as found (Trac #173; before it, one fixed page
    was reseeded run after run and shared by overlapping runs).

    IMPORTANT: The test does NOT unset the real env vars. It reads
    them via os.environ.get, passes --trac-url on each CLI call, and
    also overrides TRAC_URL (restored by monkeypatch).
    """
    import os

    from tests.live_helpers import trac_test_client, trac_test_url

    if not (
        os.environ.get("TRAC_URL")
        and os.environ.get("TRAC_USERNAME")
        and os.environ.get("TRAC_PASSWORD")
    ):
        pytest.skip(
            "TRAC_URL / TRAC_USERNAME / TRAC_PASSWORD must be set"
            " for --run-live tests"
        )

    page_name = f"Scratch/TracConvertLive{uuid.uuid4().hex[:8]}"

    # The destructive-test instance on the same host, whatever project
    # or sub-path TRAC_URL itself names. --trac-url on every CLI call
    # is the lever (it beats the env var, .env and the YAML); the
    # setenv is a second layer.
    test_url = trac_test_url()
    monkeypatch.setenv("TRAC_URL", test_url)
    cleaner = trac_test_client()
    cleanup_error = None
    try:
        _live_round_trip_steps(capsys, page_name, test_url)
    finally:
        try:
            cleaner.delete_wiki_page(page_name)
        except Exception as exc:
            cleanup_error = exc
    # Reached only when the body passed: a body failure propagates
    # unchanged out of the finally above.
    if cleanup_error is not None:
        pytest.fail(
            f"page {page_name} left behind on /trac_test: "
            f"{cleanup_error!r}"
        )


def _live_round_trip_steps(capsys, page_name, test_url):
    """Steps 1-6 of the live round-trip, against `page_name`, every
    CLI call carrying `--trac-url <test_url>`."""
    import time

    # Step 1: --check-trac
    rc = main(["--check-trac", "--trac-url", test_url])
    assert rc == EXIT_OK, "live --check-trac should succeed"
    captured = capsys.readouterr()
    assert "OK (Trac API version" in captured.out

    # Step 2: seed the scratch page to a known body. Creates it if
    #   it does not exist, so the test needs no manual fixture, and
    #   resets it if it does, so markers cannot accumulate.
    #   Trac #159: Trac refuses a save that changes nothing, so the
    #   fixed seed fails when a parallel run's seed was the last
    #   write. A per-run nonce line makes each seed distinct; later
    #   steps re-read the page and never compare it to the constant.
    rc = _main_with_stdin(
        [
            "--to-wiki",
            page_name,
            "--from",
            "md",
            "--trac-url",
            test_url,
        ],
        _LIVE_SEED_BODY + "\n" + _run_nonce_line(),
    )
    assert rc == EXIT_OK, (
        f"live seed of {page_name} should succeed"
        f" (does the test user have WIKI_MODIFY?)"
    )
    capsys.readouterr()

    # Step 3: --from-wiki → md on stdout
    rc = main(
        ["--from-wiki", page_name, "--to", "md", "--trac-url", test_url]
    )
    assert rc == EXIT_OK, f"live --from-wiki {page_name} should succeed"
    md_original = capsys.readouterr().out
    assert md_original, (
        "live --from-wiki should return non-empty content"
    )

    # Step 4: local edit — append a timestamped marker.
    marker = f"\n\nLive round-trip marker {time.time():.6f}\n"
    md_edited = md_original + marker

    # Step 5a: Trac /trac_mcp_server #212 -- the export's front matter
    #   names the page, so pushing it back is refused, with nothing
    #   written, unless forced.
    rc = _main_with_stdin(
        [
            "--to-wiki",
            page_name,
            "--from",
            "md",
            "--trac-url",
            test_url,
        ],
        md_edited,
    )
    assert rc == 1, "the exported Markdown should be refused unforced"
    assert "refusing to convert" in capsys.readouterr().err

    # Step 5b: --to-wiki --force with edited MD on stdin, verbose to
    #   check "info: wrote" line surfaces on stderr.
    rc = _main_with_stdin(
        [
            "--to-wiki",
            page_name,
            "--from",
            "md",
            "--force",
            "-v",
            "--trac-url",
            test_url,
        ],
        md_edited,
    )
    assert rc == EXIT_OK, (
        f"live --to-wiki {page_name} should succeed"
        f" (does the test user have WIKI_MODIFY?)"
    )
    captured = capsys.readouterr()
    assert "info: wrote" in captured.err
    assert page_name in captured.err

    # Step 6: re-fetch and verify the marker landed.
    rc = main(
        ["--from-wiki", page_name, "--to", "md", "--trac-url", test_url]
    )
    assert rc == EXIT_OK
    md_reread = capsys.readouterr().out
    assert marker.strip() in md_reread, (
        "marker written in step 5 must appear in the re-read page"
    )


@pytest.mark.live
def test_live_stdin_tracwiki_to_md_renders_through_trac_test(
    capsys, monkeypatch
):
    """Live: trac-convert --from tracwiki --to md on stdin is rendered
    by wikiToHtml on /trac_test (Trac #210).

    Reads only: wikiToHtml renders text in isolation and stores nothing,
    so there is no scratch page. Runs on /trac_test ONLY, through
    --trac-url (TRAC_URL is re-pointed as a second layer), like the
    round-trip row above.
    """
    import os
    import re

    from tests.live_helpers import trac_test_url

    if not (
        os.environ.get("TRAC_URL")
        and os.environ.get("TRAC_USERNAME")
        and os.environ.get("TRAC_PASSWORD")
    ):
        pytest.skip(
            "TRAC_URL / TRAC_USERNAME / TRAC_PASSWORD must be set"
            " for --run-live tests"
        )
    test_url = trac_test_url()
    monkeypatch.setenv("TRAC_URL", test_url)

    # --link-map maps the whole instance URL, so an in-page anchor
    # (Trac renders [#Linkrow x] as "<trac_url>#Linkrow" here, #213)
    # would come out rewritten unless it is recognised as in-page.
    rc = _main_with_stdin(
        ["--from", "tracwiki", "--to", "md", "--trac-url", test_url]
        + ["--link-map", f"{test_url}=https://blog.example"],
        "= Stdin row =\n"
        "\n"
        " * Outer item\n"
        "   * Nested item\n"
        "\n"
        "See [#Linkrow x].\n"
        "\n"
        "{{{#!python\n"
        "def f(x):\n"
        "    return x + 1\n"
        "}}}\n",
    )

    assert rc == EXIT_OK
    out = capsys.readouterr().out
    assert out.startswith("# Stdin row")
    assert re.search(
        r"^- Outer item\n +[*-] Nested item$", out, re.M
    ), out
    assert "```python\ndef f(x):\n    return x + 1\n```" in out
    assert "[x](#Linkrow)" in out, out


def test_classifying_a_fault_does_not_import_the_mcp_tools():
    """trac-convert's error path imports classify_fault from
    core.faults, a stdlib-only module, not from mcp.tools.errors: that
    import ran the whole mcp.tools package (every tool handler) just to
    read one fault. Checked in a fresh interpreter, since this process
    has long since imported the package (Trac #191)."""
    import os
    import subprocess
    from pathlib import Path

    src = str(Path(__file__).resolve().parent.parent / "src")
    code = (
        "import sys, xmlrpc.client\n"
        "from trac_mcp_server.cli.convert import _classify_trac_error\n"
        "msg = _classify_trac_error(\n"
        "    xmlrpc.client.Fault(1, 'x'),\n"
        "    'https://trac.example.com',\n"
        ")\n"
        "assert msg == 'Trac fault (wiki operation): x', msg\n"
        "leaked = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m == 'trac_mcp_server.mcp.tools'\n"
        "    or m.startswith('trac_mcp_server.mcp.tools.')\n"
        ")\n"
        "assert not leaked, leaked\n"
    )
    existing = os.environ.get("PYTHONPATH")
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={
            **os.environ,
            "PYTHONPATH": (
                src + os.pathsep + existing if existing else src
            ),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# Review fixes for #210: pinned --from-wiki reads, refusal and fault text
# ---------------------------------------------------------------------------


def test_from_wiki_md_reads_source_and_html_at_one_pinned_version(
    monkeypatch, capsys
):
    """A save between the two reads must not pair version N's source
    with N+1's HTML: the version is read first and both reads name it."""
    _mock_valid_env(monkeypatch)
    sources = {7: "= Heading =\n\nversion seven", None: "= Newer ="}
    htmls = {
        7: '<h1 id="Heading">Heading</h1>\n',
        None: '<h1 id="Newer">Newer</h1>\n',
    }
    mock_instance = _mock_tracclient(
        get_wiki_page_info_return={"version": 7}
    )
    mock_instance.get_wiki_page.side_effect = (
        lambda name, version=None: sources[version]
    )
    mock_instance.get_wiki_page_html.side_effect = (
        lambda name, version=None: htmls[version]
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "MyPage", "--to", "md"])

    assert result == EXIT_OK
    captured = capsys.readouterr()
    assert split_front_matter(captured.out)[1].startswith("# Heading")
    assert captured.err == ""
    mock_instance.get_wiki_page_info.assert_called_once_with("MyPage")
    mock_instance.get_wiki_page.assert_called_once_with("MyPage", 7)
    mock_instance.get_wiki_page_html.assert_called_once_with(
        "MyPage", 7
    )


@pytest.mark.parametrize("info", [{}, 0, None, {"version": 0}])
def test_from_wiki_md_without_a_usable_version_reads_unpinned_and_warns(
    info, monkeypatch, capsys
):
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_return="= Heading =\n\nsome tracwiki body",
        get_wiki_page_html_return=_HEADING_HTML,
    )
    mock_instance.get_wiki_page_info.return_value = info
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "MyPage", "--to", "md"])

    assert result == EXIT_OK
    captured = capsys.readouterr()
    assert split_front_matter(captured.out)[1].startswith("# Heading")
    mock_instance.get_wiki_page.assert_called_once_with("MyPage", None)
    mock_instance.get_wiki_page_html.assert_called_once_with(
        "MyPage", None
    )
    assert "warning: " in captured.err
    assert "version could not be read" in captured.err
    assert "not pinned" in captured.err


def test_from_wiki_md_unpinned_warning_is_silenced_by_quiet(
    monkeypatch, capsys
):
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_return="= Heading =\n\nsome tracwiki body",
        get_wiki_page_html_return=_HEADING_HTML,
    )
    mock_instance.get_wiki_page_info.return_value = {}
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    assert (
        main(["-q", "--from-wiki", "MyPage", "--to", "md"]) == EXIT_OK
    )
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "argv_tail",
    [["--to", "tracwiki"], ["--to-wiki", "DestPage"]],
)
def test_from_wiki_to_tracwiki_reads_no_html_and_pins_nothing(
    argv_tail, monkeypatch, capsys
):
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_return="= Heading =\n\nbody",
        put_wiki_page_return=_PUT_OK,
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    assert main(["--from-wiki", "MyPage", *argv_tail]) == EXIT_OK

    mock_instance.get_wiki_page_html.assert_not_called()
    mock_instance.get_wiki_page_info.assert_not_called()
    mock_instance.get_wiki_page.assert_called_once_with("MyPage")


def test_from_wiki_md_version_info_not_found_names_the_page(
    monkeypatch, capsys
):
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient()
    mock_instance.get_wiki_page_info.side_effect = xmlrpc.client.Fault(
        404, 'Wiki page "NoSuchPage" does not exist'
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "NoSuchPage", "--to", "md"])

    assert result == EXIT_TRAC
    assert (
        "trac-convert: wiki page not found: NoSuchPage\n"
        in capsys.readouterr().err
    )


def test_from_wiki_md_html_not_found_names_the_page(
    monkeypatch, capsys
):
    """The HTML read's fault is classified with the page name, so a
    page deleted between the reads says so, not 'resource not found'."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        get_wiki_page_return="= Heading =\n",
        get_wiki_page_html_side_effect=xmlrpc.client.Fault(
            404, 'Wiki page "MyPage" does not exist'
        ),
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )

    result = main(["--from-wiki", "MyPage", "--to", "md"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "trac-convert: wiki page not found: MyPage\n" in err
    assert "resource not found" not in err


def test_render_text_not_found_without_a_page_stays_generic(
    monkeypatch, capsys
):
    """Text input has no page to name: the generic fault message."""
    _mock_valid_env(monkeypatch)
    mock_instance = _mock_tracclient(
        wiki_to_html_side_effect=xmlrpc.client.Fault(404, "gone")
    )
    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.TracClient",
        lambda _: mock_instance,
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("= Hello =\n"))

    result = main(["--from", "tracwiki", "--to", "md"])

    assert result == EXIT_TRAC
    assert "resource not found (fault 404)" in capsys.readouterr().err


def test_auto_detected_tracwiki_refusal_says_how_to_force_markdown(
    no_trac_configured, monkeypatch, capsys
):
    """``echo hello | trac-convert --to md`` is detected as TracWiki
    (the operator-approved drop of the offline path); the refusal says
    so and names the flag that changes it."""
    monkeypatch.setattr("sys.stdin", io.StringIO("hello\n"))

    result = main(["--to", "md"])

    assert result == EXIT_TRAC
    captured = capsys.readouterr()
    assert captured.out == ""
    assert (
        captured.err == _NEEDS_TRAC + _NO_URL_CONFIG_ERROR + _AUTO_NOTE
    )


def test_explicit_tracwiki_refusal_has_no_auto_detect_note(
    no_trac_configured, monkeypatch, capsys
):
    monkeypatch.setattr("sys.stdin", io.StringIO("hello\n"))

    assert main(["--from", "tracwiki", "--to", "md"]) == EXIT_TRAC

    assert "auto-detected" not in capsys.readouterr().err


def test_bad_config_value_is_shown_on_the_tracwiki_to_md_refusal(
    no_trac_configured, monkeypatch, capsys
):
    """A configuration that exists but is invalid is not 'no Trac
    configured': the ValueError's own text is on the refusal."""
    monkeypatch.setenv("TRAC_URL", "ftp://trac.example.com")
    monkeypatch.setenv("TRAC_USERNAME", _TEST_USER)
    monkeypatch.setenv("TRAC_PASSWORD", _TEST_PASS)
    monkeypatch.setattr("sys.stdin", io.StringIO("= Hello =\n"))

    result = main(["--from", "tracwiki", "--to", "md"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert err.startswith(_NEEDS_TRAC.removesuffix("\n"))
    assert (
        "\n  config error: Invalid Trac URL 'ftp://trac.example.com':"
        " must start with http:// or https://\n"
    ) in err
    assert _TEST_PASS not in err


def test_bad_config_value_is_shown_on_the_from_wiki_credentials_error(
    no_trac_configured, monkeypatch, capsys
):
    monkeypatch.setenv("TRAC_URL", "ftp://trac.example.com")
    monkeypatch.setenv("TRAC_USERNAME", _TEST_USER)
    monkeypatch.setenv("TRAC_PASSWORD", _TEST_PASS)

    result = main(["--from-wiki", "MyPage", "--to", "md"])

    assert result == EXIT_TRAC
    err = capsys.readouterr().err
    assert "no Trac credentials found" in err
    assert (
        "  config error: Invalid Trac URL 'ftp://trac.example.com':"
        " must start with http:// or https://\n"
    ) in err
    assert "needs a Trac connection" not in err
