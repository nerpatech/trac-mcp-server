"""The write-time link gate, wired into every write path (ticket #64).

`Rules/testing/SeededDefectFirst` is the whole shape of this file: a gate
that has never been observed refusing is indistinguishable from one that
always passes, and "the offline suite is green" is exactly what a gate
wired into nothing looks like. So **every write path gets both halves** --
a real handler call watched refusing a seeded broken link, and the
corrected content watched being allowed through to the store.

The seeded defect is a dead local wiki link, and the HTML below is what
the live daemon actually rendered for it (captured 2026-09-04), not
hand-written markup that merely resembles it. `missing_local_target` is
the right seed rather than a more exotic code because it is the one #79
spent a whole ticket narrowing: if the narrowing ever regresses, this
file fails loudly on a path that refuses real writes.

One thing worth stating because the ordinary suite hides it: with a bare
`MagicMock` client the gate cannot render, takes its fail-open path and
reports the content as UNCHECKED. That is correct behaviour and it is
asserted here directly -- but it also means the other write-path test
modules are no longer evidence that the gate does anything, and this one
is.
"""

import asyncio
import re
import xmlrpc.client
from unittest.mock import MagicMock, patch

import pytest

from trac_mcp_server.mcp.tools.milestone import (
    _handle_create as _handle_milestone_create,
)
from trac_mcp_server.mcp.tools.milestone import (
    _handle_update as _handle_milestone_update,
)
from trac_mcp_server.mcp.tools.ticket_batch import (
    _handle_batch_create,
    _handle_batch_update,
)
from trac_mcp_server.mcp.tools.ticket_comment import (
    _handle_edit as _handle_comment_edit,
)
from trac_mcp_server.mcp.tools.ticket_comment import (
    _handle_reply as _handle_comment_reply,
)
from trac_mcp_server.mcp.tools.ticket_write import (
    _handle_create as _handle_ticket_create,
)
from trac_mcp_server.mcp.tools.ticket_write import (
    _handle_update as _handle_ticket_update,
)
from trac_mcp_server.mcp.tools.wiki_file import (
    _handle_push as _handle_wiki_file_push,
)
from trac_mcp_server.mcp.tools.wiki_write import (
    _handle_create as _handle_wiki_create,
)
from trac_mcp_server.mcp.tools.wiki_write import (
    _handle_update as _handle_wiki_update,
)
from trac_mcp_server.mcp.tools.write_gate import (
    GATE_OFF_LINE,
    check_write,
    gate_enabled,
    gate_or_refuse,
)

# Captured from the live daemon: `See [[NoSuchPageHereAtAll]] for
# detail.` Trac marks a dead local target with `class="missing wiki"`,
# which is the only signal distinguishing it from a live link.
BROKEN_HTML = (
    '<p>\nSee <a class="missing wiki" '
    'href="https://trac.example.org/trac_mcp_server/wiki/'
    'NoSuchPageHereAtAll" rel="nofollow">NoSuchPageHereAtAll</a> '
    "for detail.\n</p>\n"
)
BROKEN_SOURCE = "See [[NoSuchPageHereAtAll]] for detail."

CLEAN_HTML = "<p>\nNothing to see here.\n</p>\n"
CLEAN_SOURCE = "Nothing to see here."

# Ticket #105's four seeds. Each pair, like the one above, is a render
# `convert_preview` actually produced against /trac_test (captured
# 2026-09-26), not hand-written markup that merely resembles Trac's
# output -- `Rules/testing/SeededDefectFirst`.

# `PR #99999` outside a code span always autolinks to this instance's
# own ticket 99999, whether or not it exists -- Trac renders a dead
# ticket target with no `href` at all, just the `missing ticket` class.
PR_NUMBER_HTML = (
    '<p>\nSee PR <a class="missing ticket">#99999</a> for context.'
    "\n</p>\n"
)
PR_NUMBER_SOURCE = "See PR #99999 for context."

# Ticket #151. A bare `#99999` to a ticket that does not exist, with no
# `PR` in front: the same `missing ticket` anchor Trac rendered for
# `PR_NUMBER_HTML` above (no href), only the surrounding prose differs.
DEAD_TICKET_HTML = (
    '<p>\nSee <a class="missing ticket">#99999</a> for context.\n</p>\n'
)
DEAD_TICKET_SOURCE = "See #99999 for context."

# `bcs:#99999` (a configured prefix) alongside a bare `#99999` in the
# same document -- the bare form resolves to THIS instance's own
# ticket 99999, not bcs's.
SHADOW_HTML = (
    '<p>\nSee <a class="ext-link" '
    'href="https://trac.example.org/bcs/intertrac/%2399999" '
    'title="#99999 in Backyard Control System (b-node)">'
    '<span class="icon">​</span>bcs:#99999</a> and also '
    '<a class="missing ticket">#99999</a> in the same paragraph.'
    "\n</p>\n"
)
SHADOW_SOURCE = "See bcs:#99999 and also #99999 in the same paragraph."

# `auto_pm:#99999` written ON auto_pm, back when self-entries were not
# yet in `[intertrac]` -- unconfigured renders as plain text, no anchor
# at all. Hand-built rather than re-captured: the operator has since
# added self-entries (auto_pm:#155), so this exact shape is no longer
# producible live on this host -- see `_check_unconfigured_intertrac_
# prefix`'s docstring on `own_prefix`. The shape itself (an unconfigured
# prefix renders as bare text) is the same one every other row in this
# module already exercises for an ordinary typo'd prefix, just applied
# to the self case.
SELF_PREFIX_HTML = "<p>\nSee auto_pm:#99999 for the self case.\n</p>\n"
SELF_PREFIX_SOURCE = "See auto_pm:#99999 for the self case."

# A bare `comment:99` renders as ordinary text always -- Trac has no
# `missing` class for this realm the way it does for a wiki or ticket
# target, confirmed live: the render is IDENTICAL whether comment 99
# exists on the current ticket or not. Only the ticket's own comment
# numbers, not the HTML, can tell the two apart.
DANGLING_COMMENT_HTML = "<p>\nSee comment:99 for context.\n</p>\n"
DANGLING_COMMENT_SOURCE = "See comment:99 for context."

# Ticket #108. `comment:N:ticket:M` is Trac's own form for a comment on
# ANOTHER ticket, and it resolves -- captured from /trac_test
# (2026-10-02), where ticket 1 has six comments. The bare pattern used
# to match the leading `comment:5` and refuse it as dangling on the
# ticket being written.
SCOPED_COMMENT_HTML = (
    '<p>\nSee <a class="closed ticket" '
    'href="https://trac.example.org/trac_test/ticket/1#comment:5" '
    'title="Comment 5 for #1: task: Update CLI reference to document '
    '--json flag behavior (closed: fixed)">comment:5:ticket:1</a> '
    "for context.\n</p>\n"
)
SCOPED_COMMENT_SOURCE = "See comment:5:ticket:1 for context."


def _client(html=CLEAN_HTML):
    """A client that renders, so the gate can actually run.

    `wiki_to_html` is the one call the gate makes on its own behalf;
    everything else on this mock belongs to the handler under test.
    """
    client = MagicMock()
    client.config = MagicMock()
    client.config.write_gate = True
    client.config.max_batch_size = 500
    client.config.max_parallel_requests = 5
    client.wiki_to_html.return_value = html
    return client


def _text(result):
    return "\n".join(
        c.text for c in result.content if hasattr(c, "text")
    )


# ---------------------------------------------------------------------
# The unit: check_write.
# ---------------------------------------------------------------------


def test_check_write_refuses_a_broken_link():
    outcome = asyncio.run(
        check_write(
            _client(BROKEN_HTML),
            BROKEN_SOURCE,
            field="content",
            recheck_with="wiki_render_check",
        )
    )
    assert outcome.refused
    assert outcome.checked
    assert "missing_local_target" in outcome.refusal_text
    assert "Refusing to write content" in outcome.refusal_text


def test_check_write_allows_clean_content():
    outcome = asyncio.run(
        check_write(
            _client(),
            CLEAN_SOURCE,
            field="content",
            recheck_with="wiki_render_check",
        )
    )
    assert not outcome.refused
    assert outcome.checked


def test_empty_content_is_not_checked_and_not_a_finding():
    """A write that carries no text for this field has nothing to
    check. Distinct from clean content: `checked` is False, so nothing
    downstream can report it as verified."""
    outcome = asyncio.run(
        check_write(
            _client(),
            "",
            field="comment",
            recheck_with="ticket_render_check",
        )
    )
    assert not outcome.refused
    assert not outcome.checked


def test_a_render_failure_does_not_refuse_but_says_so_loudly():
    """The gate failing is not the author's fault -- refusing here would
    stop every write on the store whenever the renderer hiccups. But
    silence would read as "checked and clean", which is the failure
    ticket #64 section 3 exists to prevent, so the response must say
    UNCHECKED in as many words."""
    client = _client()
    client.wiki_to_html.side_effect = xmlrpc.client.Fault(1, "boom")

    outcome = asyncio.run(
        check_write(
            client,
            BROKEN_SOURCE,
            field="description",
            recheck_with="ticket_render_check",
        )
    )
    assert not outcome.refused
    assert not outcome.checked
    note = "\n".join(outcome.summary_lines())
    assert "UNCHECKED" in note
    assert "not verified clean" in note
    assert "Re-check it with ticket_render_check." in note


def test_the_unchecked_note_names_no_tool_when_none_covers_the_field():
    """Ticket #87. This note used to infer its tool from the field name
    -- `content` meant wiki, anything else meant ticket -- which was
    right for all five write paths that existed and wrong for the
    milestone description this ticket added, where NO render-check tool
    can see the content.

    Asserted as an absence as well as a presence, because the failure
    being guarded against is a confidently wrong instruction, not a
    missing one: naming `ticket_render_check` here sends the author to
    a tool that will not show them their milestone, on the one path
    whose entire purpose is to stop an unchecked write reading as a
    clean one."""
    client = _client()
    client.wiki_to_html.side_effect = xmlrpc.client.Fault(1, "boom")

    outcome = asyncio.run(
        check_write(
            client,
            BROKEN_SOURCE,
            field="description",
            recheck_with=None,
        )
    )
    note = "\n".join(outcome.summary_lines())
    assert "UNCHECKED" in note
    assert "render_check" not in note
    assert "read the rendered page" in note


def _unchecked_note(recheck_with):
    client = _client()
    client.wiki_to_html.side_effect = xmlrpc.client.Fault(1, "boom")
    outcome = asyncio.run(
        check_write(
            client,
            BROKEN_SOURCE,
            field="description",
            recheck_with=recheck_with,
        )
    )
    return "\n".join(outcome.summary_lines())


def _serve_profile(profile):
    from pathlib import Path

    from trac_mcp_server.config_schema import ServerConfig
    from trac_mcp_server.mcp.server import (
        PING_SPEC,
        build_registry,
        set_registry,
    )
    from trac_mcp_server.mcp.tools import ALL_SPECS
    from trac_mcp_server.mcp.tools.registry import (
        load_permissions_file,
        with_page_alias,
        with_strict_schema,
    )

    specs = with_strict_schema(with_page_alias([PING_SPEC] + ALL_SPECS))
    allowed = (
        load_permissions_file(
            Path(__file__).resolve().parents[3]
            / "scripts"
            / "scenarios"
            / f"{profile}.permissions"
        )
        if profile
        else None
    )
    set_registry(build_registry(specs, allowed, ServerConfig()))


@pytest.fixture
def restore_registry():
    from trac_mcp_server.mcp import server as server_module
    from trac_mcp_server.mcp.server import set_registry

    previous = server_module._registry
    try:
        yield
    finally:
        set_registry(previous)


def test_the_recheck_hint_is_dropped_when_the_profile_lacks_the_tool(
    restore_registry,
):
    """Trac /trac_mcp_server #305: ticket_manager no longer serves
    ticket_render_check, so naming it sends the author to "Unknown
    tool"; the note falls back to reading the rendered page."""
    _serve_profile("ticket_manager")
    note = _unchecked_note("ticket_render_check")
    assert "ticket_render_check" not in note
    assert "No render-check tool covers this field" in note


def test_the_recheck_hint_names_a_tool_the_registry_serves(
    restore_registry,
):
    _serve_profile(None)
    note = _unchecked_note("ticket_render_check")
    assert "Re-check it with ticket_render_check." in note


def test_the_pragma_lets_deliberate_content_through():
    """Ticket #64 section 6: the #58 opt-out governs blocking too.
    Scoped to the code it names, never a document-wide mute."""
    source = (
        BROKEN_SOURCE + "\npreview-checks: allow missing_local_target\n"
    )
    outcome = asyncio.run(
        check_write(
            _client(BROKEN_HTML),
            source,
            field="content",
            recheck_with="wiki_render_check",
        )
    )
    assert not outcome.refused, outcome.refusal_text


def test_the_pragma_is_scoped_to_the_code_it_names():
    """Opting out of one code must not mute another. Without this the
    hatch quietly becomes the document-wide mute #58 refused to
    build."""
    source = (
        BROKEN_SOURCE + "\npreview-checks: allow escaped_link_target\n"
    )
    outcome = asyncio.run(
        check_write(
            _client(BROKEN_HTML),
            source,
            field="content",
            recheck_with="wiki_render_check",
        )
    )
    assert outcome.refused
    assert "missing_local_target" in outcome.refusal_text


def test_the_kill_switch_turns_the_gate_off():
    """Ruling 5. Default on; off only for an emergency on the shared
    daemon."""
    client = _client(BROKEN_HTML)
    assert gate_enabled(client)

    client.config.write_gate = False
    assert not gate_enabled(client)

    refusal, lines = asyncio.run(
        gate_or_refuse(
            client,
            {"content": BROKEN_SOURCE},
            {},
            recheck_with="wiki_render_check",
        )
    )
    # Ticket #153: off, the gate checks nothing and SAYS so.
    assert refusal is None and lines == [GATE_OFF_LINE]
    client.wiki_to_html.assert_not_called()


def test_gate_defaults_on_for_a_config_without_the_field():
    """A Config built before this field existed must keep the gate,
    not silently lose it."""

    class OldConfig:
        pass

    client = MagicMock()
    client.config = OldConfig()
    assert gate_enabled(client)


def test_first_refusal_wins_across_fields():
    """Each field costs a render round trip, and an author who has to
    fix the description will re-send the comment with it anyway."""
    refusal, _ = asyncio.run(
        gate_or_refuse(
            _client(BROKEN_HTML),
            {"description": BROKEN_SOURCE, "comment": BROKEN_SOURCE},
            {},
            recheck_with="ticket_render_check",
        )
    )
    assert refusal is not None
    assert "Refusing to write description" in _text(refusal)


# ---------------------------------------------------------------------
# Ticket #105's four checks, each watched refusing its own seed and
# allowing clean content through -- SeededDefectFirst applied per check
# rather than once for the gate as a whole, since each is its own rule
# with its own failure mode to pin.
# ---------------------------------------------------------------------


def test_pr_number_as_ticket_refuses_and_clean_pr_mention_passes():
    outcome = asyncio.run(
        check_write(
            _client(PR_NUMBER_HTML),
            PR_NUMBER_SOURCE,
            field="comment",
            recheck_with="ticket_render_check",
        )
    )
    assert outcome.refused
    assert "pr_number_as_ticket" in outcome.refusal_text
    # Ticket #151: the "Also reported, not blocking" list no longer
    # repeats the same `#99999` as a `bare_ticket_ref` advisory.
    assert "bare_ticket_ref" not in outcome.refusal_text

    clean = asyncio.run(
        check_write(
            _client(CLEAN_HTML),
            "See PR 100 for context.",
            field="comment",
            recheck_with="ticket_render_check",
        )
    )
    assert not clean.refused


def test_bare_ref_shadows_prefixed_refuses_and_a_lone_bare_ref_passes():
    outcome = asyncio.run(
        check_write(
            _client(SHADOW_HTML),
            SHADOW_SOURCE,
            field="comment",
            recheck_with="ticket_render_check",
        )
    )
    assert outcome.refused
    assert "bare_ref_shadows_prefixed" in outcome.refusal_text
    assert "bare_ticket_ref" not in outcome.refusal_text

    # The other half of #105's own scoping note: a lone bare reference
    # with no prefixed twin is NOT this check's population. An EXISTING
    # ticket (no "missing" class), so `missing_local_target` doesn't
    # also fire and muddy what this assertion is isolating.
    lone_html = (
        '<p>\nSee <a class="ticket" '
        'href="https://trac.example.org/trac_test/ticket/1" '
        'title="#1: task: something">#1</a> alone.\n</p>\n'
    )
    lone = asyncio.run(
        check_write(
            _client(lone_html),
            "See #1 alone.",
            field="comment",
            recheck_with="ticket_render_check",
        )
    )
    assert not lone.refused, lone.refusal_text
    # Ticket #151: and it is not reported at all -- a correct citation
    # of an existing ticket used to come back as a `bare_ticket_ref`
    # advisory line on every write that cited anything.
    assert lone.advisory == [], lone.advisory
    assert lone.summary_lines() == []


def test_dead_bare_ticket_ref_still_refuses_as_missing_local_target():
    """Ticket #151's seeded control. Removing `bare_ticket_ref` must not
    let a bare `#N` to a ticket that does not exist through: Trac renders
    it `class="missing ticket"` (same captured shape as `PR_NUMBER_HTML`)
    and `missing_local_target` refuses it at `error`."""
    outcome = asyncio.run(
        check_write(
            _client(DEAD_TICKET_HTML),
            DEAD_TICKET_SOURCE,
            field="comment",
            recheck_with="ticket_render_check",
        )
    )
    assert outcome.refused
    assert "[missing_local_target]" in outcome.refusal_text
    assert "#99999" in outcome.refusal_text
    assert "bare_ticket_ref" not in outcome.refusal_text
    assert outcome.advisory == []


def test_self_intertrac_prefix_refuses_and_clean_configured_ref_passes():
    """Ticket #105. Hand-built HTML rather than a fresh live capture --
    see `SELF_PREFIX_HTML`'s own comment: the operator has since added
    self-entries to `[intertrac]` (auto_pm:#155), so this exact
    unconfigured-self shape can no longer be produced live on this
    host. The shape itself (an unconfigured prefix renders as bare
    text) is not new; only which prefix counts as "self" is."""
    client = _client(SELF_PREFIX_HTML)
    client.config.trac_url = "https://trac.example.org/auto_pm"

    outcome = asyncio.run(
        check_write(
            client,
            SELF_PREFIX_SOURCE,
            field="comment",
            recheck_with="ticket_render_check",
        )
    )
    assert outcome.refused
    assert "self_intertrac_prefix" in outcome.refusal_text

    clean_client = _client(CLEAN_HTML)
    clean_client.config.trac_url = "https://trac.example.org/auto_pm"
    clean = asyncio.run(
        check_write(
            clean_client,
            CLEAN_SOURCE,
            field="comment",
            recheck_with="ticket_render_check",
        )
    )
    assert not clean.refused


def test_dangling_comment_ref_refuses_and_a_known_number_passes():
    outcome = asyncio.run(
        check_write(
            _client(DANGLING_COMMENT_HTML),
            DANGLING_COMMENT_SOURCE,
            field="comment",
            recheck_with="ticket_render_check",
            known_comment_numbers=frozenset({1, 2, 3}),
        )
    )
    assert outcome.refused
    assert "dangling_comment_ref" in outcome.refusal_text

    clean = asyncio.run(
        check_write(
            _client(DANGLING_COMMENT_HTML),
            DANGLING_COMMENT_SOURCE,
            field="comment",
            recheck_with="ticket_render_check",
            known_comment_numbers=frozenset({1, 2, 99}),
        )
    )
    assert not clean.refused


def test_dangling_comment_ref_does_not_run_without_ticket_context():
    """`None` (no ticket_id supplied by the caller) means the check
    cannot run, not that the ticket has no comments -- a wiki or
    milestone write has no ticket to check against at all."""
    outcome = asyncio.run(
        check_write(
            _client(DANGLING_COMMENT_HTML),
            DANGLING_COMMENT_SOURCE,
            field="comment",
            recheck_with="ticket_render_check",
        )
    )
    assert not outcome.refused


@pytest.mark.parametrize(
    "source",
    [
        SCOPED_COMMENT_SOURCE,
        # Trac maps `bug` and `issue` to the ticket realm.
        "See comment:5:bug:1 for context.",
        "See comment:5:issue:1 for context.",
        # The bracket form carries the same target.
        "See [comment:5:ticket:1 the fifth one] for context.",
        # An absolute URL's fragment is not a TracLinks reference --
        # shape from auto_pm:#71's description, found by #108's sweep.
        "See https://trac.example.org/trac_test/ticket/1#comment:5 too.",
        "See [https://trac.example.org/trac_test/ticket/1#comment:5 it].",
    ],
)
def test_comment_scoped_to_another_ticket_is_not_dangling(source):
    """Ticket #108: comment 5 does not exist on THIS ticket, but the
    reference names comment 5 of ticket 1, so this check has nothing
    to say about it."""
    outcome = asyncio.run(
        check_write(
            _client(SCOPED_COMMENT_HTML),
            source,
            field="description",
            recheck_with="ticket_render_check",
            known_comment_numbers=frozenset({1}),
        )
    )
    assert not outcome.refused, outcome.refusal_text


def test_a_bare_ref_beside_a_scoped_one_still_refuses():
    """Blanking the scoped form must not hide a genuinely dangling bare
    `comment:N` in the same document -- it is the bare one reported."""
    outcome = asyncio.run(
        check_write(
            _client(SCOPED_COMMENT_HTML),
            "See comment:5:ticket:1 and comment:9 for context.",
            field="description",
            recheck_with="ticket_render_check",
            known_comment_numbers=frozenset({1}),
        )
    )
    assert outcome.refused
    assert "'comment:9'" in outcome.refusal_text
    assert "'comment:5'" not in outcome.refusal_text


def test_ticket_create_refuses_a_bare_comment_ref():
    """Ticket #108's second half: a new ticket has no comments, so a
    bare `comment:N` in its description is dangling for every N. The
    create path used to skip the check for want of a ticket id, which
    let a description in that no update could ever re-save."""
    result = _ticket_create(
        _client(DANGLING_COMMENT_HTML), DANGLING_COMMENT_SOURCE
    )
    assert result.is_error, _text(result)
    assert "dangling_comment_ref" in _text(result)


def test_ticket_create_allows_a_scoped_comment_ref():
    result = _ticket_create(
        _client(SCOPED_COMMENT_HTML), SCOPED_COMMENT_SOURCE
    )
    assert not result.is_error, _text(result)


def test_batch_create_refuses_a_bare_comment_ref_per_item():
    client = _client()

    def render(content):
        if "comment:5:ticket:1" in content:
            return SCOPED_COMMENT_HTML
        return DANGLING_COMMENT_HTML

    client.wiki_to_html.side_effect = render

    with patch(
        "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
    ) as run_sync:
        run_sync.return_value = 7
        result = asyncio.run(
            _handle_batch_create(
                client,
                {
                    "tickets": [
                        {
                            "summary": "scoped",
                            "description": SCOPED_COMMENT_SOURCE,
                        },
                        {
                            "summary": "bare",
                            "description": DANGLING_COMMENT_SOURCE,
                        },
                    ]
                },
            )
        )

    text = _text(result)
    assert "1/2 succeeded, 1 failed" in text
    assert "dangling_comment_ref" in text


_TWO_PRIOR_COMMENTS_CHANGELOG = [
    ["2026-09-01 00:00:00", "alice", "comment", "1", "hi"],
    ["2026-09-02 00:00:00", "alice", "comment", "2", "hi"],
]


def test_dangling_comment_ref_wired_into_ticket_update():
    """The plumbing: gate_or_refuse(ticket_id=...) fetches the
    changelog and derives known_comment_numbers itself -- a handler
    only has to pass the ticket_id it already has in scope.

    `get_ticket_changelog` is set directly on the client, not patched
    via `run_sync` the way `ticket_write.py`'s OWN RPC calls are below
    -- the changelog fetch happens inside `write_gate.py`, through
    *its* `run_sync` import, which a patch scoped to
    `ticket_write.run_sync` does not touch (a separate name bound to
    the same real function). Real `run_sync` runs a MagicMock-returning
    callable in a thread just fine, the same way `_client()`'s
    `wiki_to_html` already relies on elsewhere in this file.
    """
    client = _client(DANGLING_COMMENT_HTML)
    client.get_ticket_changelog = MagicMock(
        return_value=_TWO_PRIOR_COMMENTS_CHANGELOG
    )
    with patch(
        "trac_mcp_server.mcp.tools.ticket_write.run_sync"
    ) as run_sync:
        run_sync.return_value = None
        result = asyncio.run(
            _handle_ticket_update(
                client,
                {"ticket_id": 1, "comment": DANGLING_COMMENT_SOURCE},
            )
        )
        run_sync.assert_not_called()  # refused before update_ticket

    assert result.is_error, _text(result)
    assert "dangling_comment_ref" in _text(result)


class TestKnownCommentNumbersParsing:
    """Trac /trac_mcp_server #131. A threaded row's oldvalue is
    ``"2.5"`` -- comment 5, a reply to 2 -- and Trac's ``comment:5``
    link names it by the last part. Such a row used to be skipped, so a
    ``comment:5`` link to it read as dead and ``max_cnum`` was short."""

    @staticmethod
    def _known(rows):
        from trac_mcp_server.mcp.tools.write_gate import (
            known_comment_numbers,
        )

        client = MagicMock()
        client.get_ticket_changelog = MagicMock(return_value=rows)
        return asyncio.run(known_comment_numbers(client, 1))

    def test_flat_rows(self):
        rows = [
            ["t", "a", "comment", "1", "one", 1],
            ["t", "a", "comment", "2", "two", 1],
        ]
        assert self._known(rows) == frozenset({1, 2, 3})

    def test_threaded_row_is_known_under_its_own_number(self):
        rows = [
            ["t", "a", "comment", "1", "one", 1],
            ["t", "a", "comment", "2", "two", 1],
            ["t", "a", "comment", "2.5", "reply", 1],
        ]
        assert self._known(rows) == frozenset({1, 2, 5, 6})

    def test_description_reply_row_is_known_under_its_own_number(self):
        """Trac #207. A reply to the description is "description.2":
        comment 2, so a comment:2 link is live. Unparsed it was a gap
        (2 is below max, so not the max+1 allowance)."""
        rows = [
            ["t", "a", "comment", "1", "one", 1],
            ["t", "a", "comment", "description.2", "reply", 1],
            ["t", "a", "comment", "3", "three", 1],
        ]
        assert self._known(rows) == frozenset({1, 2, 3, 4})

    def test_threaded_row_feeds_the_next_number(self):
        rows = [["t", "a", "comment", "1.7", "reply", 1]]
        assert self._known(rows) == frozenset({7, 8})

    def test_threaded_row_without_a_body_only_raises_the_next_number(
        self,
    ):
        rows = [["t", "a", "comment", "2.5", "", 1]]
        assert self._known(rows) == frozenset({6})

    def test_attachment_pseudo_row_with_none_oldvalue_is_skipped(self):
        rows = [
            ["t", "a", "attachment", None, "f.txt", 1],
            ["t", "a", "comment", None, "x", 1],
            ["t", "a", "comment", "3", "three", 1],
        ]
        assert self._known(rows) == frozenset({3, 4})

    def test_non_numeric_oldvalue_is_skipped(self):
        rows = [
            ["t", "a", "comment", "abc", "x", 1],
            ["t", "a", "comment", "\u00b2", "x", 1],
            ["t", "a", "comment", "1.2.3", "x", 1],
            ["t", "a", "comment", "4", "four", 1],
        ]
        assert self._known(rows) == frozenset({4, 5})


def test_dangling_comment_ref_counts_the_comment_being_written():
    """A comment that references its OWN prospective number is not a
    defect -- "counting the comment being written" is the ticket's own
    phrasing. Two prior comment-field entries means the next one this
    write creates will be number 3."""
    client = _client("<p>\nSee comment:3 for context.\n</p>\n")
    client.get_ticket_changelog = MagicMock(
        return_value=_TWO_PRIOR_COMMENTS_CHANGELOG
    )
    with patch(
        "trac_mcp_server.mcp.tools.ticket_write.run_sync"
    ) as run_sync:
        run_sync.return_value = None
        result = asyncio.run(
            _handle_ticket_update(
                client,
                {
                    "ticket_id": 1,
                    "comment": "See comment:3 for context.",
                },
            )
        )
    assert not result.is_error, _text(result)


# ---------------------------------------------------------------------
# The wiring. One refusal and one allow per write path -- the half that
# proves the gate is actually connected to each handler.
# ---------------------------------------------------------------------


def _wiki_create(client, content):
    with patch(
        "trac_mcp_server.mcp.tools.wiki_write.run_sync"
    ) as run_sync:
        run_sync.side_effect = [
            xmlrpc.client.Fault(404, "Page not found"),
            {"name": "P", "version": 1},
        ]
        return asyncio.run(
            _handle_wiki_create(
                client, {"page_name": "P", "content": content}
            )
        )


def _wiki_update(client, content):
    with patch(
        "trac_mcp_server.mcp.tools.wiki_write.run_sync"
    ) as run_sync:
        run_sync.return_value = {"name": "P", "version": 2}
        return asyncio.run(
            _handle_wiki_update(
                client,
                {"page_name": "P", "content": content, "version": 1},
            )
        )


def _ticket_create(client, description):
    with patch(
        "trac_mcp_server.mcp.tools.ticket_write.run_sync"
    ) as run_sync:
        run_sync.return_value = 42
        return asyncio.run(
            _handle_ticket_create(
                client, {"summary": "S", "description": description}
            )
        )


def _ticket_update_comment(client, comment):
    with patch(
        "trac_mcp_server.mcp.tools.ticket_write.run_sync"
    ) as run_sync:
        run_sync.return_value = None
        return asyncio.run(
            _handle_ticket_update(
                client, {"ticket_id": 1, "comment": comment}
            )
        )


def _ticket_update_description(client, description):
    with patch(
        "trac_mcp_server.mcp.tools.ticket_write.run_sync"
    ) as run_sync:
        run_sync.return_value = None
        return asyncio.run(
            _handle_ticket_update(
                client, {"ticket_id": 1, "description": description}
            )
        )


def _ticket_comment_edit(client, comment):
    # Ticket #104: _handle_edit makes three run_sync calls in order when
    # nothing refuses -- get_ticket (the base_ts precondition, which since
    # ticket #291 lives in preconditions.py with its own run_sync),
    # get_ticket_comment_history (the previous-text snippet), then
    # edit_ticket_comment. A refused call stops after the first.
    with (
        patch(
            "trac_mcp_server.mcp.tools.preconditions.run_sync"
        ) as precondition_run_sync,
        patch(
            "trac_mcp_server.mcp.tools.ticket_comment.run_sync"
        ) as run_sync,
    ):
        precondition_run_sync.return_value = [
            1,
            "created",
            "modified",
            {"_ts": "100"},
        ]
        run_sync.side_effect = [[], True]
        return asyncio.run(
            _handle_comment_edit(
                client,
                {
                    "ticket_id": 1,
                    "cnum": 1,
                    "comment": comment,
                    "base_ts": "100",
                },
            )
        )


def _ticket_comment_reply(client, comment):
    with patch(
        "trac_mcp_server.mcp.tools.ticket_comment.run_sync"
    ) as run_sync:
        run_sync.return_value = 2
        return asyncio.run(
            _handle_comment_reply(
                client, {"ticket_id": 1, "cnum": 1, "comment": comment}
            )
        )


def _milestone_create(client, description):
    with patch(
        "trac_mcp_server.mcp.tools.milestone.run_sync"
    ) as run_sync:
        run_sync.return_value = None
        return asyncio.run(
            _handle_milestone_create(
                client,
                {
                    "name": "M",
                    "attributes": {"description": description},
                },
            )
        )


def _milestone_update(client, description):
    with patch(
        "trac_mcp_server.mcp.tools.milestone.run_sync"
    ) as run_sync:
        run_sync.return_value = None
        return asyncio.run(
            _handle_milestone_update(
                client,
                {
                    "name": "M",
                    "attributes": {"description": description},
                },
            )
        )


def _wiki_file_push(client, content):
    # get_wiki_page_info (the page exists, so this is an update), then
    # put_wiki_page. format="tracwiki" so the bytes checked are the
    # bytes given -- conversion is not what is under test here.
    with patch(
        "trac_mcp_server.mcp.tools.wiki_file.run_sync"
    ) as run_sync:
        run_sync.side_effect = [
            {"name": "P", "version": 1},
            {"name": "P", "version": 2},
        ]
        return asyncio.run(
            _handle_wiki_file_push(
                client,
                {
                    "page_name": "P",
                    "content": content,
                    "format": "tracwiki",
                },
            )
        )


WRITE_PATHS = [
    ("wiki_create", _wiki_create),
    ("wiki_update", _wiki_update),
    ("ticket_create", _ticket_create),
    ("ticket_update.comment", _ticket_update_comment),
    ("ticket_update.description", _ticket_update_description),
    # Ticket #87. A milestone description is TracWiki on the same
    # substrate as the five above, and was outside #64's enumerated
    # write paths -- deliberately, but that left it the one gap in an
    # otherwise blocking gate.
    ("milestone_create", _milestone_create),
    ("milestone_update", _milestone_update),
    # Ticket #104. editComment/replyToComment are tracrpc_comment RPCs
    # with no check of their own, and were the one write surface left
    # outside #64's gate after #87 closed the milestone gap.
    ("ticket_comment_edit", _ticket_comment_edit),
    ("ticket_comment_reply", _ticket_comment_reply),
    # Ticket #153 named it among the paths that must report a disabled
    # gate; it was gated by #64 but had no row here.
    ("wiki_file_push", _wiki_file_push),
]


@pytest.mark.parametrize("name,call", WRITE_PATHS)
def test_every_write_path_refuses_a_broken_link(name, call):
    """The seeded defect, watched refusing on each path in turn.

    Parametrised rather than written once against a helper, because
    what is being tested is precisely that each HANDLER calls the gate
    -- a shared helper test would pass with the wiring missing from
    every one of them.
    """
    result = call(_client(BROKEN_HTML), BROKEN_SOURCE)
    assert result.is_error, f"{name} did not refuse"
    assert "missing_local_target" in _text(result)


@pytest.mark.parametrize("name,call", WRITE_PATHS)
def test_every_write_path_allows_correct_content(name, call):
    """The other half. A gate that refuses everything passes the test
    above and is useless; this is what says the refusal was about the
    content."""
    result = call(_client(CLEAN_HTML), CLEAN_SOURCE)
    assert not result.is_error, _text(result)


# ---------------------------------------------------------------------
# Ticket #153: a disabled gate says so on every write.
# ---------------------------------------------------------------------


def _gate_off_client(html=BROKEN_HTML):
    client = _client(html)
    client.config.write_gate = False
    return client


@pytest.mark.parametrize("name,call", WRITE_PATHS)
def test_153_every_write_path_says_so_when_the_gate_is_off(name, call):
    """With TRAC_WRITE_GATE=0 left set, a broken link sailed through
    the shared daemon with a response identical to a checked clean
    write. Now the write still lands -- the switch keeps doing what
    ticket #64 ruling 5 asked -- but the response carries the OFF line.

    The seed is the BROKEN source, so a pass here cannot be the gate
    quietly running and finding nothing: this content refuses with the
    gate on (`test_every_write_path_refuses_a_broken_link`)."""
    client = _gate_off_client()
    result = call(client, BROKEN_SOURCE)
    assert not result.is_error, f"{name}: {_text(result)}"
    assert GATE_OFF_LINE in _text(result), f"{name} did not say so"
    client.wiki_to_html.assert_not_called()


@pytest.mark.parametrize("name,call", WRITE_PATHS)
def test_153_no_off_line_when_the_gate_is_on(name, call):
    """The other half: a line printed regardless of the switch would
    pass the test above and report nothing."""
    result = call(_client(CLEAN_HTML), CLEAN_SOURCE)
    assert not result.is_error, _text(result)
    assert GATE_OFF_LINE not in _text(result)
    assert "write gate is OFF" not in _text(result)


def test_153_wiki_file_push_carries_the_off_line_in_structured_content():
    """Claude Code shows structuredContent in preference to the text
    block, so the line must ride in the dict too."""
    result = _wiki_file_push(_gate_off_client(), BROKEN_SOURCE)
    assert not result.is_error, _text(result)
    assert GATE_OFF_LINE in result.structured_content["gate_notes"]


def test_153_wiki_file_push_gate_notes_hold_no_off_line_when_on():
    result = _wiki_file_push(_client(CLEAN_HTML), CLEAN_SOURCE)
    assert not result.is_error, _text(result)
    assert GATE_OFF_LINE not in result.structured_content["gate_notes"]


def test_153_a_write_with_no_text_still_says_so():
    """A field-only ticket_update carries nothing to check, but the
    line reports the daemon, not this write's content: the cheapest
    write is as good a place as any to notice the switch."""
    client = _gate_off_client()
    with patch(
        "trac_mcp_server.mcp.tools.ticket_write.run_sync"
    ) as run_sync:
        run_sync.return_value = None
        result = asyncio.run(
            _handle_ticket_update(
                client, {"ticket_id": 1, "priority": "major"}
            )
        )
    assert not result.is_error, _text(result)
    assert GATE_OFF_LINE in _text(result)


def _lookups_then(client, default):
    """A stand-in for the batch tools' `run_sync_limited`: the gate's
    own read lookups (changelog, attachment lists) run for real against
    the mock client, which they now go through that runner for (ticket
    #271); every other call -- the write itself -- returns `default`."""
    lookups = (
        client.get_ticket_changelog,
        client.list_ticket_attachments,
        client.list_wiki_attachments,
    )

    def run(fn, *args, **kwargs):
        if fn in lookups:
            return fn(*args, **kwargs)
        return default

    return run


def _batch_create(client, description):
    with patch(
        "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
    ) as run_sync:
        run_sync.return_value = 7
        return asyncio.run(
            _handle_batch_create(
                client,
                {
                    "tickets": [
                        {"summary": "a", "description": description},
                        {"summary": "b", "description": description},
                    ]
                },
            )
        )


def _batch_update(client, comment):
    with patch(
        "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
    ) as run_sync:
        run_sync.side_effect = _lookups_then(client, None)
        return asyncio.run(
            _handle_batch_update(
                client,
                {
                    "updates": [
                        {"ticket_id": 1, "comment": comment},
                        {"ticket_id": 2, "comment": comment},
                    ]
                },
            )
        )


BATCH_PATHS = [
    ("ticket_batch_create", _batch_create),
    ("ticket_batch_update", _batch_update),
]


@pytest.mark.parametrize("name,call", BATCH_PATHS)
def test_153_batch_tools_say_so_once_per_call(name, call):
    """The batch tools gate per item through gate_item, never through
    gate_or_refuse, so they append the line themselves -- once, since
    it describes the daemon rather than any one item."""
    client = _gate_off_client()
    result = call(client, BROKEN_SOURCE)
    text = _text(result)
    assert "2/2 succeeded" in text, text
    assert text.count(GATE_OFF_LINE) == 1, text
    # Claude Code shows structuredContent in preference to the text.
    assert result.structured_content["gate_notes"] == [GATE_OFF_LINE]
    client.wiki_to_html.assert_not_called()


@pytest.mark.parametrize("name,call", BATCH_PATHS)
def test_153_batch_tools_say_nothing_when_the_gate_is_on(name, call):
    result = call(_client(CLEAN_HTML), CLEAN_SOURCE)
    text = _text(result)
    assert "2/2 succeeded" in text, text
    assert GATE_OFF_LINE not in text
    assert GATE_OFF_LINE not in result.structured_content["gate_notes"]
    assert result.structured_content["gate_notes"] == []


def test_reply_to_does_not_charge_the_author_for_the_quoted_comment():
    """A reply quotes an earlier comment verbatim. Refusing the reply
    because that OLDER comment carries a broken link would charge an
    author for text they did not write and did not choose to keep -- a
    quoted comment is not theirs to edit.

    So the gate checks the author's own comment, not the assembled
    body. The quoted text here is broken; the reply is not.
    """
    client = _client(CLEAN_HTML)
    with patch(
        "trac_mcp_server.mcp.tools.ticket_write.run_sync"
    ) as run_sync:
        run_sync.side_effect = [
            # get_ticket_changelog: one earlier comment, with the
            # dead link in it.
            [
                (
                    "ts",
                    "alice",
                    "comment",
                    "1",
                    BROKEN_SOURCE,
                    1,
                )
            ],
            None,
        ]
        result = asyncio.run(
            _handle_ticket_update(
                client,
                {
                    "ticket_id": 1,
                    "comment": CLEAN_SOURCE,
                    "reply_to": 1,
                },
            )
        )
    assert not result.is_error, _text(result)


# ---------------------------------------------------------------------
# The batch tools: per item, not per call.
# ---------------------------------------------------------------------


def test_batch_create_refuses_one_item_and_writes_the_rest():
    """Ticket #64's coverage note: a batch is not all-or-nothing today,
    and one broken link must not refuse nineteen good tickets. The
    refused item is reported in that item's own error field, which is
    how these tools already report per-item failure."""
    client = _client()

    def render(content):
        return BROKEN_HTML if "NoSuchPage" in content else CLEAN_HTML

    client.wiki_to_html.side_effect = render

    with patch(
        "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
    ) as run_sync:
        run_sync.return_value = 7
        result = asyncio.run(
            _handle_batch_create(
                client,
                {
                    "tickets": [
                        {
                            "summary": "good",
                            "description": CLEAN_SOURCE,
                        },
                        {
                            "summary": "bad",
                            "description": BROKEN_SOURCE,
                        },
                    ]
                },
            )
        )

    text = _text(result)
    assert "1/2 succeeded, 1 failed" in text
    assert "missing_local_target" in text


def test_batch_update_refuses_one_item_and_writes_the_rest():
    client = _client()

    def render(content):
        return BROKEN_HTML if "NoSuchPage" in content else CLEAN_HTML

    client.wiki_to_html.side_effect = render

    with patch(
        "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
    ) as run_sync:
        run_sync.side_effect = _lookups_then(client, None)
        result = asyncio.run(
            _handle_batch_update(
                client,
                {
                    "updates": [
                        {"ticket_id": 1, "comment": CLEAN_SOURCE},
                        {"ticket_id": 2, "comment": BROKEN_SOURCE},
                    ]
                },
            )
        )

    text = _text(result)
    assert "1/2 succeeded, 1 failed" in text
    assert "missing_local_target" in text


def _batch_update_attachment_text(client):
    with patch(
        "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
    ) as run_sync:
        run_sync.side_effect = _lookups_then(client, None)
        result = asyncio.run(
            _handle_batch_update(
                client,
                {
                    "updates": [
                        {"ticket_id": 1, "comment": ATTACHMENT_SOURCE},
                        {"ticket_id": 2, "comment": ATTACHMENT_SOURCE},
                    ]
                },
            )
        )
    return _text(result)


def test_113_batch_update_checks_each_tickets_own_attachments():
    client = _client(ATTACHMENT_HTML)
    held = {1: [("x.jpg", "d", 1, 0, "u")], 2: []}
    client.list_ticket_attachments.side_effect = lambda tid: held[tid]
    text = _batch_update_attachment_text(client)
    assert "1/2 succeeded, 1 failed" in text
    assert "missing_local_target" in text


def test_113_batch_update_keeps_its_strictness_when_the_list_raises():
    client = _client(ATTACHMENT_HTML)
    client.list_ticket_attachments.side_effect = RuntimeError("boom")
    assert "0/2 succeeded, 2 failed" in _batch_update_attachment_text(
        client
    )


# ---------------------------------------------------------------------
# Ticket #271. The batch tools used to read only `outcome.refused` off
# each item's check, so a written item lost the UNCHECKED note and the
# advisory findings that the single-ticket tools return, and a batch
# comment never ran `dangling_comment_ref` (no comment numbers were
# fetched). Both now gate through `gate_item`.
# ---------------------------------------------------------------------


def _create_items(client, descriptions, **extra):
    """Batch-create one ticket per description. Summaries are the item
    index, and the created ids are 100 + index so a note can be tied to
    its item. Returns ``(result, expected_ids)``."""
    with patch(
        "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
    ) as run_sync:
        run_sync.side_effect = lambda fn, summary, *a, **k: (
            100 + int(summary)
        )
        result = asyncio.run(
            _handle_batch_create(
                client,
                {
                    "tickets": [
                        {"summary": str(i), "description": d}
                        for i, d in enumerate(descriptions)
                    ],
                    **extra,
                },
            )
        )
    return result, [100 + i for i in range(len(descriptions))]


def _update_items(client, comments, **extra):
    """Batch-update tickets 1..n, one comment each. Returns
    ``(result, expected_ids)``."""
    with patch(
        "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
    ) as run_sync:
        run_sync.side_effect = _lookups_then(client, None)
        result = asyncio.run(
            _handle_batch_update(
                client,
                {
                    "updates": [
                        {"ticket_id": i + 1, "comment": c}
                        for i, c in enumerate(comments)
                    ],
                    **extra,
                },
            )
        )
    return result, [i + 1 for i in range(len(comments))]


BATCH_ITEM_PATHS = [
    ("ticket_batch_create", _create_items),
    ("ticket_batch_update", _update_items),
]

UNCONFIGURED_PREFIX_HTML = "<p>\nSee nosuchprefix:#12 here.\n</p>\n"
UNCONFIGURED_PREFIX_SOURCE = "See nosuchprefix:#12 here."


def _lines_under(text, item_line_prefix):
    """The indented lines directly beneath the item line that starts
    with ``item_line_prefix``."""
    lines = text.split("\n")
    start = next(
        i
        for i, ln in enumerate(lines)
        if ln.startswith(item_line_prefix)
    )
    under = []
    for ln in lines[start + 1 :]:
        if not ln.startswith("    "):
            break
        under.append(ln)
    return under


def test_271_batch_update_refuses_a_dangling_comment_ref_per_item():
    """`_update_one` passed no `known_comment_numbers`, so a bare
    `comment:N` in a batch comment was never checked. The refused item
    is reported in `failed` with the gate's text and its sibling is
    still written (the shape of the create-side row above)."""
    client = _client()
    client.get_ticket_changelog = MagicMock(
        return_value=_TWO_PRIOR_COMMENTS_CHANGELOG
    )

    def render(content):
        if "comment:99" in content:
            return DANGLING_COMMENT_HTML
        return CLEAN_HTML

    client.wiki_to_html.side_effect = render

    result, _ = _update_items(
        client, [DANGLING_COMMENT_SOURCE, CLEAN_SOURCE]
    )

    text = _text(result)
    assert "1/2 succeeded, 1 failed" in text, text
    assert "dangling_comment_ref" in text
    sc = result.structured_content
    assert [f["id"] for f in sc["failed"]] == [1]
    assert "dangling_comment_ref" in sc["failed"][0]["error"]
    assert sc["updated"] == [2]


def test_271_batch_update_allows_a_ref_to_an_existing_comment():
    """The other half: `comment:2` names a comment ticket 1 holds, so
    fetching the numbers must not refuse it."""
    client = _client("<p>\nSee comment:2 for context.\n</p>\n")
    client.get_ticket_changelog = MagicMock(
        return_value=_TWO_PRIOR_COMMENTS_CHANGELOG
    )

    result, _ = _update_items(
        client, ["See comment:2 for context."] * 2
    )

    assert "2/2 succeeded" in _text(result), _text(result)
    assert result.structured_content["failed"] == []
    client.get_ticket_changelog.assert_called()


@pytest.mark.parametrize("name,call", BATCH_ITEM_PATHS)
def test_271_batch_item_says_unchecked_when_the_render_fails(
    name, call
):
    client = _client()
    client.wiki_to_html.side_effect = xmlrpc.client.Fault(1, "boom")

    result, ids = call(client, [BROKEN_SOURCE, BROKEN_SOURCE])

    text = _text(result)
    assert "2/2 succeeded" in text, text
    sc = result.structured_content
    assert [n["id"] for n in sc["item_notes"]] == ids
    for entry, item_id in zip(sc["item_notes"], ids, strict=True):
        assert len(entry["notes"]) == 1
        assert "UNCHECKED" in entry["notes"][0]
        assert (
            "Re-check it with ticket_render_check." in entry["notes"][0]
        )
        under = _lines_under(text, f"  - #{item_id}")
        assert under == [f"    {entry['notes'][0]}"], text


@pytest.mark.parametrize("name,call", BATCH_ITEM_PATHS)
def test_271_batch_item_reports_an_advisory_finding(name, call):
    """Only the second item carries the advisory input, so the note is
    attached to it alone, in result order."""
    client = _client()

    def render(content):
        if "nosuchprefix" in content:
            return UNCONFIGURED_PREFIX_HTML
        return CLEAN_HTML

    client.wiki_to_html.side_effect = render

    result, ids = call(
        client, [CLEAN_SOURCE, UNCONFIGURED_PREFIX_SOURCE]
    )

    text = _text(result)
    assert "2/2 succeeded" in text, text
    sc = result.structured_content
    assert [n["id"] for n in sc["item_notes"]] == [ids[1]]
    (note,) = sc["item_notes"][0]["notes"]
    assert note.startswith("- [warning] unconfigured_intertrac_prefix:")
    assert _lines_under(text, f"  - #{ids[1]}") == [f"    {note}"]
    assert _lines_under(text, f"  - #{ids[0]}") == []


@pytest.mark.parametrize("name,call", BATCH_ITEM_PATHS)
def test_271_batch_item_notes_empty_when_the_gate_is_off(name, call):
    """With the gate off the per-call GATE_OFF_LINE (gate_notes) says
    so once; no item carries a note of its own."""
    client = _gate_off_client()

    result, _ = call(client, [BROKEN_SOURCE, BROKEN_SOURCE])

    sc = result.structured_content
    assert sc["item_notes"] == []
    assert sc["gate_notes"] == [GATE_OFF_LINE]
    assert _text(result).count(GATE_OFF_LINE) == 1
    client.wiki_to_html.assert_not_called()


@pytest.mark.parametrize("name,call", BATCH_ITEM_PATHS)
def test_271_batch_item_notes_empty_when_there_is_nothing_to_report(
    name, call
):
    result, _ = call(_client(CLEAN_HTML), [CLEAN_SOURCE, CLEAN_SOURCE])

    assert "2/2 succeeded" in _text(result)
    assert result.structured_content["item_notes"] == []


def test_271_gate_item_gate_off_returns_no_lines_and_no_refusal():
    """`gate_or_refuse` owns the gate-off line; `gate_item` stays
    silent so a batch can append GATE_OFF_LINE once per call."""
    from trac_mcp_server.mcp.tools.write_gate import gate_item

    client = _gate_off_client()
    item = asyncio.run(
        gate_item(
            client,
            {"comment": BROKEN_SOURCE},
            {},
            recheck_with="ticket_render_check",
            ticket_id=1,
        )
    )
    assert item.refusal is None
    assert not item.refused
    assert item.refusal_text == ""
    assert item.lines == []
    client.wiki_to_html.assert_not_called()


def _three_comment_changelog():
    return [
        ["2026-09-01 00:00:00", "alice", "comment", str(n), "hi"]
        for n in (1, 2, 3)
    ]


def _batch_update_on_one_ticket(client, items):
    """`items` is a list of (ticket_id, comment). One handler call."""
    with patch(
        "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
    ) as run_sync:
        run_sync.side_effect = _lookups_then(client, None)
        return asyncio.run(
            _handle_batch_update(
                client,
                {
                    "updates": [
                        {"ticket_id": t, "comment": c} for t, c in items
                    ]
                },
            )
        )


def test_271_batch_update_lookups_go_through_run_sync_limited():
    """The changelog fetch honours TRAC_MAX_PARALLEL_REQUESTS: a batch
    must not send one unbounded `ticket.changeLog` per item."""
    client = _client("<p>\nSee comment:2 for context.\n</p>\n")
    client.get_ticket_changelog = MagicMock(
        return_value=_TWO_PRIOR_COMMENTS_CHANGELOG
    )

    def limited(fn, *a, **k):
        if fn is client.get_ticket_changelog:
            return _TWO_PRIOR_COMMENTS_CHANGELOG
        return None

    with patch(
        "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
    ) as run_sync:
        run_sync.side_effect = limited
        result = asyncio.run(
            _handle_batch_update(
                client,
                {
                    "updates": [
                        {
                            "ticket_id": 1,
                            "comment": "See comment:2 for context.",
                        }
                    ]
                },
            )
        )

    assert "1/1 succeeded" in _text(result), _text(result)
    assert client.get_ticket_changelog in [
        c.args[0] for c in run_sync.call_args_list
    ]
    # Run through the limited runner, not directly in a thread.
    client.get_ticket_changelog.assert_not_called()


def test_271_batch_update_attachment_lookup_goes_through_run_sync_limited():
    client = _client(ATTACHMENT_HTML)
    client.list_ticket_attachments = MagicMock(
        return_value=[("x.jpg", "d", 1, 0, "u")]
    )

    def limited(fn, *a, **k):
        if fn is client.list_ticket_attachments:
            return [("x.jpg", "d", 1, 0, "u")]
        return None

    with patch(
        "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
    ) as run_sync:
        run_sync.side_effect = limited
        result = asyncio.run(
            _handle_batch_update(
                client,
                {
                    "updates": [
                        {"ticket_id": 1, "comment": ATTACHMENT_SOURCE}
                    ]
                },
            )
        )

    assert "1/1 succeeded" in _text(result), _text(result)
    client.list_ticket_attachments.assert_not_called()


def test_308_two_items_on_one_ticket_each_see_the_writes_before_them():
    """Items for one ticket run in order (ticket #308), so each reads the
    changelog after the previous write: on a ticket holding 3 comments,
    the second item may cite the first's comment:4, and the first may
    not cite the second's comment:5."""

    def run_batch(comments):
        client = _client()
        changelog = _three_comment_changelog()
        client.get_ticket_changelog = MagicMock(
            side_effect=lambda _tid: list(changelog)
        )
        client.wiki_to_html.side_effect = lambda content: (
            f"<p>\n{content}\n</p>\n"
        )
        lookups = _lookups_then(client, None)

        def run(fn, *args, **kwargs):
            if fn is client.update_ticket:
                changelog.append(
                    [
                        "2026-09-02 00:00:00",
                        "alice",
                        "comment",
                        str(len(changelog) + 1),
                        args[1],
                    ]
                )
            return lookups(fn, *args, **kwargs)

        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as run_sync:
            run_sync.side_effect = run
            return asyncio.run(
                _handle_batch_update(
                    client,
                    {
                        "updates": [
                            {"ticket_id": 5, "comment": c}
                            for c in comments
                        ]
                    },
                )
            )

    result = run_batch(["A", "See comment:4 for context."])
    assert "2/2 succeeded" in _text(result), _text(result)

    result = run_batch(["See comment:5 for context.", "B"])
    assert "1/2 succeeded" in _text(result), _text(result)
    assert "dangling_comment_ref" in _text(result)


def test_271_one_item_on_a_ticket_still_refuses_the_number_after_its_own():
    client = _client("<p>\nSee comment:5 for context.\n</p>\n")
    client.get_ticket_changelog = MagicMock(
        return_value=_three_comment_changelog()
    )

    result = _batch_update_on_one_ticket(
        client, [(5, "See comment:5 for context.")]
    )

    assert "0/1 succeeded" in _text(result), _text(result)
    assert "dangling_comment_ref" in _text(result)


def test_271_an_item_without_a_ticket_id_is_not_counted_as_a_write():
    client = _client("<p>\nSee comment:5 for context.\n</p>\n")
    client.get_ticket_changelog = MagicMock(
        return_value=_three_comment_changelog()
    )

    result = _batch_update_on_one_ticket(
        client, [(0, "A"), (5, "See comment:5 for context.")]
    )

    assert "dangling_comment_ref" in _text(result), _text(result)
    assert [f["id"] for f in result.structured_content["failed"]] == [
        0,
        5,
    ]


def test_271_known_comment_numbers_adds_exactly_the_next_number():
    from trac_mcp_server.mcp.tools.write_gate import (
        known_comment_numbers,
    )

    client = _client()
    client.get_ticket_changelog = MagicMock(
        return_value=_TWO_PRIOR_COMMENTS_CHANGELOG
    )
    assert asyncio.run(known_comment_numbers(client, 1)) == frozenset(
        {1, 2, 3}
    )


# ---------------------------------------------------------------------
# Live acceptance (ticket #64 section 8).
#
# Everything above runs against a captured render. That is the right
# default -- deterministic, and the fixture came from the real daemon --
# but it cannot see the one thing that matters most here: whether a
# refusal actually PREVENTS a write against real Trac, or merely
# returns an error while the bytes land anyway.
#
# Ticket #81 is this project's standing evidence that the offline half
# does not catch this class: two defects landed green through ci.sh in
# one session, one of them a live test asserting a false positive #79
# had already removed. A blocking write gate is exactly the change
# where that gap costs the most.
# ---------------------------------------------------------------------


@pytest.mark.live
class TestWriteGateLive:
    """The gate watched refusing and allowing a REAL write.

    Trac #159: each row gets its own per-run scratch page on
    `/trac_test`, created before the row and deleted after it. The
    shared scratch page (`TRAC_TEST_WIKI_PAGE`) raced with parallel
    runs three ways: a fixed body identical to the last write ("Page
    not modified"), a write between `get_wiki_page_info` and the
    update (`version_conflict`), and a write between the update and
    the read-back (equality failure). A nonce cured only the first.
    """

    @pytest.fixture
    def page(self):
        import uuid

        from tests.live_helpers import (
            TEST_INSTANCE,
            cleanup,
            trac_test_registry,
        )
        from trac_mcp_server.config_bootstrap import bootstrap_config
        from trac_mcp_server.core.client import TracClient

        config, _ = bootstrap_config()
        client = TracClient(
            trac_test_registry(config).resolve(TEST_INSTANCE)
        )
        name = f"Scratch/Ticket159WriteGate{uuid.uuid4().hex[:8]}"
        client.put_wiki_page(
            name, "Seed for the live gate row.\n", "seed"
        )
        try:
            yield client, name
        finally:
            cleanup(
                client.delete_wiki_page,
                name,
                what=f"wiki page {name}",
            )

    def test_a_broken_link_is_refused_and_the_page_is_unchanged(
        self, page
    ):
        """The half that matters: not just that an error came back, but
        that the store still holds what it held before. An error
        response over a completed write would be the worst of both."""
        from trac_mcp_server.mcp.tools.wiki_write import (
            _handle_update as handle_update,
        )

        client, page = page
        info = client.get_wiki_page_info(page)
        before = client.get_wiki_page(page)

        result = asyncio.run(
            handle_update(
                client,
                {
                    "page_name": page,
                    "content": (
                        "Seeded for the write gate's live row.\n\n"
                        + BROKEN_SOURCE
                    ),
                    "version": info["version"],
                },
            )
        )

        assert result.is_error, _text(result)
        assert "missing_local_target" in _text(result)
        assert "NoSuchPageHereAtAll" in _text(result)
        assert client.get_wiki_page(page) == before, (
            "the gate returned an error but the write still landed"
        )

    def test_correct_content_is_allowed_through_to_the_store(
        self, page
    ):
        """The other half. Asserted by reading the page back, because
        a success response is not evidence that anything was stored --
        the same distinction `Rules/testing/VerificationIsAHandoff`
        draws."""
        from trac_mcp_server.mcp.tools.wiki_write import (
            _handle_update as handle_update,
        )

        client, page = page
        info = client.get_wiki_page_info(page)
        body = (
            "Seeded for the write gate's live row. This body is clean: "
            "it links to trac_mcp_server:#64 and nothing else.\n"
        )

        result = asyncio.run(
            handle_update(
                client,
                {
                    "page_name": page,
                    "content": body,
                    "version": info["version"],
                },
            )
        )

        assert not result.is_error, _text(result)
        assert client.get_wiki_page(page) == body


# ---------------------------------------------------------------------
# Ticket #87: the milestone half, live.
#
# On `/trac_test` rather than the project's own instance, because these
# rows CREATE and DELETE a real milestone and there is no scratch
# milestone to reset the way #84 seeded a scratch wiki page. That
# instance exists for exactly this and carries standing authorisation
# (auto_pm `Reference/trac/TestingInstance`); cleaning up after is still
# expected, so every row does.
#
# Measured here before these tests were written, and the reason the
# ticket asked rather than assumed: Trac renders a milestone description
# through the wiki formatter and marks a dead local target
# `class="missing wiki"` -- the SAME classes `wiki_to_html` hands the
# gate. So what the gate refuses is what a reader of the milestone page
# would actually have seen.
# ---------------------------------------------------------------------


@pytest.mark.live
class TestMilestoneWriteGateLive:
    """The gate watched refusing and allowing a REAL milestone write."""

    # Trac #173: the name is per-run (set by `_scratch`), so two
    # overlapping live runs cannot create, update or delete one
    # another's milestone.
    NAME = None

    @staticmethod
    def _live():
        from tests.live_helpers import TEST_INSTANCE, trac_test_registry
        from trac_mcp_server.config_bootstrap import bootstrap_config
        from trac_mcp_server.core.client import TracClient

        config, _ = bootstrap_config()
        return TracClient(
            trac_test_registry(config).resolve(TEST_INSTANCE)
        )

    @pytest.fixture(autouse=True)
    def _scratch(self):
        """Give each row its own milestone name and delete it after.

        The name carries a per-run suffix, so it cannot pre-exist and
        there is no delete-before: an interrupted earlier run left a
        different name behind and cannot make
        `test_a_broken_link_is_refused_and_no_milestone_is_created`
        pass for the wrong reason.
        """
        import uuid

        self.NAME = f"Ticket87WriteGateLive{uuid.uuid4().hex[:8]}"
        client = self._live()
        try:
            yield
        finally:
            left = self._remove(client)
        # A body failure is reported on its own by the test phase;
        # this only adds a leftover the delete could not remove.
        if left is not None:
            pytest.fail(
                f"milestone {self.NAME} left behind on /trac_test: "
                f"{left!r}"
            )

    def _remove(self, client):
        """Delete the row's milestone; the error when it is still
        there afterwards, else ``None``."""
        try:
            client.delete_milestone(self.NAME)
            return None
        except Exception as exc:
            delete_error = exc
        # Absent is the desired state (a refused create makes none), so
        # a failed delete only counts when the milestone is readable.
        try:
            client.get_milestone(self.NAME)
        except xmlrpc.client.Fault:
            return None
        except Exception as exc:
            return exc
        return delete_error

    def test_a_broken_link_is_refused_and_no_milestone_is_created(self):
        """Not just that an error came back, but that the store did not
        gain a milestone anyway -- the case an offline test cannot see,
        and the one #64's live row exists for."""
        from trac_mcp_server.mcp.tools.milestone import (
            _handle_create as handle_create,
        )

        client = self._live()

        result = asyncio.run(
            handle_create(
                client,
                {
                    "name": self.NAME,
                    "attributes": {"description": BROKEN_SOURCE},
                },
            )
        )

        assert result.is_error, _text(result)
        assert "missing_local_target" in _text(result)
        assert self.NAME not in client.get_all_milestones(), (
            "the gate returned an error but the milestone was created"
        )

    def test_correct_content_is_allowed_through_to_the_store(self):
        """The other half: a gate that refuses everything passes the
        row above and is useless. Asserted by reading the description
        back, not from the success response."""
        from trac_mcp_server.mcp.tools.milestone import (
            _handle_create as handle_create,
        )

        client = self._live()
        # Deliberately link-free. An earlier draft of this row said it
        # "links to trac_mcp_server:#87 and nothing else" and the gate
        # refused it -- correctly: the `trac_mcp_server` InterTrac
        # prefix is not configured on /trac_test, so that renders as a
        # bare ticket link resolved against /trac_test, where 87 does
        # not exist. The allow row has to be clean ON THE INSTANCE IT
        # WRITES TO, which is not the instance this ticket lives on.
        body = (
            "Seeded for the ticket 87 live gate row. Nothing to "
            "link to.\n"
        )

        result = asyncio.run(
            handle_create(
                client,
                {
                    "name": self.NAME,
                    "attributes": {"description": body},
                },
            )
        )

        assert not result.is_error, _text(result)
        stored = client.get_milestone(self.NAME)
        assert stored["description"] == body

    def test_a_refused_update_leaves_the_old_description_intact(self):
        """The update path's own half of the "error returned but the
        bytes landed" question. Distinct from the create row: a create
        that half-lands leaves a milestone that was not there before,
        an update that half-lands destroys one that was."""
        from trac_mcp_server.mcp.tools.milestone import (
            _handle_update as handle_update,
        )

        client = self._live()
        original = (
            "Seeded for the ticket 87 live gate row. Original body.\n"
        )
        client.create_milestone(self.NAME, {"description": original})

        result = asyncio.run(
            handle_update(
                client,
                {
                    "name": self.NAME,
                    "attributes": {"description": BROKEN_SOURCE},
                },
            )
        )

        assert result.is_error, _text(result)
        assert "missing_local_target" in _text(result)
        assert (
            client.get_milestone(self.NAME)["description"] == original
        ), "the gate returned an error but the update still landed"


# ---------------------------------------------------------------------
# Ticket #104: the comment-edit/reply half, live, plus the base_ts
# precondition that has no offline equivalent -- it depends on Trac's
# own change-tracking, which a mocked client cannot reproduce.
#
# On /trac_test, not this project's own instance, because these rows
# create and delete a real ticket (Reference/trac/TestingInstance).
# ---------------------------------------------------------------------


@pytest.mark.live
class TestTicketCommentWriteGateLive:
    """The gate and the base_ts precondition, watched against a REAL
    ticket and a REAL comment."""

    @staticmethod
    def _live():
        from tests.live_helpers import TEST_INSTANCE, trac_test_registry
        from trac_mcp_server.config_bootstrap import bootstrap_config
        from trac_mcp_server.core.client import TracClient

        config, _ = bootstrap_config()
        return TracClient(
            trac_test_registry(config).resolve(TEST_INSTANCE)
        )

    @pytest.fixture
    def ticket(self):
        """A scratch ticket with one comment, deleted after the row."""
        from tests.live_helpers import cleanup

        client = self._live()
        ticket_id = client.create_ticket(
            "Ticket104WriteGateLive",
            "Seeded for the ticket 104 live gate rows.",
        )
        client.update_ticket(ticket_id, "the original comment")
        try:
            yield client, ticket_id
        finally:
            cleanup(
                client.delete_ticket,
                ticket_id,
                what=f"ticket #{ticket_id}",
            )

    @staticmethod
    def _base_ts(client, ticket_id):
        current = client.get_ticket(ticket_id)
        return current[3]["_ts"]

    def test_a_broken_link_edit_is_refused_and_the_comment_is_intact(
        self, ticket
    ):
        from trac_mcp_server.mcp.tools.ticket_comment import (
            _handle_edit as handle_edit,
        )

        client, ticket_id = ticket
        base_ts = self._base_ts(client, ticket_id)

        result = asyncio.run(
            handle_edit(
                client,
                {
                    "ticket_id": ticket_id,
                    "cnum": 1,
                    "comment": BROKEN_SOURCE,
                    "base_ts": base_ts,
                },
            )
        )

        assert result.is_error, _text(result)
        assert "missing_local_target" in _text(result)
        history = client.get_ticket_comment_history(ticket_id, 1)
        assert history[-1][3] == "the original comment", (
            "the gate returned an error but the edit still landed"
        )

    def test_a_clean_edit_is_allowed_through_to_the_store(self, ticket):
        from trac_mcp_server.mcp.tools.ticket_comment import (
            _handle_edit as handle_edit,
        )

        client, ticket_id = ticket
        base_ts = self._base_ts(client, ticket_id)
        body = "Seeded for the ticket 104 live gate row. Corrected."

        result = asyncio.run(
            handle_edit(
                client,
                {
                    "ticket_id": ticket_id,
                    "cnum": 1,
                    "comment": body,
                    "base_ts": base_ts,
                },
            )
        )

        assert not result.is_error, _text(result)
        history = client.get_ticket_comment_history(ticket_id, 1)
        assert history[-1][3] == body

    def test_a_stale_base_ts_is_refused_and_the_comment_is_intact(
        self, ticket
    ):
        """The incident's actual shape: a base_ts read before the
        ticket changed underneath must not still authorize an edit
        afterward -- whether that change was a genuine race or, as in
        #104, evidence this was never the ticket the caller meant to
        target."""
        from trac_mcp_server.mcp.tools.ticket_comment import (
            _handle_edit as handle_edit,
        )

        client, ticket_id = ticket
        stale_base_ts = self._base_ts(client, ticket_id)
        client.update_ticket(ticket_id, "an unrelated second comment")

        result = asyncio.run(
            handle_edit(
                client,
                {
                    "ticket_id": ticket_id,
                    "cnum": 1,
                    "comment": "an edit riding a stale base_ts",
                    "base_ts": stale_base_ts,
                },
            )
        )

        assert result.is_error, _text(result)
        assert "version_conflict" in _text(result)
        history = client.get_ticket_comment_history(ticket_id, 1)
        assert history[-1][3] == "the original comment", (
            "the gate returned an error but the edit still landed"
        )

    def test_a_broken_link_reply_is_refused_and_posts_no_comment(
        self, ticket
    ):
        from trac_mcp_server.mcp.tools.ticket_comment import (
            _handle_reply as handle_reply,
        )

        client, ticket_id = ticket
        before = client.get_ticket_changelog(ticket_id)

        result = asyncio.run(
            handle_reply(
                client,
                {
                    "ticket_id": ticket_id,
                    "cnum": 1,
                    "comment": BROKEN_SOURCE,
                },
            )
        )

        assert result.is_error, _text(result)
        assert "missing_local_target" in _text(result)
        assert client.get_ticket_changelog(ticket_id) == before, (
            "the gate returned an error but a reply was still posted"
        )

    def test_a_clean_reply_is_allowed_through_to_the_store(
        self, ticket
    ):
        from trac_mcp_server.mcp.tools.ticket_comment import (
            _handle_reply as handle_reply,
        )

        client, ticket_id = ticket
        body = "Seeded for the ticket 104 live gate row. A clean reply."

        result = asyncio.run(
            handle_reply(
                client,
                {"ticket_id": ticket_id, "cnum": 1, "comment": body},
            )
        )

        assert not result.is_error, _text(result)
        # Trac numbers the reply after the seeded first comment; read
        # it back rather than parse the number out of the message.
        history = client.get_ticket_comment_history(ticket_id, 2)
        assert history and history[-1][3] == body, _text(result)

    def test_dangling_comment_ref_is_refused_and_the_comment_is_intact(
        self, ticket
    ):
        """Ticket #105's fourth check, on the same scratch ticket #104's
        fixture already seeds -- one comment posted, so `comment:99`
        does not exist. (Not `comment:2`: this write's own comment
        WOULD become number 2, which is the "counts the comment being
        written" case this check must NOT refuse -- covered by its own
        offline test instead.)"""
        client, ticket_id = ticket
        base_ts = self._base_ts(client, ticket_id)

        from trac_mcp_server.mcp.tools.ticket_write import (
            _handle_update as handle_update,
        )

        result = asyncio.run(
            handle_update(
                client,
                {
                    "ticket_id": ticket_id,
                    "comment": "See comment:99 for context.",
                    "base_ts": base_ts,
                },
            )
        )

        assert result.is_error, _text(result)
        assert "dangling_comment_ref" in _text(result)
        history = client.get_ticket_comment_history(ticket_id, 1)
        assert history[-1][3] == "the original comment", (
            "the gate returned an error but the write still landed"
        )

    def test_comment_scoped_to_another_ticket_is_allowed(self, ticket):
        """Ticket #108's live allow row. The seeded ticket becomes the
        TARGET, given comments 1-3; a second, fresh ticket is the one
        written, so `comment:3` does not exist on it, and its own next
        comment number is 2, not 3. Before #108 this description update
        was refused with `dangling_comment_ref` alone, while Trac
        resolved the link to comment 3 of the target."""
        from tests.live_helpers import cleanup
        from trac_mcp_server.mcp.tools.ticket_write import (
            _handle_update as handle_update,
        )

        client, target_id = ticket
        client.update_ticket(target_id, "the second comment")
        client.update_ticket(target_id, "the third comment")
        writer_id = client.create_ticket(
            "Ticket108WriteGateLive",
            "Seeded for the ticket 108 live gate row.",
        )
        try:
            body = (
                "Seeded for the ticket 108 live gate row. See "
                f"comment:3:ticket:{target_id} for context."
            )
            result = asyncio.run(
                handle_update(
                    client,
                    {
                        "ticket_id": writer_id,
                        "description": body,
                        "base_ts": self._base_ts(client, writer_id),
                    },
                )
            )

            assert not result.is_error, _text(result)
            assert (
                client.get_ticket(writer_id)[3]["description"] == body
            )
        finally:
            cleanup(
                client.delete_ticket,
                writer_id,
                what=f"ticket #{writer_id}",
            )

    def test_a_reply_to_the_description_is_comment_two(self, ticket):
        """Ticket #207, live. A comment made in the web UI as a reply
        to the DESCRIPTION is stored with oldvalue "description.N",
        which the parser read as no number at all: ticket_get listed
        ``number: null``, ``reply_to=N`` answered not_found, and a
        ``comment:N`` link in a description write was refused as
        dangling once a later comment existed. The fixture's seeded
        comment is 1; the web-form reply is 2 and a plain comment 3
        follows it, so 2 is a gap unless the parser knows the row."""
        from tests.live_helpers import post_description_reply
        from trac_mcp_server.mcp.tools.ticket_read import (
            _handle_get as handle_get,
        )
        from trac_mcp_server.mcp.tools.ticket_write import (
            _handle_update as handle_update,
        )

        client, ticket_id = ticket
        reply_text = "Seeded for the ticket 207 live row. On the text."
        number = post_description_reply(ticket_id, reply_text)
        assert number == 2
        client.update_ticket(ticket_id, "a plain third comment")

        row = [
            e
            for e in client.get_ticket_changelog(ticket_id)
            if e[2] == "comment" and e[4] == reply_text
        ]
        assert len(row) == 1
        assert str(row[0][3]).startswith("description."), row[0]

        got = asyncio.run(handle_get(client, {"ticket_id": ticket_id}))
        assert not got.is_error, _text(got)
        by_body = {
            c["body"]: c for c in got.structured_content["comments"]
        }
        listed = by_body[reply_text]
        assert listed["number"] == "2"
        assert listed["in_reply_to"] == "description"
        assert by_body["a plain third comment"]["number"] == "3"

        written = asyncio.run(
            handle_update(
                client,
                {
                    "ticket_id": ticket_id,
                    "description": (
                        "Seeded for the ticket 207 live row. See "
                        "comment:2 for context."
                    ),
                    "base_ts": self._base_ts(client, ticket_id),
                },
            )
        )
        assert not written.is_error, _text(written)
        assert "link_check_failed" not in _text(written)
        assert "dangling_comment_ref" not in _text(written)

        replied = asyncio.run(
            handle_update(
                client,
                {
                    "ticket_id": ticket_id,
                    "comment": "Seeded for the ticket 207 live row.",
                    "reply_to": 2,
                    "base_ts": self._base_ts(client, ticket_id),
                },
            )
        )
        assert not replied.is_error, _text(replied)
        quoted = [
            e[4]
            for e in client.get_ticket_changelog(ticket_id)
            if e[2] == "comment"
            and (e[4] or "").startswith("Replying to [comment:2 ")
        ]
        assert len(quoted) == 1
        assert f"> {reply_text}" in quoted[0]

    def test_ticket_create_with_a_bare_comment_ref_is_refused(self):
        """Ticket #108's second half, live: a new ticket has no
        comments, so `ticket_create` now refuses a bare `comment:N`
        rather than letting in a description no update can re-save."""
        from trac_mcp_server.mcp.tools.ticket_write import (
            _handle_create as handle_create,
        )

        client = self._live()
        result = asyncio.run(
            handle_create(
                client,
                {
                    "summary": "Ticket108WriteGateLive",
                    "description": (
                        "Seeded for the ticket 108 live gate row. See "
                        "comment:3 for context."
                    ),
                },
            )
        )

        if not result.is_error:
            # Don't leave the wrongly-created ticket behind.
            created = re.search(r"#(\d+)", _text(result))
            if created:
                client.delete_ticket(int(created.group(1)))
        assert result.is_error, _text(result)
        assert "dangling_comment_ref" in _text(result)


# ---------------------------------------------------------------------
# Ticket #105's other three checks, live: no ticket needed, so these
# reset a scratch WIKI page on /trac_test instead (the #64 pattern),
# and reuse the fake ticket number 99999 the fixtures above capture
# rather than depending on real ticket numbers existing on that host.
# ---------------------------------------------------------------------


@pytest.mark.live
class TestTicket105ChecksLive:
    # Trac #173: the page name is per-run (set by the `page` fixture),
    # so two overlapping live runs cannot write the same page.
    PAGE = None

    @staticmethod
    def _live():
        from tests.live_helpers import TEST_INSTANCE, trac_test_registry
        from trac_mcp_server.config_bootstrap import bootstrap_config
        from trac_mcp_server.core.client import TracClient

        config, _ = bootstrap_config()
        return TracClient(
            trac_test_registry(config).resolve(TEST_INSTANCE)
        )

    @pytest.fixture
    def page(self):
        import uuid

        client = self._live()
        self.PAGE = f"Scratch/Ticket105WriteGate{uuid.uuid4().hex[:8]}"
        client.put_wiki_page(self.PAGE, "seed", "seed")
        cleanup_error = None
        try:
            yield client
        finally:
            try:
                client.delete_wiki_page(self.PAGE)
            except Exception as exc:
                cleanup_error = exc
        # A body failure is reported on its own by the test phase;
        # this only adds the leftover.
        if cleanup_error is not None:
            pytest.fail(
                f"page {self.PAGE} left behind on /trac_test: "
                f"{cleanup_error!r}"
            )

    def test_pr_number_as_ticket_is_refused_and_the_page_is_unchanged(
        self, page
    ):
        from trac_mcp_server.mcp.tools.wiki_write import (
            _handle_update as handle_update,
        )

        client = page
        info = client.get_wiki_page_info(self.PAGE)
        before = client.get_wiki_page(self.PAGE)

        result = asyncio.run(
            handle_update(
                client,
                {
                    "page_name": self.PAGE,
                    "content": (
                        "Seeded for the ticket 105 live gate row. "
                        "See PR #99999 for context."
                    ),
                    "version": info["version"],
                },
            )
        )

        assert result.is_error, _text(result)
        assert "pr_number_as_ticket" in _text(result)
        assert client.get_wiki_page(self.PAGE) == before

    def test_pr_written_as_a_plain_number_is_allowed(self, page):
        from trac_mcp_server.mcp.tools.wiki_write import (
            _handle_update as handle_update,
        )

        client = page
        info = client.get_wiki_page_info(self.PAGE)
        body = (
            "Seeded for the ticket 105 live gate row. See PR 99999 "
            "for context."
        )

        result = asyncio.run(
            handle_update(
                client,
                {
                    "page_name": self.PAGE,
                    "content": body,
                    "version": info["version"],
                },
            )
        )

        assert not result.is_error, _text(result)
        assert client.get_wiki_page(self.PAGE) == body

    def test_bare_ref_shadows_prefixed_is_refused_and_page_unchanged(
        self, page
    ):
        from trac_mcp_server.mcp.tools.wiki_write import (
            _handle_update as handle_update,
        )

        client = page
        info = client.get_wiki_page_info(self.PAGE)
        before = client.get_wiki_page(self.PAGE)

        result = asyncio.run(
            handle_update(
                client,
                {
                    "page_name": self.PAGE,
                    "content": (
                        "Seeded for the ticket 105 live gate row. See "
                        "bcs:#99999 and also #99999 in this paragraph."
                    ),
                    "version": info["version"],
                },
            )
        )

        assert result.is_error, _text(result)
        assert "bare_ref_shadows_prefixed" in _text(result)
        assert client.get_wiki_page(self.PAGE) == before

    def test_self_prefix_now_resolves_with_no_false_positive(
        self, page
    ):
        """Ticket #105's `self_intertrac_prefix` cannot be seeded
        failing live any more -- the operator has since added
        self-entries to `[intertrac]` (auto_pm:#155), so
        `trac_test:#N` written ON /trac_test now resolves like any
        other configured InterTrac reference. This is the regression
        row that matters instead: neither `self_intertrac_prefix` nor
        `unconfigured_intertrac_prefix` may fire on it. The failing
        case is covered offline instead, with hand-built HTML matching
        the shape this host produced before that change -- see
        `SELF_PREFIX_HTML`.

        A REAL ticket, not #99999: the write-time gate always live-
        probes a cross-instance target (ticket #64 ruling 3), and a
        self-dispatch to a ticket that doesn't exist correctly refuses
        on `missing_cross_instance_target` -- a different, already-
        correct check, not a false positive this row is about.
        """
        from trac_mcp_server.mcp.tools.wiki_write import (
            _handle_update as handle_update,
        )

        client = page
        ticket_id = client.create_ticket(
            "Ticket105SelfPrefixLive", "Seeded for the ticket 105 row."
        )
        try:
            info = client.get_wiki_page_info(self.PAGE)
            body = (
                f"Seeded for the ticket 105 live gate row. "
                f"See trac_test:#{ticket_id} here."
            )

            result = asyncio.run(
                handle_update(
                    client,
                    {
                        "page_name": self.PAGE,
                        "content": body,
                        "version": info["version"],
                    },
                )
            )

            assert not result.is_error, _text(result)
            assert client.get_wiki_page(self.PAGE) == body
        finally:
            client.delete_ticket(ticket_id)


# ---------------------------------------------------------------------
# Ticket #113. The pre-write render has no page/ticket context, so every
# `attachment:` form renders `missing attachment` there. The gate asks
# the target for its attachment list and clears the bare forms it holds.
# ---------------------------------------------------------------------

ATTACHMENT_HTML = (
    '<p>\nSee <a class="missing attachment">label</a> here.\n</p>\n'
)
ATTACHMENT_SOURCE = "See [attachment:x.jpg label] here."


def _gate(client, source=ATTACHMENT_SOURCE, **kwargs):
    return asyncio.run(
        gate_or_refuse(
            client,
            {"content": source},
            {},
            recheck_with="wiki_render_check",
            **kwargs,
        )
    )


def test_113_gate_allows_a_bare_attachment_the_page_holds():
    client = _client(ATTACHMENT_HTML)
    client.list_wiki_attachments.return_value = ["Page/x.jpg"]
    refusal, _ = _gate(client, wiki_page="Page")
    assert refusal is None
    client.list_wiki_attachments.assert_called_once_with("Page")


def test_113_gate_strips_the_exact_page_prefix_for_slashed_pages():
    client = _client(ATTACHMENT_HTML)
    client.list_wiki_attachments.return_value = ["A/B/x.jpg"]
    refusal, _ = _gate(client, wiki_page="A/B")
    assert refusal is None
    # A file of a different page must not count.
    client.list_wiki_attachments.return_value = ["A/x.jpg"]
    refusal, _ = _gate(client, wiki_page="A/B")
    assert refusal is not None


def test_113_gate_refuses_when_the_page_has_no_attachments():
    client = _client(ATTACHMENT_HTML)
    client.list_wiki_attachments.return_value = []
    refusal, _ = _gate(client, wiki_page="Page")
    assert refusal is not None
    assert "link_check_failed" in _text(refusal) or (
        "missing_local_target" in _text(refusal)
    )


def test_113_gate_keeps_its_strictness_when_the_list_call_raises():
    client = _client(ATTACHMENT_HTML)
    client.list_wiki_attachments.side_effect = RuntimeError("boom")
    refusal, _ = _gate(client, wiki_page="Page")
    assert refusal is not None


def test_113_gate_keeps_its_strictness_for_a_page_not_yet_created():
    client = _client(ATTACHMENT_HTML)
    client.list_wiki_attachments.side_effect = xmlrpc.client.Fault(
        1, "page does not exist"
    )
    refusal, _ = _gate(client, wiki_page="Page")
    assert refusal is not None


def test_113_gate_allows_a_bare_attachment_the_ticket_holds():
    client = _client(ATTACHMENT_HTML)
    client.list_ticket_attachments.return_value = [
        ("x.jpg", "d", 1, 0, "u")
    ]
    refusal, _ = _gate(client, ticket_id=7)
    assert refusal is None
    client.list_ticket_attachments.assert_called_once_with(7)


def test_113_gate_refuses_when_the_ticket_has_no_attachments():
    client = _client(ATTACHMENT_HTML)
    client.list_ticket_attachments.return_value = []
    refusal, _ = _gate(client, ticket_id=7)
    assert refusal is not None


def test_113_gate_keeps_its_strictness_when_the_ticket_list_raises():
    client = _client(ATTACHMENT_HTML)
    client.list_ticket_attachments.side_effect = RuntimeError("boom")
    refusal, _ = _gate(client, ticket_id=7)
    assert refusal is not None


def test_113_a_new_ticket_has_no_attachments_and_is_not_asked():
    client = _client(ATTACHMENT_HTML)
    refusal, _ = _gate(client, new_ticket=True)
    assert refusal is not None
    client.list_ticket_attachments.assert_not_called()


def test_113_no_target_means_no_lookup_and_no_downgrade():
    client = _client(ATTACHMENT_HTML)
    refusal, _ = _gate(client)
    assert refusal is not None
    client.list_wiki_attachments.assert_not_called()
    client.list_ticket_attachments.assert_not_called()


def test_113_no_attachment_text_means_no_lookup():
    client = _client(BROKEN_HTML)
    refusal, _ = _gate(client, BROKEN_SOURCE, wiki_page="Page")
    assert refusal is not None
    client.list_wiki_attachments.assert_not_called()


def test_113_wiki_update_passes_the_page_being_written():
    client = _client(ATTACHMENT_HTML)
    client.list_wiki_attachments.return_value = ["Page/x.jpg"]
    client.put_wiki_page.return_value = {"version": 2}
    result = asyncio.run(
        _handle_wiki_update(
            client,
            {
                "page_name": "Page",
                "content": ATTACHMENT_SOURCE,
                "version": 1,
            },
        )
    )
    client.list_wiki_attachments.assert_called_once_with("Page")
    assert not result.is_error, _text(result)


def test_113_wiki_create_has_no_attachments_yet():
    client = _client(ATTACHMENT_HTML)
    client.get_wiki_page_info.side_effect = xmlrpc.client.Fault(
        1, "does not exist"
    )
    result = asyncio.run(
        _handle_wiki_create(
            client,
            {"page_name": "Page", "content": ATTACHMENT_SOURCE},
        )
    )
    assert result.is_error
    client.put_wiki_page.assert_not_called()


def test_113_a_failed_attachment_lookup_is_logged(caplog):
    client = _client(ATTACHMENT_HTML)
    client.list_wiki_attachments.side_effect = RuntimeError("boom")
    with caplog.at_level(
        "WARNING", logger="trac_mcp_server.mcp.tools.write_gate"
    ):
        refusal, _ = _gate(client, wiki_page="Page")
    assert refusal is not None
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "attachment lookup failed for" in m
        and "Page" in m
        and "RuntimeError: boom" in m
        for m in messages
    ), messages
