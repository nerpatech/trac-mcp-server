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


def _refusal_line(err):
    lines = [
        line
        for line in err.splitlines()
        if line.startswith("trac-convert: refusing to store:")
    ]
    assert len(lines) == 1, err
    return lines[0]


def test_to_wiki_refuses_indentation_loss(monkeypatch, capsys):
    calls = _stub_put(monkeypatch)
    rc = _run(monkeypatch, LOSSY, ["--to-wiki", "P", "--from", "md"])
    err = capsys.readouterr().err
    assert rc == EXIT_CONVERSION_ERROR == 3
    assert calls == []
    line = _refusal_line(err)
    assert "Code block line 2 lost leading whitespace" in line
    assert "(4 -> 0 spaces)" in line
    assert "pass --from tracwiki" in err
    # The advice is stated once: the MCP-worded sentence is not repeated.
    assert "Push it as TracWiki" not in err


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
    _refusal_line(err)
    assert "warning:" not in err


def test_refusal_also_prints_other_warnings(monkeypatch, capsys):
    calls = _stub_put(monkeypatch)
    rc = _run(
        monkeypatch,
        LOSSY + "\n\n" + SPLIT,
        ["--to-wiki", "P", "--from", "md"],
    )
    err = capsys.readouterr().err
    assert rc == 3
    assert calls == []
    _refusal_line(err)
    warn = [x for x in err.splitlines() if x.startswith("warning:")]
    assert len(warn) == 1
    assert "list item" in warn[0].lower()
    assert "lost leading whitespace" not in warn[0]


def test_refusal_other_warnings_silent_under_quiet(monkeypatch, capsys):
    _stub_put(monkeypatch)
    rc = _run(
        monkeypatch,
        LOSSY + "\n\n" + SPLIT,
        ["--to-wiki", "P", "--from", "md", "--quiet"],
    )
    err = capsys.readouterr().err
    assert rc == 3
    _refusal_line(err)
    assert "warning:" not in err


def test_refusal_hint_names_flavor_when_set(monkeypatch, capsys):
    calls = _stub_put(monkeypatch)
    rc = _run(
        monkeypatch,
        LOSSY,
        [
            "--to-wiki",
            "P",
            "--from",
            "md",
            "--flavor",
            "chatgpt",
        ],
    )
    err = capsys.readouterr().err
    assert rc == 3
    assert calls == []
    _refusal_line(err)
    assert "--from tracwiki" in err
    assert "drop --flavor" in err


def test_refusal_hint_has_no_flavor_note_by_default(
    monkeypatch, capsys
):
    _stub_put(monkeypatch)
    _run(monkeypatch, LOSSY, ["--to-wiki", "P", "--from", "md"])
    assert "--flavor" not in capsys.readouterr().err


def test_split_detector_failure_is_a_warning(monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("detector bug")

    monkeypatch.setattr(
        "trac_mcp_server.cli.convert.find_list_item_splits", boom
    )
    rc = _run(monkeypatch, CLEAN, ["--from", "md", "--to", "tracwiki"])
    cap = capsys.readouterr()
    assert rc == EXIT_OK
    assert "body text" in cap.out
    assert (
        "warning: list item split check failed: RuntimeError: detector bug"
        in cap.err
    )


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
