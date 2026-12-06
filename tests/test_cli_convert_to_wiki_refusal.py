"""trac-convert --to-wiki refuses a conversion that loses code-block
indentation (Trac /trac_mcp_server #295), as wiki_file_push does (#68),
and advises on list item splits (#125) on every Markdown -> TracWiki
conversion."""

import io

from trac_mcp_server.cli.convert import (
    EXIT_CONVERSION_ERROR,
    EXIT_OK,
    main,
)

LOSSY = "# T\n\n{{{#!python\ndef f():\n    return 1\n}}}"
CLEAN = "# T\n\nbody text"
SPLIT = (
    "- Cause: unknown. Suspects:\n"
    "  - first suspect;\n"
    "  - second suspect.\n"
    "\n"
    "  1\\. A paragraph that belongs after the list.\n"
    "- Guard: next item.\n"
)


def _stub_put(monkeypatch):
    calls = []

    def fake(page, content, comment, args):
        calls.append((page, content))
        return {"name": page, "version": 2}, 0

    monkeypatch.setattr(
        "trac_mcp_server.cli.convert._put_wiki_page", fake
    )
    return calls


def _run(monkeypatch, text, argv):
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    return main(argv)


def test_to_wiki_refuses_indentation_loss(monkeypatch, capsys):
    calls = _stub_put(monkeypatch)
    rc = _run(monkeypatch, LOSSY, ["--to-wiki", "P", "--from", "md"])
    err = capsys.readouterr().err
    assert rc == EXIT_CONVERSION_ERROR == 3
    assert calls == []
    assert "trac-convert: refusing to store" in err
    assert "indentation" in err.lower()
    assert "--from tracwiki" in err


def test_to_wiki_refusal_printed_under_quiet(monkeypatch, capsys):
    calls = _stub_put(monkeypatch)
    rc = _run(
        monkeypatch,
        LOSSY,
        ["--to-wiki", "P", "--from", "md", "--quiet"],
    )
    err = capsys.readouterr().err
    assert rc == 3
    assert calls == []
    assert "trac-convert: refusing to store" in err


def test_stdout_keeps_warning_and_exit_zero(monkeypatch, capsys):
    calls = _stub_put(monkeypatch)
    rc = _run(monkeypatch, LOSSY, ["--from", "md", "--to", "tracwiki"])
    cap = capsys.readouterr()
    assert rc == EXIT_OK
    assert calls == []
    assert "{{{" in cap.out
    assert "warning:" in cap.err
    assert "indentation" in cap.err.lower()
    assert "refusing" not in cap.err


def test_output_file_keeps_warning_and_exit_zero(
    monkeypatch, capsys, tmp_path
):
    out = tmp_path / "o.txt"
    rc = _run(
        monkeypatch,
        LOSSY,
        ["--from", "md", "--to", "tracwiki", "-o", str(out)],
    )
    assert rc == EXIT_OK
    assert out.read_text(encoding="utf-8")
    assert "warning:" in capsys.readouterr().err


def test_to_wiki_clean_markdown_still_stores(monkeypatch, capsys):
    calls = _stub_put(monkeypatch)
    rc = _run(monkeypatch, CLEAN, ["--to-wiki", "P", "--from", "md"])
    assert rc == EXIT_OK
    assert len(calls) == 1
    assert calls[0][1].startswith("= T =")


def test_list_item_split_warns(monkeypatch, capsys):
    rc = _run(monkeypatch, SPLIT, ["--from", "md", "--to", "tracwiki"])
    cap = capsys.readouterr()
    assert rc == EXIT_OK
    assert "warning:" in cap.err
    assert "list item" in cap.err.lower()


def test_list_item_split_opt_out(monkeypatch, capsys):
    rc = _run(
        monkeypatch,
        "preview-checks: allow list_item_split\n\n" + SPLIT,
        ["--from", "md", "--to", "tracwiki"],
    )
    cap = capsys.readouterr()
    assert rc == EXIT_OK
    assert "list item" not in cap.err.lower()


def test_list_item_split_warns_on_to_wiki_but_stores(
    monkeypatch, capsys
):
    calls = _stub_put(monkeypatch)
    rc = _run(monkeypatch, SPLIT, ["--to-wiki", "P", "--from", "md"])
    assert rc == EXIT_OK
    assert len(calls) == 1
    assert "list item" in capsys.readouterr().err.lower()
