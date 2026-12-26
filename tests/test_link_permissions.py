"""Link checks for a Trac account without WIKI_VIEW or TICKET_VIEW (Trac
/trac_mcp_server #361).

The ``row361*`` fixtures and ``WIKI_VIEW_FAULT`` are what Trac 1.6
returned on 2026-12-26 for two restricted accounts: ticket 1, its comment
1, its attachment, report 1 and the page ``SecretPage`` exist; ticket 99,
comment 9 and ``NoSuchPage`` do not.
"""

import asyncio
import json
import xmlrpc.client
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from trac_mcp_server.mcp.tools.render_check import (
    _handle_ticket_render_check,
)
from trac_mcp_server.mcp.tools.write_gate import check_write
from trac_mcp_server.preview.checks import build_warnings
from trac_mcp_server.preview.facts import extract_facts
from trac_mcp_server.preview.gate import ADVISORY_CODES, is_blocking

FIXTURES = Path(__file__).parent / "fixtures" / "convert_preview"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text())

# TracXMLRPC answers a PermissionError with code 403 and Trac's own text.
WIKI_VIEW_FAULT = xmlrpc.client.Fault(
    403,
    "WIKI_VIEW privileges are required to perform this operation. "
    "You don't have the required permissions.",
)


def _html(row):
    return (FIXTURES / f"{row}.html").read_text()


def _findings(row):
    return build_warnings(
        None,
        MANIFEST[row]["tracwiki"],
        extract_facts(_html(row)),
        probes={},
        check_targets=False,
        source_format="tracwiki",
    )


def _check(client, content="See #1.", recheck="ticket_render_check"):
    client.config.trac_url = "https://trac.example.org/trac_test"
    return asyncio.run(
        check_write(
            client, content, field="comment", recheck_with=recheck
        )
    )


def _fault_note(fault, recheck="ticket_render_check"):
    client = MagicMock()
    client.wiki_to_html.side_effect = fault
    outcome = _check(client, recheck=recheck)
    assert not outcome.refused
    assert not outcome.checked
    return "\n".join(outcome.summary_lines())


# --- 1. the UNCHECKED note names the permission -----------------------


def test_permission_fault_note_names_the_permission():
    note = _fault_note(WIKI_VIEW_FAULT)
    assert "UNCHECKED" in note
    assert "not verified clean" in note
    assert "lacks WIKI_VIEW" in note
    assert "every write by this account" in note
    assert "(Fault)" not in note
    # The ticket page still renders for this account, its wiki links do
    # not resolve there.
    assert "ticket_render_check, which cannot verify wiki links" in note


@pytest.mark.parametrize("recheck", ["wiki_render_check", None])
def test_permission_note_names_no_tool_that_needs_the_permission(
    recheck,
):
    note = _fault_note(WIKI_VIEW_FAULT, recheck)
    assert "render_check" not in note
    assert "an account that has WIKI_VIEW" in note


def test_permission_note_names_no_tool_the_profile_withdrew():
    with patch(
        "trac_mcp_server.mcp.tools.write_gate._tool_is_served",
        return_value=False,
    ):
        note = _fault_note(WIKI_VIEW_FAULT)
    assert "render_check" not in note
    assert "an account that has WIKI_VIEW" in note


@pytest.mark.parametrize(
    "fault",
    [
        xmlrpc.client.Fault(1, "boom"),
        # A quoted name is no evidence of a permission fault (#188).
        xmlrpc.client.Fault(1, "Invalid name 'WIKI_VIEW permission'"),
        # Refused, but no permission named: nothing to tell the writer.
        xmlrpc.client.Fault(403, "Insufficient privileges"),
    ],
)
def test_other_faults_keep_the_general_note(fault):
    note = _fault_note(fault)
    assert "could not run on comment (Fault)" in note
    assert "every write by this account" not in note


# --- 2. a ticket this account may not view ----------------------------


@pytest.mark.parametrize(
    "row,what,count",
    [
        ("row361a_hidden_ticket", "a ticket that does not exist", 2),
        (
            "row361e_hidden_attachment",
            "an attachment that Trac did not find",
            1,
        ),
    ],
)
def test_missing_link_says_the_account_may_not_view_it(
    row, what, count
):
    found = _findings(row)
    assert [w["code"] for w in found] == [
        "missing_local_target"
    ] * count
    for warning in found:
        assert is_blocking(warning)
        assert f"targets {what}" in warning["message"]
        assert "this account may not view" in warning["message"]
        # The way through for a link that is right.
        opt_out = "preview-checks: allow missing_local_target"
        assert opt_out in warning["message"]
        assert "unknown href" not in warning["message"]


def test_a_comment_link_trac_looked_up_is_still_just_missing():
    """For ``comment:N:ticket:M`` Trac looks the target up whatever the
    account may view, and says so in the title."""
    found = _findings("row361b_dead_comment_link")
    assert [w["code"] for w in found] == ["missing_local_target"] * 2
    for warning in found:
        assert is_blocking(warning)
        assert "does not exist on this instance" in warning["message"]
        assert "may not view" not in warning["message"]


@pytest.mark.parametrize(
    "anchor,expected",
    [
        # versioncontrol/web_ui: browser.py, changeset.py and log.py.
        (
            '<a class="missing source">source:x</a>',
            "this account may not view",
        ),
        (
            '<a class="missing export">export:x</a>',
            "this account may not view",
        ),
        (
            '<a class="missing changeset" title="No permission to view '
            'changeset 1 on (default)">changeset:1</a>',
            "No permission to view changeset 1 on (default)",
        ),
        (
            '<a class="missing source" title="No permission to view '
            'change log">log:x</a>',
            "No permission to view change log",
        ),
    ],
)
def test_repository_links_do_not_claim_the_target_is_absent(
    anchor, expected
):
    (warning,) = build_warnings(
        None, "", extract_facts(anchor), probes={}, check_targets=False
    )
    assert warning["code"] == "missing_local_target"
    assert is_blocking(warning)
    assert expected in warning["message"]
    assert "does not exist" not in warning["message"]


def test_a_missing_page_is_still_just_missing():
    found = _findings("row13_hand_relative_url")
    messages = [
        w["message"]
        for w in found
        if w["code"] == "missing_local_target"
    ]
    assert messages
    assert all("may not view" not in m for m in messages)


# --- 3. forbidden wiki links are reported, never blocking -------------


def test_forbidden_wiki_links_give_one_advisory_finding():
    (warning,) = _findings("row361c_forbidden_wiki")
    assert warning["code"] == "local_target_forbidden"
    assert warning["code"] in ADVISORY_CODES
    assert not is_blocking(warning)
    assert "3 wiki link(s)" in warning["message"]
    assert "not verified" in warning["message"]
    assert warning["message"].count("'SecretPage'") == 1
    assert "'NoSuchPage'" in warning["message"]
    assert warning["evidence"] == {
        "texts": ["SecretPage", "NoSuchPage"]
    }


def test_forbidden_message_is_bounded():
    html = "".join(
        f'<a class="forbidden wiki">Page{i} {"x" * 500}</a>'
        for i in range(40)
    )
    (warning,) = build_warnings(
        None, "", extract_facts(html), probes={}, check_targets=False
    )
    assert "and 30 more" in warning["message"]
    assert len(warning["message"]) < 1500
    assert len(warning["evidence"]["texts"]) == 40


def test_forbidden_ticket_and_report_links_were_found_by_trac():
    """Trac marks these ``forbidden`` only after it found the target, so
    nothing about them is unverified."""
    assert _findings("row361d_forbidden_but_found") == []


def test_forbidden_wiki_link_does_not_refuse_a_write():
    client = MagicMock()
    client.wiki_to_html.return_value = _html("row361c_forbidden_wiki")
    outcome = _check(
        client, MANIFEST["row361c_forbidden_wiki"]["tracwiki"]
    )
    assert not outcome.refused
    assert outcome.checked
    assert "local_target_forbidden" in "\n".join(
        outcome.summary_lines()
    )


def test_ticket_render_check_reports_forbidden_wiki_links():
    row = "row361c_forbidden_wiki"
    client = MagicMock()
    client.config.trac_url = "https://trac.example.org/trac_test"
    page = MagicMock(status_code=200)
    page.text = (
        '<html><body><div class="description"><div class="searchable">'
        f"{_html(row)}</div></div></body></html>"
    )
    client.session.get.return_value = page
    client.get_ticket.return_value = [
        1,
        "2026-09-01T00:00:00",
        "2026-09-01T00:00:00",
        {"description": MANIFEST[row]["tracwiki"]},
    ]
    client.get_ticket_changelog.return_value = []
    result = asyncio.run(
        _handle_ticket_render_check(client, {"ticket_id": 1})
    )
    text = result.content[0].text
    assert "0 error(s), 1 warning(s)" in text
    assert "local_target_forbidden" in text
    assert "No warnings" not in text
    assert "Missing links: none." not in text
    assert "3 wiki link(s) could not be verified" in text
