"""trac-convert --to-wiki runs the write-time link gate (#64) before it
stores the page, as wiki_file_push does (Trac /trac_mcp_server #318).

The real gate runs on the HTML the fake client renders; only the last
row is live.
"""

import io
import logging
import os
import subprocess
import sys
import uuid
import xmlrpc.client
from pathlib import Path

import pytest

import trac_mcp_server
from trac_mcp_server.cli import convert
from trac_mcp_server.cli.convert import (
    EXIT_CONVERSION_ERROR,
    EXIT_OK,
    EXIT_TRAC,
    EXIT_TRAC_OUTCOME_UNKNOWN,
    EXIT_TRAC_STORED,
    main,
)
from trac_mcp_server.core.client import (
    WikiPageStoredReadbackFailed,
    WikiPageWriteOutcomeUnknown,
)

BASE = "https://trac.example.org/proj"
BROKEN_SOURCE = "See [[NoSuchPageHereAtAll]] for detail."
BROKEN_HTML = (
    '<p>\nSee <a class="missing wiki" '
    f'href="{BASE}/wiki/NoSuchPageHereAtAll" rel="nofollow">'
    "NoSuchPageHereAtAll</a> for detail.\n</p>\n"
)
CLEAN_SOURCE = "Nothing to see here."
CLEAN_HTML = "<p>\nNothing to see here.\n</p>\n"
# An advisory finding (link_ref_in_code_span): a warning, not a refusal.
ADVISORY_SOURCE = "See {{{wiki:SomePage}}} here."
ADVISORY_HTML = "<p>\nSee <code>wiki:SomePage</code> here.\n</p>\n"
ATTACHMENT_SOURCE = "See attachment:x.jpg here."
ATTACHMENT_HTML = (
    '<p>\nSee <a class="missing attachment">attachment:x.jpg</a> here.'
    "\n</p>\n"
)
# Two cross-instance targets on the configured host.
TWO_TARGETS_SOURCE = "See a:wiki:One and b:wiki:Two."
TWO_TARGETS_HTML = (
    "<p>\nSee "
    '<a class="ext-link" href="https://trac.example.org/a/intertrac/'
    'wiki%3AOne">a:wiki:One</a> and '
    '<a class="ext-link" href="https://trac.example.org/b/intertrac/'
    'wiki%3ATwo">b:wiki:Two</a>.\n</p>\n'
)
SPLIT = (
    "- Cause: unknown. Suspects:\n"
    "  - first suspect;\n"
    "  - second suspect.\n"
    "\n"
    "  1\\. A paragraph that belongs after the list.\n"
    "- Guard: next item.\n"
)


class FakeClient:
    """The four things ``--to-wiki`` asks of a TracClient."""

    def __init__(self):
        self.config = None
        self.html = CLEAN_HTML
        self.render_error: Exception | None = None
        self.put_error: Exception | None = None
        self.attachments: list[str] = []
        self.rendered: list[str] = []
        self.puts: list[tuple[str, str]] = []

    def wiki_to_html(self, content):
        self.rendered.append(content)
        if self.render_error is not None:
            raise self.render_error
        return self.html

    def list_wiki_attachments(self, page):
        return [f"{page}/{name}" for name in self.attachments]

    def put_wiki_page(self, page, content, comment):
        self.puts.append((page, content))
        if self.put_error is not None:
            raise self.put_error
        return {"name": page, "version": 2}


@pytest.fixture
def trac(monkeypatch, isolated_config):
    monkeypatch.setenv("TRAC_URL", BASE)
    monkeypatch.setenv("TRAC_USERNAME", "testuser")
    monkeypatch.setenv("TRAC_PASSWORD", "testpass")
    monkeypatch.delenv("TRAC_WRITE_GATE", raising=False)
    monkeypatch.delenv("TRAC_ALLOWED_INSTANCES", raising=False)
    fake = FakeClient()

    def factory(config):
        fake.config = config
        return fake

    monkeypatch.setattr(convert, "TracClient", factory)
    return fake


def _run(monkeypatch, text, *argv, source="tracwiki"):
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    return main(["--to-wiki", "P", "--from", source, *argv])


def test_a_broken_link_is_refused_and_nothing_stored(
    trac, monkeypatch, capsys
):
    trac.html = BROKEN_HTML
    rc = _run(monkeypatch, BROKEN_SOURCE)
    err = capsys.readouterr().err
    assert rc == EXIT_CONVERSION_ERROR == 3
    assert trac.puts == []
    assert (
        "trac-convert: refusing to store wiki page P: link check failed"
        in err.splitlines()
    )
    assert "missing_local_target" in err
    assert "--target-cap" not in err


def test_the_refusal_is_printed_under_quiet(trac, monkeypatch, capsys):
    trac.html = BROKEN_HTML
    rc = _run(monkeypatch, BROKEN_SOURCE, "--quiet")
    err = capsys.readouterr().err
    assert rc == 3
    assert trac.puts == []
    assert "refusing to store wiki page P" in err
    assert "missing_local_target" in err
    assert "warning:" not in err


def test_conversion_warnings_follow_the_refusal(
    trac, monkeypatch, capsys
):
    trac.html = BROKEN_HTML
    rc = _run(
        monkeypatch,
        BROKEN_SOURCE + "\n\n" + SPLIT,
        source="md",
    )
    err = capsys.readouterr().err
    assert rc == 3
    warnings = [x for x in err.splitlines() if x.startswith("warning:")]
    assert len(warnings) == 1, err
    assert "list item" in warnings[0].lower()
    assert err.index("refusing to store") < err.index("warning:")


def test_the_opt_out_line_stores(trac, monkeypatch, capsys):
    trac.html = BROKEN_HTML
    rc = _run(
        monkeypatch,
        BROKEN_SOURCE
        + "\npreview-checks: allow missing_local_target\n",
    )
    assert rc == EXIT_OK
    assert len(trac.puts) == 1
    assert capsys.readouterr().err == ""


def test_a_clean_page_is_stored_silently(trac, monkeypatch, capsys):
    rc = _run(monkeypatch, CLEAN_SOURCE)
    assert rc == EXIT_OK
    assert trac.puts == [("P", CLEAN_SOURCE)]
    assert trac.rendered == [CLEAN_SOURCE]
    assert capsys.readouterr().err == ""


def test_the_gate_checks_the_converted_text(trac, monkeypatch):
    rc = _run(monkeypatch, "# Title\n\nbody", source="md")
    assert rc == EXIT_OK
    assert trac.rendered == [trac.puts[0][1]]
    assert trac.rendered[0].startswith("= Title =")


@pytest.mark.parametrize("flags", [[], ["--quiet"]])
def test_a_check_that_cannot_run_stores_with_one_note(
    trac, monkeypatch, capsys, flags
):
    trac.render_error = xmlrpc.client.Fault(1, "boom")
    # With no logging configured Python prints a WARNING record to
    # stderr by itself; pytest's root handlers would hide that.
    with monkeypatch.context() as patched:
        patched.setattr(logging.root, "handlers", [])
        rc = _run(monkeypatch, CLEAN_SOURCE, *flags)
    lines = capsys.readouterr().err.splitlines()
    assert rc == EXIT_OK
    assert len(trac.puts) == 1
    assert len(lines) == 1, lines
    assert lines[0].startswith("NOTE: the link check could not run")
    assert "wiki_render_check" in lines[0]


def test_the_null_handler_is_added_once(trac, monkeypatch):
    logger = logging.getLogger("trac_mcp_server.mcp.tools.write_gate")
    _run(monkeypatch, CLEAN_SOURCE)
    _run(monkeypatch, CLEAN_SOURCE)
    nulls = [
        h for h in logger.handlers if isinstance(h, logging.NullHandler)
    ]
    assert len(nulls) == 1


@pytest.mark.parametrize("flags", [[], ["--quiet"]])
def test_gate_off_stores_and_says_so(trac, monkeypatch, capsys, flags):
    monkeypatch.setenv("TRAC_WRITE_GATE", "0")
    trac.html = BROKEN_HTML
    rc = _run(monkeypatch, BROKEN_SOURCE, *flags)
    err = capsys.readouterr().err
    assert rc == EXIT_OK
    assert len(trac.puts) == 1
    assert trac.rendered == []
    assert len(err.splitlines()) == 1, err
    assert "TRAC_WRITE_GATE=0" in err
    assert "write_gate: false" in err
    assert "NOT link-checked" in err
    assert "daemon" not in err


def test_an_advisory_finding_is_a_warning(trac, monkeypatch, capsys):
    trac.html = ADVISORY_HTML
    rc = _run(monkeypatch, ADVISORY_SOURCE)
    lines = capsys.readouterr().err.splitlines()
    assert rc == EXIT_OK
    assert len(trac.puts) == 1
    assert len(lines) == 1, lines
    assert lines[0].startswith("warning: [")
    assert "link_ref_in_code_span" in lines[0]


def test_an_advisory_finding_is_hidden_by_quiet(
    trac, monkeypatch, capsys
):
    trac.html = ADVISORY_HTML
    rc = _run(monkeypatch, ADVISORY_SOURCE, "--quiet")
    assert rc == EXIT_OK
    assert trac.rendered == [ADVISORY_SOURCE]
    assert capsys.readouterr().err == ""


def test_an_attachment_the_page_holds_is_not_refused(
    trac, monkeypatch, capsys
):
    trac.html = ATTACHMENT_HTML
    trac.attachments = ["x.jpg"]
    rc = _run(monkeypatch, ATTACHMENT_SOURCE)
    assert rc == EXIT_OK, capsys.readouterr().err
    assert trac.rendered == [ATTACHMENT_SOURCE]
    assert len(trac.puts) == 1


def test_an_attachment_the_page_lacks_is_refused(trac, monkeypatch):
    trac.html = ATTACHMENT_HTML
    assert _run(monkeypatch, ATTACHMENT_SOURCE) == 3
    assert trac.puts == []


@pytest.mark.parametrize("gate", ["advisory", "off", "unrunnable"])
def test_a_failed_write_prints_no_notes(
    trac, monkeypatch, capsys, gate
):
    trac.html = ADVISORY_HTML
    trac.put_error = xmlrpc.client.Fault(1, "Internal error")
    if gate == "off":
        monkeypatch.setenv("TRAC_WRITE_GATE", "0")
    if gate == "unrunnable":
        trac.render_error = xmlrpc.client.Fault(1, "boom")
    rc = _run(monkeypatch, ADVISORY_SOURCE)
    err = capsys.readouterr().err
    assert rc == EXIT_TRAC
    assert len(err.splitlines()) == 1, err
    assert "warning:" not in err
    assert "NOTE" not in err


@pytest.mark.parametrize(
    "error, code",
    [
        (
            WikiPageStoredReadbackFailed("stored", "P", BASE, None),
            EXIT_TRAC_STORED,
        ),
        (
            WikiPageWriteOutcomeUnknown("no answer", "P", OSError()),
            EXIT_TRAC_OUTCOME_UNKNOWN,
        ),
    ],
)
def test_a_page_that_may_be_stored_keeps_the_notes(
    trac, monkeypatch, capsys, error, code
):
    trac.html = ADVISORY_HTML
    trac.put_error = error
    assert _run(monkeypatch, ADVISORY_SOURCE) == code
    err = capsys.readouterr().err
    assert "warning: [" in err
    assert "link_ref_in_code_span" in err


@pytest.mark.parametrize("cap, code", [("1", 3), ("2", 0)])
def test_target_cap_reaches_the_gate(
    trac, monkeypatch, capsys, cap, code
):
    # Only the network fetch is stubbed: the cap is the real one.
    monkeypatch.setattr(
        "trac_mcp_server.preview.targets._probe_one",
        lambda client, href, timeout: {
            "status": "exists",
            "resolved_url": href,
        },
    )
    trac.html = TWO_TARGETS_HTML
    rc = _run(monkeypatch, TWO_TARGETS_SOURCE, "--target-cap", cap)
    err = capsys.readouterr().err
    assert rc == code, err
    if code:
        assert "target_check_capped" in err
        assert "--target-cap N" in err
        assert "1 to 500" in err


@pytest.mark.parametrize("value", ["0", "501", "x", "1.5"])
def test_a_bad_target_cap_is_a_usage_error(value, capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["--to-wiki", "P", "--target-cap", value])
    assert excinfo.value.code == 2
    assert "must be an integer from 1 to 500" in capsys.readouterr().err


def test_target_cap_bounds_are_the_tools():
    from trac_mcp_server.mcp.tools.write_gate import TARGET_CAP_SCHEMA

    parser = convert.build_parser()
    assert (
        parser.parse_args([]).target_cap == TARGET_CAP_SCHEMA["default"]
    )
    assert convert._MAX_TARGET_CAP == TARGET_CAP_SCHEMA["maximum"]


def test_a_plain_conversion_does_not_import_the_gate():
    src = str(Path(trac_mcp_server.__file__).parents[1])
    code = (
        "import io, sys\n"
        "from trac_mcp_server.cli.convert import main\n"
        "sys.stdin = io.StringIO('# a')\n"
        "assert main(['--from', 'md', '--to', 'tracwiki']) == 0\n"
        "assert 'trac_mcp_server.mcp.tools.write_gate' not in sys.modules\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "PYTHONPATH": src},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.live
class TestToWikiLinkGateLive:
    """The gate in front of ``--to-wiki``, against REAL Trac."""

    def test_a_broken_link_is_refused_and_a_clean_page_stored(
        self, tmp_path, capsys
    ):
        from tests.live_helpers import (
            cleanup,
            trac_test_client,
            trac_test_url,
        )

        client = trac_test_client()
        tag = uuid.uuid4().hex[:8]
        name = f"Scratch/Ticket318ToWikiGate{tag}"
        source = tmp_path / "page.tw"
        argv = [
            str(source),
            "--to-wiki",
            name,
            "--from",
            "tracwiki",
            "--trac-url",
            trac_test_url(),
        ]
        try:
            source.write_text(
                f"See [[NoSuchPage318{tag}]] for detail.\n",
                encoding="utf-8",
            )
            rc = main(argv)
            err = capsys.readouterr().err
            assert rc == EXIT_CONVERSION_ERROR, err
            assert "missing_local_target" in err
            # Trac either faults or answers an empty info.
            try:
                info = client.get_wiki_page_info(name)
            except Exception:
                info = None
            assert not info, "the refused write created the page"

            clean = "Ticket 318 live row. Nothing to link.\n"
            source.write_text(clean, encoding="utf-8")
            rc = main(argv)
            assert rc == EXIT_OK, capsys.readouterr().err
            assert client.get_wiki_page(name) == clean
        finally:
            cleanup(client.delete_wiki_page, name, what=f"page {name}")
