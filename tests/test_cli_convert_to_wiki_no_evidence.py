"""trac-convert --to-wiki refuses a --from auto detection that found no
markup to go by (Trac /trac_mcp_server #338): the page was stored before
the #301 warning printed, and -q hid it."""

import io
from unittest.mock import MagicMock

import pytest

from trac_mcp_server.cli.convert import (
    _LINK_MAP_NO_EFFECT,
    _ZERO_EVIDENCE_WARNING,
    EXIT_CONVERSION_ERROR,
    EXIT_OK,
    EXIT_TRAC,
    main,
)
from trac_mcp_server.config import Config
from trac_mcp_server.core.client import TracClient

REFUSAL = (
    "trac-convert: refusing to store: --from auto found no Markdown or"
    " TracWiki markup to go by; pass --from md or --from tracwiki\n"
)
PROSE = "just a line of prose\n"
MD_LIST = "- one\n- two\n\n*note* and `code`\n"


@pytest.fixture
def client_class(monkeypatch):
    """Stand in for TracClient; ``return_value`` is the client."""
    url = "https://trac.example.com"
    monkeypatch.setenv("TRAC_URL", url)
    monkeypatch.setenv("TRAC_USERNAME", "user")
    monkeypatch.setenv("TRAC_PASSWORD", "pass")
    client = MagicMock(spec=TracClient)
    client.config = Config(
        trac_url=url, username="user", password="pass"
    )
    client.wiki_to_html.return_value = ""
    client.put_wiki_page.return_value = {"name": "P", "version": 2}
    cls = MagicMock(return_value=client)
    monkeypatch.setattr("trac_mcp_server.cli.convert.TracClient", cls)
    return cls


def _run(monkeypatch, text, argv):
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    return main(argv)


def _stored(client_class):
    put = client_class.return_value.put_wiki_page
    return [call.args[1] for call in put.call_args_list]


@pytest.mark.parametrize(
    "text", [PROSE, MD_LIST, " \t\n\n"], ids=["prose", "list", "blank"]
)
@pytest.mark.parametrize("quiet", [[], ["-q"]], ids=["loud", "quiet"])
def test_refused_and_nothing_stored(
    monkeypatch, capsys, client_class, text, quiet
):
    rc = _run(monkeypatch, text, ["--to-wiki", "P", *quiet])
    out = capsys.readouterr()
    assert rc == EXIT_CONVERSION_ERROR == 3
    # The refusal replaces the #301 warning, so it is the only line.
    assert out.err == REFUSAL
    assert out.out == ""
    # Neither the link check nor the write ran: Trac was not contacted.
    client_class.assert_not_called()
    assert client_class.return_value.method_calls == []


def test_refused_from_a_file(
    monkeypatch, capsys, client_class, tmp_path
):
    source = tmp_path / "notes.md"
    source.write_text(MD_LIST, encoding="utf-8")
    rc = main([str(source), "--to-wiki", "P"])
    assert rc == 3
    assert capsys.readouterr().err == REFUSAL
    client_class.assert_not_called()


@pytest.mark.parametrize("quiet", [[], ["-q"]], ids=["loud", "quiet"])
def test_other_warnings_follow_the_refusal(
    monkeypatch, capsys, client_class, quiet
):
    rc = _run(
        monkeypatch,
        PROSE,
        ["--to-wiki", "P", "--link-map", "http://a/=/b/", *quiet],
    )
    err = capsys.readouterr().err
    assert rc == 3
    other = [] if quiet else [f"warning: {_LINK_MAP_NO_EFFECT}\n"]
    assert err == "".join([REFUSAL, *other])
    client_class.assert_not_called()


def test_empty_input_keeps_the_client_refusal(
    monkeypatch, capsys, client_class
):
    client = client_class.return_value
    # The real method, which refuses "" before any RPC.
    client.put_wiki_page.side_effect = lambda *args: (
        TracClient.put_wiki_page(client, *args)
    )
    rc = _run(monkeypatch, "", ["--to-wiki", "P"])
    err = capsys.readouterr().err
    assert rc == EXIT_TRAC == 4
    assert "Content cannot be empty" in err
    assert "refusing to store" not in err


@pytest.mark.parametrize(
    "argv",
    [
        ["--from", "tracwiki"],
        ["--from", "md"],
        ["--flavor", "chatgpt"],
    ],
    ids=["tracwiki", "md", "flavor"],
)
def test_named_format_stores(monkeypatch, capsys, client_class, argv):
    rc = _run(monkeypatch, PROSE, ["--to-wiki", "P", *argv])
    assert rc == EXIT_OK
    assert len(_stored(client_class)) == 1
    assert "found no Markdown" not in capsys.readouterr().err


def test_auto_with_evidence_stores(monkeypatch, client_class):
    rc = _run(monkeypatch, "a **bold** word\n", ["--to-wiki", "P"])
    assert rc == EXIT_OK
    assert len(_stored(client_class)) == 1


def test_to_stdout_still_passes_through(
    monkeypatch, capsys, client_class
):
    rc = _run(monkeypatch, MD_LIST, ["--to", "tracwiki"])
    out = capsys.readouterr()
    assert rc == EXIT_OK
    assert out.out == MD_LIST
    assert out.err == f"warning: {_ZERO_EVIDENCE_WARNING}\n"
    client_class.assert_not_called()
