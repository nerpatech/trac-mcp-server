"""Table-driven acceptance suite for ``preview.checks`` (ticket #56).

All 19 rows from ticket #56 comment 1, run against rendered-HTML fixtures
captured from the live daemon's ``wiki.wikiToHtml`` (``tests/fixtures/
convert_preview/``, `manifest.json` records the exact input for each --
see `Rules/testing/RealSubstrateNotMocks`: unit tests stay deterministic
without laundering the format, and a separate live-marked test in
``test_mcp/tools/test_convert_preview.py`` re-renders against the real
server so the fixtures can't silently drift from what Trac emits).

Two things the suite implies but a per-row pass/fail doesn't spell out,
per `Rules/testing/SeededDefectFirst`:

- The silent/warning **balance** is asserted, not just the individual
  rows -- a checker that warns about everything passes every "must warn"
  row and fails every "must stay silent" one on a single green run only
  if both halves are actually checked.
- The seeded defect (row 1's pre-fix TracWiki) is watched red at the
  pre-fix commit and green at the fix -- this file can only assert the
  post-fix (green) state; the historical (red) state is recorded as a
  comment for a human/agent to reproduce against `85d9595` if ever in
  doubt.
"""

import json
from pathlib import Path

import pytest

from trac_mcp_server.preview.checks import (
    _PREFIX_REALM_RE,
    _is_autolink_page_name,
    build_warnings,
)
from trac_mcp_server.preview.facts import extract_facts
from trac_mcp_server.preview.verify import build_verify_warnings

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "convert_preview"
MANIFEST = json.loads((FIXTURES_DIR / "manifest.json").read_text())

# Suite 1 (rows 1-9): the escape-regression pass from ticket #44 -- every
# row here MUST stay silent. Suite 2 (rows 11-13): the three defects that
# motivated this ticket, caught only by a manual round trip -- MUST warn.
# Suite 3 (rows 14, 16): live-state warnings that don't need a server
# round-trip to classify -- MUST warn. (Row 15 needs the live probe and is
# covered separately, in test_mcp/tools/test_convert_preview.py's live
# test -- it renders identically to row 1 without one.)
#
# Suite 4 (rows 17-21, ticket #57): the realm-form counterpart to row 16.
# Row 10 moves here from the silent half -- it is the reason #57 exists:
# `zzznotaprefix:wiki:SomePageName` was measured silent against the
# deployed build (no anchor, no warning), which is the defect. Rows 17-18
# repeat the same measured-silent-on-deployed-build defect for the
# `ticket` and `report` realms. Rows 19-21 are the must-stay-silent
# guardrails from the ticket: `TODO:fix:Later` and `note:see:Below` have
# a colon-shaped middle segment that isn't a real Trac realm, and
# `http://host:port/path` renders its own anchor so the no-anchor gate
# never fires. (`Note: SomeCamelWord` -- prose with a space after the
# colon, so the realm regex can't match at all -- is already covered by
# row08_prose_after_colon; no separate row needed for that shape.)
#
# Suite 5 (rows 22-35, ticket #57 comment 4 -- the reopen): the title
# fallback added alongside the realm-form fix suppressed a token whenever
# ITS SUFFIX APPEARED IN ANY ANCHOR TITLE ANYWHERE IN THE DOCUMENT, with
# no association between the token and that anchor -- a document-global
# substring match, not a scoped one. Rows 27/28/29 are the seeded
# defects: each pairs a typo'd prefix with a correctly-configured
# reference to the SAME (27/28) or a superstring (29) target elsewhere in
# the document, which silenced the typo on the deployed build. Row 30 is
# the same defect in the bracketed-label shape (the fallback's own
# reason to exist, row 3). Rows 22/23/26 (single occurrence) and
# rows 24/25 (paired with a DIFFERENT target, so the bug never had a
# chance to fire) are regression guards -- confirmed already correct
# pre-fix, must stay correct post-fix. Row 31 is the fourth defect found
# while reproducing the reopen: a realm-form link closing a sentence
# captures the trailing period in the token, so a *correctly configured*
# link false-positives as unconfigured -- the false-positive counterpart
# to rows 27/28/29's false negative. Rows 32-35 cover the second,
# lower-severity finding: TRACLINK_SCHEMES (18 realms, shared with
# is_link_target/code-span checks) is too wide for this check on its
# own -- ordinary English words like `diff`, `search`, `comment`,
# `export` false-positive on plausible prose (`svn:diff:123`,
# `see:search:Results`, `ref:comment:3`, `build:export:Artifacts`); the
# narrowed, check-local `_INTERTRAC_REALMS` excludes them. `log` stays
# in the narrowed list per go-ahead, so `git:log:HEAD`-shaped prose is
# accepted as a residual false positive rather than added as a row.
#
# Suite 6 (rows 36-48, ticket #57 comment 6/7/8): round 2's fix bounded a
# token by trimming a punctuation character class off it -- comment 6
# showed that class can never be complete (backtick, hyphen, `>` all
# trail a CONFIGURED link's true boundary and aren't in it), and comment
# 8 found the replacement mechanism (`_prefix_boundary_match`/
# `_code_span_contains`, keyed on Trac's OWN rendered text/title/code-span
# content instead of a guessed class) still had a direction bug for code
# spans and missed the label-less bracket shape (`[token]`, no space
# before `]`) for both forms. Rows 36/37 are the two reported trailing-
# character defects (hyphen, `>`); row 42 is the must-stay-silent
# regression they were checked against (`/`, which Trac itself includes
# in the target). Rows 38/39 are comment 8's code-span direction-bug
# regression guards -- a code span containing MORE than the token (prose
# around it) must stay silent, which a naive prefix check on the whole
# span would have broken. Row 46 is the ticket-form counterpart,
# unaffected either way (its `\b` boundary never swallows trailing
# characters) but covered here since nothing exercised a ticket ref
# inside a code span before. Rows 40/41 are the no-label-bracket defect
# comment 8 found live for both forms -- Trac renders the bare resolved
# suffix as the anchor text when a bracket carries no custom label, which
# neither round 1 nor round 2's bracket handling recognized. Rows 43-45
# round out comment 6/7's punctuation-plus-typo regression coverage
# specifically for realm-form (43, 45) and ticket-form (44), largely
# redundant with rows 22-30 but exercising `)` and a realm-form `.`
# together, which those rows didn't. Row 47 (bold-wrapped) and row 48
# (a same-label bracketed pair) are handled as standalone tests below,
# not table rows -- row 47 also legitimately trips
# `tracwiki_markup_in_markdown`, and row 48 documents a known, accepted
# residual rather than an assertion that it now passes; see
# `_check_unconfigured_intertrac_prefix`'s docstring.
#
# Suite 7 (rows 49-62, tickets #58 and #59): the two opposite-sign
# defects the seeded-defect pass on #55 found in this module, landed
# together because they touch `_PREFIX_TICKET_RE` from opposite
# directions and a shared suite is the only way one run sees both signs.
# Rows 49/50 plus the MOVE of row46 out of the silent half are #58's
# false negative -- a backticked `prefix:#N` short link, the shape
# `Rules/trac/HashNumberAutoLinks` names first, which the realm-anchored
# `_CODE_SPAN_LINK_RE` could never match. Rows 51-53 are that widening's
# calibration pins (a bare backticked number and a metavariable
# placeholder both stay silent -- they fall out of `_PREFIX_TICKET_RE`
# for free, and are asserted so a later tuning pass can't quietly widen
# them; row 53 is the multiword-span guard rows 38/39 already pin for
# the realm form). Rows 54/55 are the opt-out pragma the widening ships
# with -- see their standalone tests. Rows 56-58 are #59's false
# positive: `unconfigured_intertrac_prefix` scanned inside fenced
# blocks, where Trac renders no anchor at all, so its "no anchor
# therefore unconfigured" inference is unsound and it called a
# CONFIGURED prefix unconfigured; row 58 is the must-keep-firing half.
# Rows 59-62 are #59 comment 1: trailing text Trac captures INTO the
# dispatcher target. Measured -- `.`, `,`, `)`, `;` are not captured
# (rows 59/60, correct today and must stay silent), while `'s` and
# `-ish` are (rows 61/62), producing a live-looking anchor onto a
# ticket that does not exist. Those two warned already, but as
# `unconfigured_intertrac_prefix` on a prefix that is configured -- a
# right-signal/wrong-diagnosis case, which is why they get their own
# code rather than a widened message.
#
# Suite 8 (rows 63-65, ticket #61): the third scoping gap in the same
# check, at the delimiter #59 did not reach. `_PREFIX_REALM_RE`'s
# trailing `\S+` did not stop at a backtick, so a token whose code span
# is followed immediately by non-whitespace ran PAST the closing
# backtick -- and `_code_span_contains` then compared a token longer
# than any span, found no containment, and called a CONFIGURED prefix
# unconfigured. Row 63 is the shape it was found in (a table cell, where
# the delimiter follows the backtick with no space); row 64 is the same
# defect with no table at all, pinning that the trigger is the adjacency
# and not the table. Both are warning rows rather than silent ones,
# because a backticked link reference legitimately trips
# `link_ref_in_code_span` (row 11's shape, widened by #58) -- the defect
# here is the SECOND code they carried, pinned by
# `test_code_span_boundary_is_not_reported_as_unconfigured` below, the
# same present-code/absent-code shape #59 comment 1's rows use. Row 65
# is the must-keep-firing half in the same position: an UNCONFIGURED
# prefix in a cell, not backticked, must still warn -- the fix corrects
# a token boundary, it does not widen suppression to un-backticked
# prose.
#
# Suite 9 (rows 66-71, ticket #65): `tracwiki_markup_in_markdown`'s own
# scoping, the last check in this module still using the ORIGINAL
# `_strip_code_fences`. Measured before planning, two of the ticket's
# three claims did not survive: a `{{{` inside a FENCED block was
# already silent (rows 56/57 are standing evidence), so the ticket's
# proposed seed could not fail. The two real defects are elsewhere.
# Rows 66/67 are the false positive that actually fires -- TracWiki
# markup inside an INLINE CODE SPAN, i.e. deliberate quoting that
# renders as literal text ON PURPOSE, which is the very outcome this
# check warns *will* happen; warning about it is self-defeating, and it
# is the shape that fired repeatedly while #62 was being written.
# Row 68 is symptom A: markup correct for its DECLARED format, which the
# check ignored entirely -- paired with row 69, byte-identical content
# and an identical render, differing only in the declared format, so the
# pair asserts that the declaration is what decides and nothing else.
# Row 70 is the opposite sign and the more dangerous one: a fence opened
# and closed on ONE line made `_strip_code_fences` read the whole rest of
# the document as fence interior, so genuine TracWiki bold after it was
# never seen at all. That is a false NEGATIVE, and it is the reason the
# swap to `blank_code_fences` is the right change even though the
# ticket's stated reason for it (a fenced-block false positive) does not
# reproduce -- see that function's docstring, which documents this exact
# divergence as its reason to exist. Row 71 is the over-blanking catcher:
# a quoted occurrence and a genuine one in the same document must warn
# EXACTLY once and name the genuine one, asserted on the evidence rather
# than the code, since blanking too much silences the real defect while
# leaving the row superficially green.
SILENT_ROWS = [
    "row01_intertrac_wiki",
    "row02_intertrac_wiki_bcs",
    "row03_bracket_intertrac",
    "row04_md_link_absolute",
    "row05_intertrac_index",
    "row06_intertrac_ticket",
    "row07_prose_camelcase",
    "row08_prose_after_colon",
    "row09_prose_after_time",
    "row19_prose_fix_colon",
    "row20_prose_see_colon",
    "row21_url_with_port",
    "row31_realm_trailing_period",
    "row32_prose_svn_diff",
    "row33_prose_see_search",
    "row34_prose_ref_comment",
    "row35_prose_build_export",
    "row36_realm_trailing_hyphen",
    "row37_realm_trailing_angle_bracket",
    "row38_code_span_multiword_prose",
    "row39_code_span_multiword_command",
    "row40_bracket_no_label_realm",
    "row41_bracket_no_label_ticket",
    "row42_realm_trailing_slash",
    "row51_code_span_bare_ticket_number",
    "row52_code_span_placeholder_ticket",
    "row53_code_span_multiword_ticket",
    "row56_fence_short_link",
    "row57_fence_realm_link",
    "row59_ticket_trailing_period",
    "row60_ticket_trailing_paren",
    "row66_code_span_tracwiki_block",
    "row67_code_span_tracwiki_table",
    "row68_declared_tracwiki_bold",
    # Suite 8 (rows 73-76, tickets #70 and #78). Row 73 is the fenced
    # token beside a real one: the fence renders no anchor, so nothing
    # may attribute the real reference's anchor to it. Rows 74-76 are
    # #78 -- an ORDINARY external link whose label happens to start
    # with a short link. Rows 74/75 warned before the fix (74 with a
    # possessive, 75 with nothing but a space after the token, which is
    # why #78 is "any multi-word label"); row 76 is the control whose
    # label is not token-shaped and was already silent, so the pair
    # proves the fix removed the false positive rather than the check.
    "row73_fence_plus_real_ticket_ref",
    "row74_external_label_possessive",
    "row75_external_label_multiword",
    "row76_external_label_plain",
    # Suite 9 (rows 79a-79h, ticket #79). Row 79d is the escaped-word
    # pin: `!TracClient` produces NO anchor at all (measured on the
    # deployed daemon), so it is a different silence from the rest of
    # this list -- there is nothing for the check to classify, and it
    # must not be counted as an incidental auto-link either.
    "row79d_escaped_camelcase",
    # Ticket #86. Silent here because this suite's default
    # `build_warnings` call carries no `local_intertrac_bases` --
    # exactly the "empty instance table" case the ticket's fix degrades
    # to. The row DOES contain the realm-less/slashed defect shape; see
    # `TestMissingIntertracRealm` below for it actually firing once a
    # local base is supplied, and for the upstream (trac.edgewall.org)
    # target staying silent even then.
    "row86_missing_intertrac_realm",
    # Ticket #148. Two resolved label-less bracketed realm links glued
    # by `]/[`; the typo'd control is asserted next to the #147 rows.
    "row148_glued_bracket_both_resolved",
    # Ticket #151. A bare `#3` that resolves to a real ticket. It was
    # the must-warn row for `bare_ticket_ref`, which fired on every
    # local ticket link; that code is gone, and every way a bare `#N`
    # can be wrong has its own code (`missing_local_target`,
    # `pr_number_as_ticket`, `bare_ref_shadows_prefixed`), each still
    # pinned by its own must-warn row or test. The ticket link itself
    # is still extracted with its title: see
    # `test_row14_bare_ticket_ref_is_silent_but_keeps_its_anchor`.
    "row14_bare_ticket_ref",
    # Ticket #163 silent controls: the same shapes as the seeded rows
    # with the suffix kept OUT of the link, each rendered live. They are
    # also the suggestions the new checks hand back, so a drift between
    # what is advised and what renders silent shows up here.
    "row163j_bare_ticket_possessive",
    "row163k_macro_wiki_possessive",
    "row163l_bracketed_intertrac_pair",
]

WARNING_ROWS = [
    ("row11_code_span_intertrac", "link_ref_in_code_span"),
    ("row12_tracwiki_table_in_md", "tracwiki_markup_in_markdown"),
    ("row13_hand_relative_url", "missing_local_target"),
    (
        "row16_unconfigured_prefix_ticket",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row10_unknown_prefix_wiki",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row17_unconfigured_prefix_ticket_realm",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row18_unconfigured_prefix_report_realm",
        "unconfigured_intertrac_prefix",
    ),
    ("row22_typo_ticket_alone", "unconfigured_intertrac_prefix"),
    ("row23_typo_realm_alone", "unconfigured_intertrac_prefix"),
    (
        "row24_typo_ticket_diff_target",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row25_typo_realm_diff_target",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row26_typo_ticket_short_alone",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row27_typo_ticket_same_target_twice",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row28_typo_realm_same_target_twice",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row29_typo_ticket_substring_target",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row30_bracketed_typo_and_good_pair",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row43_typo_realm_trailing_period",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row44_typo_ticket_trailing_period",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row45_typo_realm_parens",
        "unconfigured_intertrac_prefix",
    ),
    # Moved out of SILENT_ROWS by ticket #58 -- this row is the defect:
    # a backticked, CONFIGURED short link is a reference meant to be a
    # link, rendered inert. It was added by #57 as a code-span guard
    # for the neighbouring check and marked silent because that check
    # must stay silent on it; the question of whether the code-span
    # check itself should fire was never asked. Same shape as #57's own
    # move of row 10.
    ("row46_ticket_code_span", "link_ref_in_code_span"),
    ("row49_code_span_short_link_tms", "link_ref_in_code_span"),
    ("row50_code_span_short_link_bcs", "link_ref_in_code_span"),
    (
        "row58_fence_plus_unconfigured_prose",
        "unconfigured_intertrac_prefix",
    ),
    (
        "row61_ticket_possessive",
        "intertrac_target_captured_punctuation",
    ),
    (
        "row62_ticket_hyphen_suffix",
        "intertrac_target_captured_punctuation",
    ),
    ("row63_code_span_table_cell", "link_ref_in_code_span"),
    ("row64_code_span_adjacent_word", "link_ref_in_code_span"),
    (
        "row65_table_cell_unconfigured_realm",
        "unconfigured_intertrac_prefix",
    ),
    ("row69_declared_markdown_bold", "tracwiki_markup_in_markdown"),
    (
        "row70_same_line_fence_then_bold",
        "tracwiki_markup_in_markdown",
    ),
    ("row71_code_span_and_bare_bold", "tracwiki_markup_in_markdown"),
    # Suite 9 (ticket #79). Deliberately one-sided towards must-warn,
    # for the reason #68's recall gate names: this ticket NARROWS a
    # check, and narrowing is exactly where true positives leave
    # quietly. Rows 79b/79e/79f are the authored population that must
    # keep its `error`; rows 79a/79g/79h are the incidental population
    # that must still be REPORTED, only at advisory severity. The one
    # new silent row (79d) is a third thing again -- no anchor at all.
    ("row79b_authored_dead_link", "missing_local_target"),
    ("row79e_dead_link_with_label", "missing_local_target"),
    ("row79f_non_autolink_page_name", "missing_local_target"),
    ("row79a_bare_prose_camelcase", "incidental_wiki_autolink"),
    ("row79g_bare_short_name", "incidental_wiki_autolink"),
    ("row79h_autolink_shape_probe", "incidental_wiki_autolink"),
    # Suite 10 (ticket #163). Rows 163a-163d are the seeded defects:
    # a local short link whose target Trac extended with the text after
    # it (a-c, refused as `missing_local_target` with no fix before),
    # and a cross-instance `#N/#N` target nothing looked at (d). Rows
    # 163e-163i are the recall gate: the sibling that must keep its
    # code (e) and the shapes that must STAY `missing_local_target`
    # because the writer typed the whole target (f-i). The silent
    # controls (163j-163l) are in SILENT_ROWS.
    ("row163a_ticket_possessive_local", "local_target_captured_tail"),
    ("row163b_ticket_hyphen_local", "local_target_captured_tail"),
    ("row163c_wiki_possessive_local", "local_target_captured_tail"),
    (
        "row163d_intertrac_slash_tail",
        "intertrac_target_captured_punctuation",
    ),
    (
        "row163e_intertrac_dash_range",
        "intertrac_target_captured_punctuation",
    ),
    ("row163f_ticket_comment_fragment", "missing_local_target"),
    ("row163g_wiki_hyphen_page", "missing_local_target"),
    ("row163h_bracket_ticket_label", "missing_local_target"),
    ("row163i_bracket_wiki_possessive", "missing_local_target"),
]

# Seeded defect: row 1 rendered from ITS PRE-FIX TracWiki
# (`auto_pm:wiki:Rules/trac/!RenderVerify`, the escape ticket #44's fix at
# `2bf11d9`/`1ef59b3` removed). Rendered directly against the live daemon
# rather than re-derived from the (already-fixed) converter, so this
# fixture is immune to the converter itself changing.
SEEDED_DEFECT_ROW = ("row01_pre_fix", "escaped_link_target")


def _load(name: str):
    """Return (markdown_source, tracwiki, facts, source_format).

    ``source_format`` defaults to ``markdown`` -- the value every row
    predating ticket #65 was captured under, so adding the parameter
    left all of them byte-identical in behaviour. Only a row that
    deliberately declares TracWiki (row 68) sets it.
    """
    html = (FIXTURES_DIR / f"{name}.html").read_text()
    data = MANIFEST[name]
    tracwiki = data["tracwiki"]
    markdown_source = data["markdown_input"] or tracwiki
    source_format = data.get("source_format", "markdown")
    return markdown_source, tracwiki, extract_facts(html), source_format


@pytest.mark.parametrize("name", SILENT_ROWS)
def test_silent_rows_produce_no_warning(name):
    markdown_source, tracwiki, facts, source_format = _load(name)
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    codes = [
        w["code"]
        for w in warnings
        if w["code"] != "target_check_disabled"
    ]
    assert codes == [], f"{name} should be silent, got {codes}"


@pytest.mark.parametrize("name,expected_code", WARNING_ROWS)
def test_warning_rows_produce_expected_code(name, expected_code):
    markdown_source, tracwiki, facts, source_format = _load(name)
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    codes = [w["code"] for w in warnings]
    assert expected_code in codes, (
        f"{name} should warn {expected_code!r}, got {codes}"
    )


def test_row14_bare_ticket_ref_is_silent_but_keeps_its_anchor():
    """Ticket #151. A bare `#3` that resolves to a real ticket raises
    nothing -- no `bare_ticket_ref`, which no longer exists, and no
    other code either -- but the link is still extracted, with Trac's
    title for it. That anchor is what `render_check` builds its
    `links.ticket` entries and its `Ticket refs` line from, so losing
    it would lose the resolved summary along with the warning."""
    markdown_source, tracwiki, facts, source_format = _load(
        "row14_bare_ticket_ref"
    )
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    assert "bare_ticket_ref" not in [w["code"] for w in warnings]
    tickets = [
        a
        for a in facts.anchors
        if "ticket" in a.classes and "ext-link" not in a.classes
    ]
    assert [a.text for a in tickets] == ["#3"]
    assert tickets[0].title and tickets[0].title.startswith("#3: ")
    assert "missing" not in tickets[0].classes


# Ticket #147. A label-less bracketed realm link followed directly by
# `).` -- `([auto_pm:wiki:Page]).`, the shape #123 comment 1 tripped on.
# `_PREFIX_REALM_RE`'s `[^\s`]+` swallows `]).`, not just `]`, so the
# token no longer ENDS in `]` and the no-label branch (#57 comment 8)
# missed it. Both renders captured live on /trac_mcp_server
# (2026-11-04): the configured prefix renders an anchor, the typo'd
# `auto-pm` renders plain text. Both directions are asserted
# (`Rules/testing/RecallGateEveryTightening`), and the control's token
# must stop at the bracket, not carry `]).` into the message.
ROW147_RESOLVED = "row147_bracket_no_label_realm_close_paren"
ROW147_TYPO = "row147_typo_bracket_no_label_realm_close_paren"


def _prefix_warnings(name):
    markdown_source, tracwiki, facts, source_format = _load(name)
    return [
        w
        for w in build_warnings(
            markdown_source,
            tracwiki,
            facts,
            probes={},
            check_targets=False,
            source_format=source_format,
        )
        if w["code"] == "unconfigured_intertrac_prefix"
    ]


def test_row147_resolved_bracket_before_close_paren_is_silent():
    assert _prefix_warnings(ROW147_RESOLVED) == []


def test_row147_unconfigured_bracket_before_close_paren_still_warns():
    warnings = _prefix_warnings(ROW147_TYPO)
    assert [w["evidence"]["token"] for w in warnings] == [
        "auto-pm:wiki:Rules/testing/SeededDefectFirst"
    ]


# Ticket #148. Two label-less bracketed realm links glued together by
# `]/[`. `_PREFIX_REALM_RE`'s `[^\s`]+` ran past the first `]`, so
# `finditer` (which never overlaps matches) read both links as ONE
# token and the second was never checked on its own: a typo'd prefix
# there (`auto-pm`) rendered as plain text with no warning. Both renders
# captured live on /trac_mcp_server. The typo row is the seeded defect
# (`Rules/testing/SeededDefectFirst`): it fails without the fix.
ROW148_RESOLVED = "row148_glued_bracket_both_resolved"
ROW148_TYPO = "row148_glued_bracket_typo_second"


def test_row148_glued_brackets_both_resolved_are_silent():
    assert _prefix_warnings(ROW148_RESOLVED) == []


def test_row148_glued_bracket_typo_in_second_link_warns():
    warnings = _prefix_warnings(ROW148_TYPO)
    assert [w["evidence"]["token"] for w in warnings] == [
        "auto-pm:wiki:Rules/testing/RecallGateEveryTightening"
    ]


@pytest.mark.parametrize(
    "text,tokens",
    [
        # The ticket's table, row by row.
        (
            "[auto_pm:wiki:A]/[auto-pm:wiki:B]",
            ["auto_pm:wiki:A", "auto-pm:wiki:B"],
        ),
        (
            "[auto_pm:wiki:A] [auto-pm:wiki:B]",
            ["auto_pm:wiki:A", "auto-pm:wiki:B"],
        ),
        ("([auto_pm:wiki:X]).", ["auto_pm:wiki:X"]),
        ("[auto_pm:wiki:A label]", ["auto_pm:wiki:A"]),
        # Unbracketed: unchanged, still reads past `]`.
        (
            "see auto_pm:wiki:A]x and p:wiki:B).",
            ["auto_pm:wiki:A]x", "p:wiki:B)."],
        ),
        # An EMPTY bracketed target must not fall through to the
        # unbracketed alternative, which would swallow `]` and the
        # glued-on second link again.
        ("[auto_pm:wiki:]", ["auto_pm:wiki:"]),
        (
            "[auto_pm:wiki:]/[auto-pm:wiki:B]",
            ["auto_pm:wiki:", "auto-pm:wiki:B"],
        ),
        # ...while an empty target before a space still matches nothing.
        ("[auto_pm:wiki: label]", []),
    ],
)
def test_row148_realm_token_boundaries(text, tokens):
    assert [
        m.group(0) for m in _PREFIX_REALM_RE.finditer(text)
    ] == tokens


def test_seeded_defect_row1_pre_fix_warns_escaped_link_target():
    """Row 1's pre-fix TracWiki must trip `escaped_link_target`.

    Watch this test RED against `85d9595` (pre-fix) and GREEN at
    `1ef59b3`/HEAD (post-fix) -- `Rules/testing/SeededDefectFirst`.
    """
    name, expected_code = SEEDED_DEFECT_ROW
    markdown_source, tracwiki, facts, source_format = _load(name)
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    codes = [w["code"] for w in warnings]
    assert expected_code in codes


def test_row1_post_fix_does_not_warn_escaped_link_target():
    """The counterpart to the seeded-defect test: the CURRENT converter's
    row 1 output must NOT trip the same check the pre-fix fixture does --
    otherwise the check can't tell fixed from broken."""
    markdown_source, tracwiki, facts, source_format = _load(
        "row01_intertrac_wiki"
    )
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    codes = [w["code"] for w in warnings]
    assert "escaped_link_target" not in codes


def test_row11_code_span_does_not_also_warn_unconfigured_prefix():
    """A backticked, CONFIGURED InterTrac reference must trip only
    `link_ref_in_code_span`, never `unconfigured_intertrac_prefix` too --
    the defect ticket #57 comment 6 found live: the realm regex's greedy
    `\\S+` swallows the closing backtick, and the old trim class didn't
    include it, so the code-span suppression's substring check missed and
    a correctly-configured reference (`auto_pm`) got double-warned as if
    its prefix were unconfigured. The existing warning-rows test only
    ever checked `link_ref_in_code_span`'s presence, never this code's
    absence -- which is exactly how the defect shipped unnoticed."""
    markdown_source, tracwiki, facts, source_format = _load(
        "row11_code_span_intertrac"
    )
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    codes = [w["code"] for w in warnings]
    assert "unconfigured_intertrac_prefix" not in codes, codes


def test_bold_wrapped_realm_link_stays_silent_on_prefix_check():
    """`'''auto_pm:wiki:Index'''` legitimately trips
    `tracwiki_markup_in_markdown` (TracWiki bold syntax typed into a
    Markdown candidate) -- that's an existing, correct warning, so this
    row can't go in SILENT_ROWS (which requires full silence). What it
    must NOT also do is warn `unconfigured_intertrac_prefix`: the link is
    configured and Trac renders it correctly (wrapped in `<strong>`), and
    the apostrophes trailing the token are exactly the kind of
    non-word-character boundary `_prefix_boundary_match` is meant to
    tolerate."""
    markdown_source, tracwiki, facts, source_format = _load(
        "row47_bold_realm"
    )
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    codes = [w["code"] for w in warnings]
    assert "tracwiki_markup_in_markdown" in codes
    assert "unconfigured_intertrac_prefix" not in codes, codes


def test_same_label_bracket_pair_is_a_known_accepted_residual():
    """`[auto-pm:#87 see]` (typo'd prefix) and `[auto_pm:#87 see]`
    (correct) share both their label text AND their resolved target, so
    nothing in the rendered output distinguishes which occurrence
    produced the one anchor Trac emits. This stays SILENT -- the typo
    goes unreported -- and that is accepted, not fixed: ticket #57
    comment 8 checked whether a source-order tie-break could resolve it
    and found it would attribute the warning to the WRONG (good)
    occurrence here, since the anchor is the second occurrence's while
    the first is the dead one. Resolving this for real needs source-
    position data `PreviewFacts` doesn't carry. This test exists so a
    future change to this function has to notice it's touching the
    known-open case, not silently start passing or failing it."""
    markdown_source, tracwiki, facts, source_format = _load(
        "row48_bracket_same_label_pair"
    )
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    codes = [
        w["code"]
        for w in warnings
        if w["code"] != "target_check_disabled"
    ]
    assert codes == [], (
        f"expected the documented residual (silent); got {codes} -- "
        "if this now warns, the residual may be fixed: update this "
        "test and the docstring on _check_unconfigured_intertrac_prefix"
    )


def test_row46_short_link_code_span_warns_once_not_twice():
    """The ticket-form counterpart to
    `test_row11_code_span_does_not_also_warn_unconfigured_prefix`
    (ticket #58). A backticked, CONFIGURED short link must trip
    `link_ref_in_code_span` and nothing else -- in particular not
    `unconfigured_intertrac_prefix`, whose code-span suppression is the
    only thing keeping the two checks from double-reporting one span.
    Widening the code-span check is exactly the change that could break
    that suppression without any "must warn" row noticing."""
    markdown_source, tracwiki, facts, source_format = _load(
        "row46_ticket_code_span"
    )
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    codes = [w["code"] for w in warnings]
    assert codes == ["link_ref_in_code_span"], codes


def test_pragma_suppresses_the_named_code():
    """Ticket #58's opt-out. A page whose SUBJECT is this syntax must
    backtick it, and so must an anti-pattern section showing what not to
    write -- measured, `auto_pm:wiki:Reference/trac/InterTrac` returns 8
    of these errors on entirely correct content, and the widening takes
    it to 13. The pragma is what makes that page's gate readable again.

    Can't go in SILENT_ROWS: with `markdown_input: null` the harness
    falls back to the stored TracWiki as the Markdown source, so the
    `#!comment` block itself legitimately trips
    `tracwiki_markup_in_markdown` -- the same reason row 47 is a
    standalone test."""
    markdown_source, tracwiki, facts, source_format = _load(
        "row54_pragma_allows_code_span_ref"
    )
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    codes = [w["code"] for w in warnings]
    assert "link_ref_in_code_span" not in codes, codes


def test_pragma_is_scoped_to_the_codes_it_names():
    """The pragma is an opt-out for named codes, not a document-wide
    mute. The same document carries a genuinely typo'd prefix in prose;
    allowing `link_ref_in_code_span` must not silence that. Without this
    row the feature could degenerate into "any page that opts out of one
    warning stops being checked at all", which is how a gate stops being
    a gate."""
    markdown_source, tracwiki, facts, source_format = _load(
        "row55_pragma_is_code_scoped"
    )
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    codes = [w["code"] for w in warnings]
    assert "link_ref_in_code_span" not in codes, codes
    assert "unconfigured_intertrac_prefix" in codes, codes


def test_fenced_document_warns_only_for_the_prose_token():
    """Ticket #59's must-keep-firing half, and the reason the fence fix
    can't just be "scan less".

    The document holds a CONFIGURED realm link inside a fenced block
    (silent after the fix -- Trac renders no anchor in a fence, so the
    check's "no anchor therefore unconfigured" inference is unsound
    there) and an UNCONFIGURED one in prose (must still warn). Asserting
    the count, not just the code's presence, is the point: this row is
    what catches a fix that blanks too much, which the `must warn` list
    alone would pass."""
    markdown_source, tracwiki, facts, source_format = _load(
        "row58_fence_plus_unconfigured_prose"
    )
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    prefix_warnings = [
        w
        for w in warnings
        if w["code"] == "unconfigured_intertrac_prefix"
    ]
    assert len(prefix_warnings) == 1, warnings
    assert (
        prefix_warnings[0]["evidence"]["token"]
        == "zzznotaprefix:wiki:SomePage"
    )


@pytest.mark.parametrize(
    "name", ["row61_ticket_possessive", "row62_ticket_hyphen_suffix"]
)
def test_captured_punctuation_is_not_reported_as_unconfigured(name):
    """Ticket #59 comment 1: right signal, wrong diagnosis.

    Trac's tokenizer swallows `'s` / `-ish` into the dispatcher target,
    so the anchor resolves to ticket "87's" -- a dead link that reads as
    live. The check was right that something was wrong and is the only
    reason it gets caught, but it reported the prefix as unconfigured
    when the prefix is configured and links correctly elsewhere. Acting
    on that message sends the reader to the `[intertrac]` table, which
    is fine, and then to conclude the check is broken, which it is not.
    Both halves are asserted: the new code fires AND the misdiagnosis
    does not."""
    markdown_source, tracwiki, facts, source_format = _load(name)
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    codes = [w["code"] for w in warnings]
    assert "intertrac_target_captured_punctuation" in codes, codes
    assert "unconfigured_intertrac_prefix" not in codes, codes


def test_captured_punctuation_survives_a_correct_reference_alongside():
    """Ticket #70: the defect this whole check used to have no defence
    against -- a CORRECT reference to the same ticket elsewhere in the
    document silenced the broken one, and the document reported zero
    errors while carrying a dead link.

    Row 72 is that shape: `auto_pm:#87's` (dispatches on `#87's`, which
    does not exist) followed by a correct `auto_pm:#87`. Measured
    silent on the deployed daemon at `55d34c5`.

    The assertion is on the EVIDENCE, not just the count, per #65
    comment 3: both occurrences name the same ticket, so a test that
    only counted warnings could not tell which one was reported. The
    two anchors' hrefs differ (`%2387%27s` vs `%2387`), and that is
    what makes the report discriminable -- naming the good occurrence
    would be a worse failure than staying silent, since it sends the
    writer to correct a line that is already right."""
    markdown_source, tracwiki, facts, source_format = _load(
        "row72_ticket_possessive_and_correct_pair"
    )
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    captured = [
        w
        for w in warnings
        if w["code"] == "intertrac_target_captured_punctuation"
    ]
    assert len(captured) == 1, warnings
    href = captured[0]["evidence"]["href"]
    assert href.endswith("%2387%27s"), href
    assert captured[0]["evidence"]["resolved_as"] == "auto_pm:#87's"


@pytest.mark.parametrize(
    "name",
    ["row63_code_span_table_cell", "row64_code_span_adjacent_word"],
)
def test_code_span_boundary_is_not_reported_as_unconfigured(name):
    """Ticket #61: a configured prefix inside a code span whose closing
    backtick is followed immediately by non-whitespace.

    Before the fix the realm pattern's `\\S+` ran past that backtick, so
    `_code_span_contains` compared a token longer than any rendered span,
    found no containment, and reported a CONFIGURED prefix as
    unconfigured. `link_ref_in_code_span` firing here is correct and
    asserted as a warning row; what must not appear is the second code.
    """
    markdown_source, tracwiki, facts, source_format = _load(name)
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    codes = [w["code"] for w in warnings]
    assert "link_ref_in_code_span" in codes, codes
    assert "unconfigured_intertrac_prefix" not in codes, codes


def test_suite_balance_is_roughly_even():
    """Per the ticket's coverage note: silent and warning rows must be
    roughly balanced, or a checker that warns about everything (or never
    warns at all) would pass on a single green run. Row 15 (live-probe
    only) and the seeded-defect fixture are outside this static count."""
    silent_count = len(SILENT_ROWS)
    # Suite 3 also names row 15 (live-probe, covered by a separate live
    # test rather than this static list), bringing the full ticket table
    # to 31 silent / 27 warning once it's counted (ticket #57 moved row
    # 10 into the warning half and added rows 17-21, comment 4's reopen
    # added rows 22-35, and comment 6/7/8's reopen added rows 36-45;
    # tickets #58/#59 added rows 49-53 and 56-62 and moved row 46 into
    # the warning half; rows 47/48/54/55 are standalone tests, not
    # counted here -- see their comments; ticket #61 added rows 63-65;
    # ticket #65 added rows 66-71, three to each half -- deliberately
    # balanced, because that ticket both NARROWS the check (rows 66-68)
    # and WIDENS it (row 70), and a one-sided addition would have hidden
    # whichever direction went wrong).
    #
    # Tickets #70/#78 added rows 72-76, four of them silent. That is a
    # one-sided addition and it is deliberate: both tickets are about
    # this check firing on the WRONG anchor, and three of the four new
    # silent rows (74/75) plus their control (76) are the false positive
    # #78 measured. The must-warn half of that pair is row 72, which is
    # a standalone test rather than a table row for the same reason as
    # row 48 -- it asserts WHICH occurrence was named, not merely that
    # something warned, and a code-only table row cannot express that.
    #
    # Ticket #79 added rows 79a-79h: six must-warn, one silent, one
    # standalone (79c). One-sided again, and deliberately -- see the
    # note on suite 9 in WARNING_ROWS. Narrowing a check risks losing
    # true positives, so the new rows are weighted to the half that
    # proves the check still fires.
    #
    # Ticket #86 added row86, silent here for the reason its own comment
    # in SILENT_ROWS gives (no instance table supplied by this suite's
    # default call) -- the defect it carries is exercised by the
    # standalone tests instead, so it counts here as one-sided too.
    #
    # Ticket #148 added row148_glued_bracket_both_resolved, silent. Its
    # must-warn half (the typo'd second link) is a standalone test for
    # the same reason as row 72: it asserts WHICH token was named.
    #
    # Ticket #151 moved row 14 from the warning half to the silent half:
    # its code, `bare_ticket_ref`, no longer exists. That is a removal,
    # not a narrowing -- the shapes a bare `#N` can be wrong in each
    # keep their own must-warn rows and tests.
    #
    # Ticket #163 added rows 163a-163l: nine must-warn, three silent
    # controls. One-sided to the warning half, deliberately -- the
    # ticket adds a code and widens another's reach, and the rows that
    # prove nothing else moved (163e-163i) are must-warn rows too.
    warning_count = len(WARNING_ROWS) + 1
    assert silent_count == 45
    assert warning_count == 47
    # "Roughly even" per the ticket's coverage note, not a bulk weighted
    # to positives: neither side outnumbers the other more than 2:1.
    assert (
        max(silent_count, warning_count)
        / min(silent_count, warning_count)
        <= 2.0
    )


def test_declared_format_decides_identical_content():
    """Rows 68/69, ticket #65 symptom A.

    Byte-identical content, byte-identical render, opposite verdicts --
    the ONLY difference is the declared source format. TracWiki bold in
    TracWiki input is correct content; in Markdown input it is a defect.
    Asserted as a pair rather than as two independent rows because the
    point is the contrast: a check that ignored the declaration would
    pass one half and fail the other, and so would a check that
    suppressed everything -- only the pair pins both directions.
    """
    tw_src, tw_wiki, tw_facts, tw_fmt = _load(
        "row68_declared_tracwiki_bold"
    )
    md_src, md_wiki, md_facts, md_fmt = _load(
        "row69_declared_markdown_bold"
    )

    assert tw_src == md_src, "the pair must share identical content"
    assert tw_wiki == md_wiki, "the pair must share identical output"
    assert (tw_fmt, md_fmt) == ("tracwiki", "markdown")

    def codes_for(src, wiki, facts, fmt):
        return [
            w["code"]
            for w in build_warnings(
                src,
                wiki,
                facts,
                probes={},
                check_targets=False,
                source_format=fmt,
            )
        ]

    assert "tracwiki_markup_in_markdown" not in codes_for(
        tw_src, tw_wiki, tw_facts, tw_fmt
    )
    assert "tracwiki_markup_in_markdown" in codes_for(
        md_src, md_wiki, md_facts, md_fmt
    )


def _markup_warnings(name):
    src, wiki, facts, fmt = _load(name)
    warnings = build_warnings(
        src,
        wiki,
        facts,
        probes={},
        check_targets=False,
        source_format=fmt,
    )
    return src, [
        w
        for w in warnings
        if w["code"] == "tracwiki_markup_in_markdown"
    ]


def test_code_span_blanking_does_not_silence_the_genuine_occurrence():
    """Row 71, ticket #65 -- the over-blanking catcher.

    A quoted occurrence and a genuine one in the same document. Both
    failure modes here produce a plausible-looking result: blanking
    nothing reports the QUOTED one (right code, wrong defect -- what
    happens pre-fix), and blanking too much silences the genuine one
    while leaving the table row green. So this asserts on WHICH
    occurrence was found, not merely that something was.

    The two carry different words on purpose. An earlier draft used the
    same word for both and could not tell them apart at all -- the
    evidence dict carries the matched text, not its offset, so a lookup
    always found the first occurrence and the test passed or failed for
    the wrong reason.
    """
    src, matches = _markup_warnings("row71_code_span_and_bare_bold")
    assert len(matches) == 1, matches
    assert matches[0]["evidence"]["matched"] == "'''beta'''", (
        "expected the genuine occurrence; "
        f"got {matches[0]['evidence']['matched']!r}"
    )
    assert "alpha" in src, "fixture must still contain the quoted one"


def test_same_line_fence_does_not_blind_the_rest_of_the_document():
    """Row 70, ticket #65 -- the false negative, and the sharper half.

    `_strip_code_fences` never closes a fence opened and closed on one
    line, so everything after such a line read as fence interior and
    genuine TracWiki markup following it was never seen at all. Silent
    pre-fix. This is the direction a fence-scoping change is most likely
    to get backwards, so it is asserted on its own rather than only
    through the table row.
    """
    _, matches = _markup_warnings("row70_same_line_fence_then_bold")
    assert len(matches) == 1, matches
    assert matches[0]["evidence"]["matched"] == "'''bold'''"


# ---------------------------------------------------------------------------
# code_block_indentation_loss (ticket #68)
#
# The one rule in this suite about damage that is INVISIBLE. It reads the
# Markdown source and the converted TracWiki and nothing else -- not the
# render, not `facts` -- so these tests pass an empty render rather than a
# captured fixture. That is the correct null input for a source-vs-output
# comparison, not a laundered one: the whole reason this check exists is
# that the render was clean while the content was being destroyed, so a
# render fixture could only mislead about what is being asserted.
#
# The seeds' pre-fix (red) state and the detector's own controls live in
# `tests/test_converter_indent_loss.py`. What is asserted here is the
# wiring: that the code reaches `build_warnings` at the right severity,
# that the declared-format gate turns it off, and -- the half that
# matters most for a NEW firing rule -- that it fires on nothing in the
# existing corpus.
# ---------------------------------------------------------------------------

_INDENT_LOSS_SEEDS = {
    "processor_block": (
        "{{{#!python\ndef f(x):\n    return 1\n}}}\n",
        "{{{#!python\ndef f(x):\nreturn 1\n}}}",
    ),
    "plain_block": (
        "{{{\n  two\n    four\n}}}\n",
        "{{{\ntwo\nfour\n}}}",
    ),
}

_NO_RENDER = extract_facts("")


def _indent_loss_codes(source, tracwiki, source_format="markdown"):
    return [
        w
        for w in build_warnings(
            source,
            tracwiki,
            _NO_RENDER,
            probes={},
            check_targets=False,
            source_format=source_format,
        )
        if w["code"] == "code_block_indentation_loss"
    ]


@pytest.mark.parametrize("name", sorted(_INDENT_LOSS_SEEDS))
def test_indentation_loss_seed_reaches_build_warnings(name):
    """Ticket #68 section 2's two measured shapes, through the suite.

    Severity is asserted alongside the code: `error`, not `warning`.
    Every other rule here describes content that is visibly wrong; this
    one describes content that is gone, and #59 set the precedent when
    `intertrac_target_captured_punctuation` became an error for naming
    a genuinely dead link.
    """
    source, tracwiki = _INDENT_LOSS_SEEDS[name]
    found = _indent_loss_codes(source, tracwiki)
    assert len(found) == 1, found
    assert found[0]["severity"] == "error"
    assert found[0]["evidence"]["converted_indent"] == 0


@pytest.mark.parametrize("name", sorted(_INDENT_LOSS_SEEDS))
def test_indentation_loss_is_off_for_tracwiki_declared_input(name):
    """The gate ticket #65 made possible.

    TracWiki-declared input is stored verbatim -- no conversion runs, so
    there is nothing to lose and the check must not fire. Asserted per
    seed rather than once: this is the same declared-format contrast
    `test_declared_format_decides_identical_content` pins for the markup
    rule, and a gate that only half-works looks identical to one that
    works until the untested half is exercised.
    """
    source, tracwiki = _INDENT_LOSS_SEEDS[name]
    assert _indent_loss_codes(source, tracwiki) != []
    assert (
        _indent_loss_codes(source, tracwiki, source_format="tracwiki")
        == []
    )


@pytest.mark.parametrize("name", sorted(MANIFEST))
def test_no_existing_row_gains_the_indentation_loss_code(name):
    """The recall gate, per ticket #68 section 5.

    A loss check is a new FIRING rule rather than a suppression, so the
    usual risk is inverted: the danger is over-firing on correct
    content, and #57 and #59 are this project's evidence that an
    over-firing check gets muted and takes its true positives with it.
    Every row already in the corpus must stay exactly as it was.
    """
    markdown_source, tracwiki, facts, source_format = _load(name)
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    assert [
        w
        for w in warnings
        if w["code"] == "code_block_indentation_loss"
    ] == []


# ---------------------------------------------------------------------
# Ticket #79: separating an authored dead link from a CamelCase word
# Trac auto-linked out of ordinary prose.
# ---------------------------------------------------------------------

#: The auto-link shape, measured against the deployed daemon at
#: `b874c81` and reproduced on ticket #79 comment 2. Each word was fed
#: through `convert_preview(format="tracwiki")` on its own line; True
#: means Trac emitted a `wiki` anchor for it, False means it rendered
#: as plain text. This is Trac's OWN statement of the rule -- the
#: regex in `checks` is checked against it rather than the other way
#: round, because #37 is this project's evidence that a hand-reasoned
#: CamelCase rule goes wrong in both directions (`PyVISA` is that
#: ticket's word, and it is in here as a False row for that reason).
MEASURED_AUTOLINK_SHAPES = [
    ("CamelCase", True),
    ("PyVISA", False),
    ("WiFi", True),
    ("LoRa", True),
    ("KiCad", True),
    ("GitHub", True),
    ("TracClient", True),
    ("ValueError", True),
    ("ToolSpec", True),
    ("CommonMark", True),
    ("ABCDef", False),
    ("Abc", False),
    ("AbcDef2", False),
    ("Abc2Def", False),
    ("A1B2", False),
    ("McDonald", True),
    ("DeadPage/SubPage", True),
    ("Rules/RenderVerify", True),
    ("iPhone", False),
    ("XMLParser", False),
]


def _codes(name):
    markdown_source, tracwiki, facts, source_format = _load(name)
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    return [w["code"] for w in warnings]


def test_seeded_pair_separates_authored_from_incidental():
    """Ticket #79's seeded defect, asserted as a PAIR (section 6).

    Watch this RED at `b874c81`: both rows report
    `missing_local_target` at `error` there, which is the defect --
    `The TracClient class owns the XML-RPC session.` is a correct
    sentence about a class, and refusing a write over it is what #64's
    error column would have done to 48 correct documents.

    The pair matters more than either row. Asserting only the
    incidental half passes just as well for a check that stopped firing
    altogether, and #59 and #27 are this project's evidence that this
    is how a check quietly dies. The rendered anchors are structurally
    identical (`class="missing wiki"`, `href=".../wiki/<Name>"`, text
    equal to the name), so nothing in `facts` separates them -- only
    the source does.
    """
    incidental = _codes("row79a_bare_prose_camelcase")
    authored = _codes("row79b_authored_dead_link")

    assert incidental == ["incidental_wiki_autolink"], incidental
    assert authored == ["missing_local_target"], authored


def test_mixed_document_reports_one_of_each():
    """A bare occurrence and an authored `[[...]]` for the SAME target,
    in one document (row 79c).

    This is #70's residual in a new place. A boolean "does the text
    still occur bare" answers yes for the whole document and downgrades
    BOTH anchors, so the dead link vanishes into the advisory column
    while the document reports zero errors -- the exact shape #79
    exists to prevent on the other side of the split. Counting per
    target instead reports one of each.

    Measured on the deployed daemon: this source renders two anchors,
    byte-identical to each other.
    """
    codes = _codes("row79c_mixed_same_target")
    assert codes.count("missing_local_target") == 1, codes
    assert codes.count("incidental_wiki_autolink") == 1, codes


def test_non_autolinkable_page_name_stays_an_error():
    """Row 79f -- the counter-example that makes the shape gate
    load-bearing rather than belt-and-braces.

    `See [[Page]]. The Page is missing.` renders exactly ONE anchor
    (measured), from the authored `[[Page]]`: `Page` is a single hump
    and Trac does not auto-link it. But `Page` DOES still occur bare
    once link syntax is blanked, so #79 section 5's one-test
    remediation would classify that single anchor incidental and
    downgrade a genuinely dead link.

    Nothing here is auto-linkable, so nothing may be downgraded.
    """
    codes = _codes("row79f_non_autolink_page_name")
    assert codes == ["missing_local_target"], codes


def test_escaped_word_is_counted_as_neither():
    """The escaped-word pin, ticket #79 section 6.

    `!TracClient` renders with NO anchor at all (measured: zero
    anchors), so the silence here is a different fact from the silence
    of a correctly-resolving link -- there is nothing to classify. The
    row is in SILENT_ROWS for the no-warning half; this asserts the
    other half, that the escape did not merely move the finding into
    the advisory column.
    """
    codes = _codes("row79d_escaped_camelcase")
    assert codes == [], codes


def test_advisory_carries_the_escape_suggestion():
    """#64 section 5's argument applied here: emit the corrected string,
    not just a diagnosis.

    The advisory knows the exact word Trac linkified, so it can name the
    one-character edit that silences it. `!`-escaping is what #27
    section 3 prescribes and what the store already does by hand.
    """
    markdown_source, tracwiki, facts, source_format = _load(
        "row79a_bare_prose_camelcase"
    )
    warnings = build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
    )
    assert len(warnings) == 1, warnings
    assert warnings[0]["evidence"]["suggestion"] == "!TracClient"


@pytest.mark.parametrize("word,links", MEASURED_AUTOLINK_SHAPES)
def test_autolink_shape_matches_the_measured_probe_table(word, links):
    """The shape gate, pinned against Trac rather than against
    reasoning about Trac.

    The safety direction here is asymmetric and worth stating: a gate
    that is too NARROW leaves an anchor reported as `error`, which is
    today's behaviour and a false positive we already have. A gate that
    is too WIDE downgrades a real broken link. So this table is the
    authority, and where it and the regex disagree the regex is wrong.
    """
    assert _is_autolink_page_name(word) is links


def test_no_source_falls_back_to_error():
    """`build_verify_warnings` passes `tracwiki=""` when `render_check`
    could not pair a source with the render.

    With no source there is no discriminator, so the check must fall
    back to `missing_local_target` -- unchanged behaviour -- rather
    than guess. Asserted explicitly because the alternative fails
    SILENT: an anchor downgraded for lack of evidence looks exactly
    like one downgraded because the evidence said so.
    """
    _, _, facts, _ = _load("row79a_bare_prose_camelcase")
    warnings = build_warnings(
        None, "", facts, probes={}, check_targets=False
    )
    assert [w["code"] for w in warnings] == ["missing_local_target"]


# Ticket #368: an account without WIKI_CREATE gets a missing wiki anchor
# with no href (Trac 1.6 `_format_link`), so the page name is the text.

_NO_HREF_TRACCLIENT = '<a class="missing wiki">TracClient</a>'


def _resolved_anchor(page, text):
    return f'<a class="wiki" href="http://h/p/wiki/{page}">{text}</a>'


def _sourced_warnings(tracwiki, html):
    return build_warnings(
        None,
        tracwiki,
        extract_facts(f"<p>{html}</p>"),
        probes={},
        check_targets=False,
        source_format="tracwiki",
    )


def test_368_bare_word_without_href_is_incidental():
    warnings = _sourced_warnings(
        "Uses TracClient here.", f"Uses {_NO_HREF_TRACCLIENT} here."
    )
    assert [w["code"] for w in warnings] == [
        "incidental_wiki_autolink"
    ], warnings
    assert warnings[0]["severity"] == "warning"
    assert warnings[0]["evidence"]["suggestion"] == "!TracClient"


@pytest.mark.parametrize(
    "tracwiki,text",
    [
        ("[[NoSuchPage]]", "NoSuchPage"),
        ("wiki:NoSuchPage", "wiki:NoSuchPage"),
    ],
)
def test_368_authored_link_without_href_stays_an_error(tracwiki, text):
    warnings = _sourced_warnings(
        tracwiki, f'<a class="missing wiki">{text}</a>'
    )
    assert [w["code"] for w in warnings] == ["missing_local_target"], (
        warnings
    )


def test_368_mixed_document_without_href_reports_one_of_each():
    codes = [
        w["code"]
        for w in _sourced_warnings(
            "[[TracClient]] and TracClient",
            f"{_NO_HREF_TRACCLIENT} and {_NO_HREF_TRACCLIENT}",
        )
    ]
    assert sorted(codes) == [
        "incidental_wiki_autolink",
        "missing_local_target",
    ], codes


def test_368_non_autolinkable_name_without_href_stays_an_error():
    warnings = _sourced_warnings(
        "See [[Page]]. The Page is missing.",
        'See <a class="missing wiki">Page</a>. The Page is missing.',
    )
    assert [w["code"] for w in warnings] == ["missing_local_target"], (
        warnings
    )


@pytest.mark.parametrize("page", ["TracClient", "Foo/TracClient"])
def test_368_resolved_word_keeps_an_authored_dead_link_an_error(page):
    """The bare word resolved, so the missing anchor reading the same
    was authored: Trac renders every bare word of a document alike."""
    codes = [
        w["code"]
        for w in _sourced_warnings(
            "[wiki:DeadPage TracClient] and TracClient",
            f"{_NO_HREF_TRACCLIENT} and "
            f"{_resolved_anchor(page, 'TracClient')}",
        )
    ]
    assert codes == ["missing_local_target"], codes


def test_368_forbidden_word_keeps_an_authored_dead_link_an_error():
    codes = [
        w["code"]
        for w in _sourced_warnings(
            "[wiki:DeadPage TracClient] and TracClient",
            f"{_NO_HREF_TRACCLIENT} and "
            '<a class="forbidden wiki" '
            'title="no permission to view this wiki page">TracClient</a>',
        )
    ]
    assert "missing_local_target" in codes, codes
    assert "incidental_wiki_autolink" not in codes, codes


def test_368_label_on_another_page_does_not_hold_back_the_downgrade():
    codes = [
        w["code"]
        for w in _sourced_warnings(
            "[wiki:Other TracClient] and TracClient",
            f"{_resolved_anchor('Other', 'TracClient')} and "
            f"{_NO_HREF_TRACCLIENT}",
        )
    ]
    assert codes == ["incidental_wiki_autolink"], codes


def test_368_no_source_without_href_stays_an_error():
    warnings = _sourced_warnings("", _NO_HREF_TRACCLIENT)
    assert [w["code"] for w in warnings] == ["missing_local_target"], (
        warnings
    )


@pytest.mark.parametrize(
    "tail",
    [
        "TracClient::connect",
        "other:TracClient",
        "http://h/?q=TracClient",
    ],
)
def test_368_word_trac_did_not_link_lends_nothing_to_a_dead_link(tail):
    """The one anchor is the authored link's, though the word also
    counts as bare in the source."""
    warnings = _sourced_warnings(
        f"[wiki:DeadPage TracClient] calls {tail}",
        f"{_NO_HREF_TRACCLIENT} calls {tail}",
    )
    assert [w["code"] for w in warnings] == ["missing_local_target"], (
        warnings
    )


def test_368_live_link_under_a_longer_name_does_not_hold_the_word():
    warnings = _sourced_warnings(
        "[wiki:Rules/TracClient TracClient] and TracClient",
        f"{_resolved_anchor('Rules/TracClient', 'TracClient')} and "
        f"{_NO_HREF_TRACCLIENT}",
    )
    assert [w["code"] for w in warnings] == [
        "incidental_wiki_autolink"
    ], warnings


def test_368_dead_link_and_word_without_href_report_one_of_each():
    codes = [
        w["code"]
        for w in _sourced_warnings(
            "[wiki:DeadPage TracClient] and TracClient",
            f"{_NO_HREF_TRACCLIENT} and {_NO_HREF_TRACCLIENT}",
        )
    ]
    assert sorted(codes) == [
        "incidental_wiki_autolink",
        "missing_local_target",
    ], codes


@pytest.mark.parametrize(
    "link",
    [
        "[[DeadPage|TracClient]]",
        "[wiki:DeadPage '''TracClient''']",
        "[wiki:DeadPage `TracClient`]",
    ],
)
def test_368_authored_label_in_any_form_counts_as_a_dead_link(link):
    warnings = _sourced_warnings(
        f"{link} other:TracClient",
        f"{_NO_HREF_TRACCLIENT} other:TracClient",
    )
    assert [w["code"] for w in warnings] == ["missing_local_target"], (
        warnings
    )


def test_368_external_link_label_does_not_hold_the_word():
    warnings = _sourced_warnings(
        "[https://h/TracClient TracClient] and TracClient",
        '<a class="ext-link" href="https://h/TracClient">TracClient</a>'
        f" and {_NO_HREF_TRACCLIENT}",
    )
    assert [w["code"] for w in warnings] == [
        "incidental_wiki_autolink"
    ], warnings


_TAIL = " calls TracClient::connect"


def _codes_for(tracwiki, *anchors):
    return [
        w["code"]
        for w in _sourced_warnings(tracwiki, " and ".join(anchors))
    ]


def _assert_authored_dead_link_kept(tracwiki):
    """A dead link beside the bare word, which resolved."""
    codes = _codes_for(
        tracwiki,
        _NO_HREF_TRACCLIENT,
        _resolved_anchor("TracClient", "TracClient"),
    )
    assert "missing_local_target" in codes, codes
    assert "incidental_wiki_autolink" not in codes, codes


@pytest.mark.parametrize(
    "tracwiki",
    [
        "{{{\n#!div\n[wiki:DeadPage TracClient]\n}}}\nTracClient",
        "{{{#!div\n[wiki:DeadPage TracClient]\n}}}\nTracClient",
        "```\n[wiki:DeadPage TracClient]\n```\nTracClient",
    ],
    ids=["div", "div-one-line", "backtick-fence"],
)
def test_368_link_in_a_block_trac_renders_is_counted(tracwiki):
    _assert_authored_dead_link_kept(tracwiki)


@pytest.mark.parametrize(
    "link",
    [
        "[[Dead [old]|TracClient]]",
        '["Dead [old]" TracClient]',
        "[wiki:DeadPage\u200bTracClient]",
    ],
    ids=["double", "quoted", "zero-width-space"],
)
def test_368_link_of_any_grammar_is_counted(link):
    _assert_authored_dead_link_kept(f"{link} The TracClient class")


@pytest.mark.parametrize(
    "link",
    [
        "[wiki:TracClient#a]",
        "[wiki:TracClient?action=edit]",
        "[wiki:/TracClient]",
        "[[wiki:/TracClient]]",
        "[[../TracClient]]",
        '["TracClient"]',
        "[../TracClient]",
        '["Meeting: notes" TracClient]',
    ],
)
def test_368_any_bracket_holding_the_word_is_counted(link):
    codes = _codes_for(link + _TAIL, _NO_HREF_TRACCLIENT)
    assert codes == ["missing_local_target"], codes


def test_368_one_live_link_accounts_for_one_bracket_only():
    codes = _codes_for(
        "[wiki:Setup TracClient] and [wiki:Rules/Setup TracClient] for "
        "TracClient::connect",
        _resolved_anchor("Rules/Setup", "TracClient"),
        _NO_HREF_TRACCLIENT,
    )
    assert codes == ["missing_local_target"], codes


def test_368_the_word_resolving_does_not_account_for_a_bracket():
    codes = _codes_for(
        "[wiki:./TracClient TracClient] and TracClient",
        _NO_HREF_TRACCLIENT,
        _resolved_anchor("TracClient", "TracClient"),
    )
    assert codes == ["missing_local_target"], codes


@pytest.mark.parametrize(
    "target,page",
    [
        ("Foo#sec", "Foo#sec"),
        ("Foo@1", "Foo?version=1"),
        ("Foo?action=diff", "Foo?action=diff"),
        ("Foo/", "Foo"),
        ("Foo\u200b", "Foo"),
    ],
)
def test_368_live_labelled_link_accounts_for_its_bracket(target, page):
    codes = _codes_for(
        f"[wiki:{target} TracClient] and TracClient",
        _resolved_anchor(page, "TracClient"),
        _NO_HREF_TRACCLIENT,
    )
    assert codes == ["incidental_wiki_autolink"], codes


def test_368_live_link_without_a_class_accounts_for_its_bracket():
    codes = _codes_for(
        "[/ticket/5 TracClient] and TracClient",
        '<a href="/ticket/5">TracClient</a>',
        _NO_HREF_TRACCLIENT,
    )
    assert codes == ["incidental_wiki_autolink"], codes


def test_368_missing_link_with_an_href_accounts_for_its_bracket():
    codes = _codes_for(
        "[wiki:Sandbox/New TracClient] and TracClient",
        '<a class="missing wiki" href="http://h/p/wiki/Sandbox/New">'
        "TracClient</a>",
        _NO_HREF_TRACCLIENT,
    )
    assert sorted(codes) == [
        "incidental_wiki_autolink",
        "missing_local_target",
    ], codes


@pytest.mark.parametrize(
    "code", ["`TracClient`", "{{{\nTracClient\n}}}"]
)
def test_368_word_in_code_is_not_a_bracket(code):
    codes = _codes_for(f"{code}\nTracClient", _NO_HREF_TRACCLIENT)
    assert codes == ["incidental_wiki_autolink"], codes


@pytest.mark.parametrize(
    "name",
    [
        "row79a_bare_prose_camelcase",
        "row79b_authored_dead_link",
        "row79c_mixed_same_target",
    ],
)
def test_both_assemblers_agree(name):
    """Per ticket #77: the new code must appear identically through
    `build_warnings` and `build_verify_warnings`.

    #77 is the precedent -- a check reachable from only one of the two
    assemblers left the pre-write gate blind to it, and two call sites
    is precisely how that blind spot arose. `build_verify_warnings`
    delegates today, so this is a pin on that continuing to be true,
    not a discovery.
    """
    _, tracwiki, facts, _ = _load(name)
    direct = build_warnings(
        None,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format="tracwiki",
    )
    via_verify = build_verify_warnings(
        tracwiki, facts, probes={}, check_targets=False
    )
    assert [w["code"] for w in direct] == [
        w["code"] for w in via_verify
    ]


@pytest.mark.parametrize(
    "name", sorted(n for n in MANIFEST if not n.startswith("row79"))
)
def test_no_pre_existing_row_is_downgraded(name):
    """The recall gate, in the form this repo can check in.

    Ticket #79 section 6's real gate is the two-store sweep -- all 169
    authored findings still firing, run with `scripts/store_sweep.py`
    against a locally cached corpus. That corpus cannot live in this
    repo (it is public; the `auto_pm` half carries internal host
    addresses and home-directory paths), so what is checked in is the
    weaker but still load-bearing half: no row that existed before this
    ticket may acquire the new advisory code.

    `row13_hand_relative_url` is the row this actually guards. Its
    anchor text IS its page name, which is the shape an auto-link has,
    and only the source scan keeps it an error.
    """
    assert "incidental_wiki_autolink" not in _codes(name)


# --- Ticket #83: three codes where there was one --------------------
#
# `target_check_skipped` merged three unrelated outcomes -- the caller
# disabled the check, the document overflowed the cap, the probe could
# not reach the instance -- and they want different answers from ticket
# #64's blocking gate, so no single severity was right for it.

_TICKET_HREF = "https://trac.example.org/auto_pm/intertrac/%2387"
_OTHER_HREF = "https://trac.example.org/auto_pm/intertrac/%2388"

_TWO_TARGETS_HTML = (
    '<p><a class="ext-link" href="' + _TICKET_HREF + '"'
    ' title="#87 in Automated Project Manager">auto_pm:#87</a> and '
    '<a class="ext-link" href="' + _OTHER_HREF + '"'
    ' title="#88 in Automated Project Manager">auto_pm:#88</a></p>'
)


def _probe_codes(probes, check_targets=True):
    warnings = build_warnings(
        markdown_source=None,
        tracwiki="auto_pm:#87 and auto_pm:#88",
        facts=extract_facts(_TWO_TARGETS_HTML),
        probes=probes,
        check_targets=check_targets,
        source_format="tracwiki",
    )
    return [w["code"] for w in warnings]


def test_capped_and_failed_are_different_codes():
    """The pair, in one assertion (ticket #83 section 5).

    A capped target and an unreachable one used to report the SAME
    code. Asserting either alone passes just as well for a rename, so
    both are asserted here, together, and asserted DIFFERENT.
    """
    capped = _probe_codes(
        {
            _TICKET_HREF: {"status": "skipped", "resolved_url": None},
            _OTHER_HREF: {"status": "exists", "resolved_url": None},
        }
    )
    failed = _probe_codes(
        {
            _TICKET_HREF: {"status": "error", "resolved_url": None},
            _OTHER_HREF: {"status": "exists", "resolved_url": None},
        }
    )
    assert capped != failed, (capped, failed)
    assert "target_check_capped" in capped, capped
    assert "target_check_failed" in failed, failed


def test_neither_branch_goes_silent():
    """A split is exactly where one branch quietly stops firing, and
    the whole point of this family is that an unchecked target must
    never look like a checked one. So each code is asserted PRESENT,
    not merely different from the other."""
    assert "target_check_capped" in _probe_codes(
        {_TICKET_HREF: {"status": "skipped", "resolved_url": None}}
    )
    assert "target_check_failed" in _probe_codes(
        {_TICKET_HREF: {"status": "error", "resolved_url": None}}
    )
    assert "target_check_disabled" in _probe_codes(
        {}, check_targets=False
    )


def test_a_target_with_no_probe_result_counts_as_failed():
    """`None` -- a probeable target the probe returned nothing for --
    is the checker's problem, like a failed fetch, and not something
    the author can act on."""
    codes = _probe_codes({})
    assert "target_check_failed" in codes, codes
    assert "target_check_capped" not in codes, codes


def test_capped_and_failed_can_both_fire_on_one_document():
    """They are counted per target, not decided per document: a run
    that overflows the cap AND fails a fetch has both things to say,
    and collapsing to one would lose whichever came second."""
    codes = _probe_codes(
        {
            _TICKET_HREF: {"status": "skipped", "resolved_url": None},
            _OTHER_HREF: {"status": "error", "resolved_url": None},
        }
    )
    assert "target_check_capped" in codes, codes
    assert "target_check_failed" in codes, codes


def test_the_merged_code_is_gone():
    """`target_check_skipped` is deleted, not aliased: leaving it on
    any one of the three paths puts the ambiguity back where #64 has to
    rule on it."""
    for probes, check in (
        ({_TICKET_HREF: {"status": "skipped"}}, True),
        ({_TICKET_HREF: {"status": "error"}}, True),
        ({}, False),
    ):
        assert "target_check_skipped" not in _probe_codes(probes, check)


# ---------------------------------------------------------------------
# Ticket #86: a realm-less, slashed InterTrac target is always dead on a
# LOCAL dispatcher, and needs no live probe to know it -- unlike the
# `target_check_*` family above. `row86_missing_intertrac_realm` (in
# SILENT_ROWS, since the default call above supplies no instance table)
# carries the defect anchor plus four shapes that must stay silent no
# matter what: the realm form, the single-segment form, and -- the
# scoping trap ticket #86 itself measured -- the identical shape on a
# genuinely foreign dispatcher (trac.edgewall.org), which resolves it
# correctly and must never be flagged just because it LOOKS the same.
# ---------------------------------------------------------------------

_LOCAL_BASE = frozenset({"https://trac.example.org/auto_pm"})


def _row86_warnings(local_intertrac_bases=frozenset()):
    markdown_source, tracwiki, facts, source_format = _load(
        "row86_missing_intertrac_realm"
    )
    return build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
        local_intertrac_bases=local_intertrac_bases,
    )


def _row86_codes(local_intertrac_bases=frozenset()):
    return [w["code"] for w in _row86_warnings(local_intertrac_bases)]


def test_missing_intertrac_realm_fires_only_once_a_local_base_is_known():
    """Shape alone (the default, empty instance table) stays silent --
    already covered by `row86_missing_intertrac_realm` in SILENT_ROWS.
    Supplying the LOCAL base is what turns the shape into a finding."""
    assert "missing_intertrac_realm" not in _row86_codes()
    assert "missing_intertrac_realm" in _row86_codes(_LOCAL_BASE)


def test_missing_intertrac_realm_stays_silent_for_a_foreign_dispatcher():
    """The scoping trap itself: `trac:TracDev/ApiDocs` renders the
    IDENTICAL realm-less/slashed shape as the defect, dispatched to
    trac.edgewall.org rather than a local base. Upstream Trac resolves
    it correctly, so it must stay silent even with a local base known --
    the predicate has to look at the BASE, not just the shape."""
    codes = _row86_codes(_LOCAL_BASE)
    assert codes.count("missing_intertrac_realm") == 1, codes


def test_missing_intertrac_realm_leaves_the_safe_shapes_alone():
    """The realm form and the single-segment realm-less form both
    resolve correctly even on this host, and must not be swept up by a
    local base being known."""
    codes = _row86_codes(_LOCAL_BASE)
    assert "missing_local_target" not in codes
    assert "unconfigured_intertrac_prefix" not in codes


def test_missing_intertrac_realm_is_a_blocking_code():
    """Ticket #86's own severity call, cross-checked against the
    inventory `preview.gate` actually ships -- the same recall gate
    `test_blocking_codes_match_severity_across_the_corpus` runs, pinned
    here so a revert shows up on this file too."""
    from trac_mcp_server.preview.gate import BLOCKING_CODES

    assert "missing_intertrac_realm" in BLOCKING_CODES
    codes_and_severities = {
        (w["code"], w["severity"]) for w in _row86_warnings(_LOCAL_BASE)
    }
    assert ("missing_intertrac_realm", "error") in codes_and_severities


# ---------------------------------------------------------------------
# Fix suggestions (ticket #64 section 5).
#
# Every string asserted here was rendered through the live daemon before
# being shipped as advice (2026-09-04): all three come back with an
# anchor and zero warnings. A suggestion nobody had rendered would be
# the same guess #59 comment 1 caught a check making about a diagnosis
# -- confidently wrong, and pointing the author somewhere useless.
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "row,expected",
    [
        ("row61_ticket_possessive", "[auto_pm:#87 #87]'s"),
        ("row62_ticket_hyphen_suffix", "[auto_pm:#87 #87]-ish"),
    ],
)
def test_captured_punctuation_suggests_the_bracket_form(row, expected):
    """The bracket form ends the target at the space, so the swallowed
    tail stays outside it -- the fix the decision table on
    `Rules/trac/PreferInterTracLinks` prescribes.

    Both suffixes are asserted because they are different shapes of the
    same defect: an apostrophe and a hyphen. A suggestion builder keyed
    on punctuation class rather than on the measured tail would pass one
    and fail the other.
    """
    markdown_source, tracwiki, facts, source_format = _load(row)
    found = [
        w
        for w in build_warnings(
            markdown_source,
            tracwiki,
            facts,
            probes={},
            check_targets=False,
            source_format=source_format,
        )
        if w["code"] == "intertrac_target_captured_punctuation"
    ]
    assert len(found) == 1, found
    assert found[0]["evidence"]["suggestion"] == expected


def test_markdown_link_suggests_the_tracwiki_bracket_form():
    """The highest-value suggestion in the suite.

    `Rules/trac/PreferInterTracLinks` calls this shape out as rendering
    THREE wrong things from one reference -- a dead local wiki link, a
    stray auto-link, and visible punctuation -- and names the two codes
    it produces as a pair. An author who applies this one suggestion
    clears both.
    """
    facts = extract_facts(
        "<p>See [the ticket](auto_pm:#87) for detail.</p>"
    )
    found = [
        w
        for w in build_warnings(
            None, "", facts, probes={}, check_targets=False
        )
        if w["code"] == "literal_markup_in_render"
    ]
    assert len(found) == 1, found
    assert (
        found[0]["evidence"]["suggestion"] == "[auto_pm:#87 the ticket]"
    )


def test_non_link_literal_markup_carries_no_suggestion():
    """The other four patterns this check scans for -- a stray fence, a
    TracWiki table, bold, a block delimiter -- have no mechanical
    rewrite, so they must carry no `suggestion` key at all rather than
    an empty or guessed one.

    Stated as its own row because "absent" and "present but useless"
    look identical to a caller that only checks `.get`.
    """
    facts = extract_facts("<p>A stray fence ``` in prose.</p>")
    found = [
        w
        for w in build_warnings(
            None, "", facts, probes={}, check_targets=False
        )
        if w["code"] == "literal_markup_in_render"
    ]
    assert len(found) == 1, found
    assert "suggestion" not in found[0]["evidence"]


# ---------------------------------------------------------------------
# Ticket #250: a render match equal to a span the SOURCE escaped with
# Trac's `!` is text the author (or the converter, #241/#249) chose to
# keep as text, not a Markdown link that failed to convert.
# ---------------------------------------------------------------------


def _literal_markup_findings(html, tracwiki=""):
    return [
        w
        for w in build_warnings(
            None,
            tracwiki,
            extract_facts(html),
            probes={},
            check_targets=False,
            source_format="tracwiki",
        )
        if w["code"] == "literal_markup_in_render"
    ]


@pytest.mark.parametrize(
    "source, rendered",
    [
        (
            "handlers!['get'](req, resp) ok.",
            "handlers['get'](req, resp) ok.",
        ),
        ("x![0](a, b)", "x[0](a, b)"),
        ("f(x)!['k'](a b)", "f(x)['k'](a b)"),
        # The render's only match is `['b'](c, d)`: `['a']` is followed
        # by `[`, not `(`. The source escapes that same span.
        ("x!['a']!['b'](c, d)", "x['a']['b'](c, d)"),
        ("rows_2![0](a b)", "rows_2[0](a b)"),
        # The converter also escapes the inner `[0]`; Trac consumes that
        # `!` too, so the render has none.
        (
            "handlers!['get'](req![0], resp)",
            "handlers['get'](req[0], resp)",
        ),
    ],
    ids=[
        "converter-form",
        "numeric-index",
        "after-paren",
        "chained-subscript",
        "digit-underscore",
        "inner-escape",
    ],
)
def test_escaped_code_like_link_shape_is_not_literal_markup(
    source, rendered
):
    assert _literal_markup_findings(f"<p>{rendered}</p>", source) == []


@pytest.mark.parametrize(
    "html, source, matched",
    [
        (
            "<p>see [text](url with space)</p>",
            "see [text](url with space)",
            "[text](url with space)",
        ),
        (
            "<p>[text](url with space)</p>",
            "[text](url with space)",
            "[text](url with space)",
        ),
        (
            "<p>([docs](http://x y))</p>",
            "([docs](http://x y))",
            "[docs](http://x y)",
        ),
        # Python's \w matches CJK; CJK prose glues a real link to the
        # preceding character, so no glue rule may skip it.
        (
            "<p>\u53c2\u89c1[\u6587\u6863](http://x y)</p>",
            "\u53c2\u89c1[\u6587\u6863](http://x y)",
            "[\u6587\u6863](http://x y)",
        ),
        # `prose_text` joins text across elements with no separator, so
        # the character before the match can belong to another element.
        ("<p><a>a</a>[b](c d)</p>", "[wiki:a a][b](c d)", "[b](c d)"),
        (
            "<p><strong>Note</strong>[text](url with space)</p>",
            "\x27\x27\x27Note\x27\x27\x27[text](url with space)",
            "[text](url with space)",
        ),
        ("<p>x<br />[a](b c)</p>", "x[[br]][a](b c)", "[a](b c)"),
        (
            "<table><tr><td>abc</td><td>[x](y z)</td></tr></table>",
            "||abc||[x](y z)||",
            "[x](y z)",
        ),
        # A TracWiki write with no escape is never skipped, whatever
        # precedes the match.
        (
            "<p>see the docs[here](http://x/a b)</p>",
            "see the docs[here](http://x/a b)",
            "[here](http://x/a b)",
        ),
        (
            "<p>arr[i and [docs](http://x y)</p>",
            "arr[i and [docs](http://x y)",
            "[i and [docs](http://x y)",
        ),
        # An image that failed to convert: Trac eats the `!` and shows
        # `[alt](img.png)`. The `!` follows a space, so it is not the
        # escape of code-like prose.
        (
            "<p>see [alt](img.png)</p>",
            "see ![alt](img.png)",
            "[alt](img.png)",
        ),
        (
            "<p>[alt](my image.png) and</p>",
            "![alt](my image.png) and",
            "[alt](my image.png)",
        ),
        # An escape inside an inline `{{{...}}}` span or a macro call is
        # not an escape of prose, so it must not whitelist a real link.
        (
            "<p>a <code>x![0](u v)</code> b [0](u v)</p>",
            "a {{{x![0](u v)}}} b [0](u v)",
            "[0](u v)",
        ),
        (
            "<p> b [0](u v)</p>",
            "[[comment(x![0](u v))]] b [0](u v)",
            "[0](u v)",
        ),
        # An image's escaped `[alt]` is neither converter shape, so a
        # failed image blocks wherever it sits: after a word (formerly
        # the accepted gap), after a converted link, after an element.
        (
            "<p>Wow[see](my page) ok</p>",
            "Wow![see](my page) ok",
            "[see](my page)",
        ),
        (
            "<p>diagram[d](x y.png)</p>",
            "diagram![d](x y.png)",
            "[d](x y.png)",
        ),
        (
            '<p><a class="ext-link" href="http://x">text</a>'
            "[b](bad url.png)</p>",
            "[http://x text]![b](bad url.png)",
            "[b](bad url.png)",
        ),
        (
            '<p><a href="/wiki/l"><img src="u" /></a>[cov](bad u)</p>',
            "[wiki:l [[Image(u)]]]![cov](bad u)",
            "[cov](bad u)",
        ),
        # An escaped shape whitelists only a render match whose bracket
        # part equals it.
        (
            "<p>x[0](a b) and [1](c d)</p>",
            "x![0](a b) and [1](c d)",
            "[1](c d)",
        ),
    ],
    ids=[
        "after-space",
        "at-start",
        "after-open-paren",
        "after-cjk",
        "after-anchor-element",
        "after-strong-element",
        "after-br",
        "table-cells",
        "tracwiki-glued-no-escape",
        "overlapping-label",
        "pasted-image-valid-destination",
        "image-after-space-at-start",
        "escape-in-inline-braces",
        "escape-in-macro-arguments",
        "image-after-word",
        "image-after-word-2",
        "image-after-converted-link",
        "image-after-linked-image",
        "other-shape-not-whitelisted",
    ],
)
def test_unescaped_link_shape_still_blocks(html, source, matched):
    found = _literal_markup_findings(html, source)
    assert len(found) == 1, found
    assert found[0]["severity"] == "error"
    assert found[0]["evidence"]["matched"] == matched


def test_an_escaped_match_does_not_hide_a_later_real_link():
    found = _literal_markup_findings(
        "<p>handlers['get'](req, resp) and then "
        "[text](url with space) here.</p>",
        "handlers!['get'](req, resp) and then "
        "[text](url with space) here.",
    )
    assert len(found) == 1, found
    assert found[0]["evidence"]["matched"] == "[text](url with space)"


def test_an_escaped_match_does_not_hide_an_overlapping_real_link():
    """The scan resumes one character after a skipped match, not at its
    end: the skipped `['a' and [docs](http://x y)` (its label class
    accepts `[`, and the source escapes that whole bracket shape)
    contains a real link."""
    found = _literal_markup_findings(
        "<p>x['a' and [docs](http://x y)</p>",
        "x!['a' and [docs](http://x y)",
    )
    assert len(found) == 1, found
    assert found[0]["evidence"]["matched"] == "[docs](http://x y)"


def test_one_escaped_occurrence_whitelists_one_render_match():
    found = _literal_markup_findings(
        "<p>a [0](u v) b [0](u v)</p>", "a![0](u v) b [0](u v)"
    )
    assert len(found) == 1, found
    assert found[0]["evidence"]["matched"] == "[0](u v)"


@pytest.mark.parametrize(
    "source",
    [
        "{{{\nx![0](u v)\n}}}\ntext [0](u v)",
        "`x![0](u v)` text [0](u v)",
        "```\nx![0](u v)\n```\ntext [0](u v)",
    ],
    ids=["tracwiki-block", "backtick-span", "markdown-fence"],
)
def test_an_escape_in_code_does_not_whitelist_prose(source):
    found = _literal_markup_findings("<p>text [0](u v)</p>", source)
    assert len(found) == 1, found


@pytest.mark.parametrize(
    "markdown, tracwiki, rendered",
    [
        # Each recorded render applies Trac's escape semantics: the `!`
        # before a shape (or before CamelCase) is removed, `\x27\x27\x27x\x27\x27\x27` is
        # `<strong>`, a backtick span is `<code>`.
        (
            "obj['k'](arr[0](x y))",
            "obj!['k'](arr![0](x y))",
            "<p>obj['k'](arr[0](x y))</p>",
        ),
        (
            "x[0](a, FooBar)",
            "x![0](a, !FooBar)",
            "<p>x[0](a, FooBar)</p>",
        ),
        (
            "`obj`['k'](a b)",
            "`obj`!['k'](a b)",
            "<p><code>obj</code>['k'](a b)</p>",
        ),
        (
            "**x**[0](a b)",
            "\x27\x27\x27x\x27\x27\x27![0](a b)",
            "<p><strong>x</strong>[0](a b)</p>",
        ),
        (
            "caf\u00e9[0](a b)",
            "caf\u00e9![0](a b)",
            "<p>caf\u00e9[0](a b)</p>",
        ),
        # Trac keeps an inner `!` before a non-shape bracket.
        (
            "x['a'](b ![c] d)",
            "x!['a'](b ![c] d)",
            "<p>x['a'](b ![c] d)</p>",
        ),
    ],
    ids=[
        "nested-call",
        "camelcase-in-destination",
        "after-code-span",
        "after-strong",
        "after-non-ascii",
        "inner-bang-kept",
    ],
)
def test_converter_escaped_shapes_pass_the_gate(
    markdown, tracwiki, rendered
):
    """End to end: the converter's output is the expected stored form,
    and with Trac's render of it the gate has nothing to block."""
    from trac_mcp_server.converters.markdown_to_tracwiki import (
        markdown_to_tracwiki,
    )
    from trac_mcp_server.preview.gate import classify

    assert markdown_to_tracwiki(markdown) == tracwiki
    warnings = build_warnings(
        markdown,
        tracwiki,
        extract_facts(rendered),
        probes={},
        check_targets=False,
        source_format="markdown",
    )
    blocking, _ = classify(warnings)
    assert blocking == [], blocking


@pytest.mark.parametrize(
    "markdown, tracwiki, rendered",
    [
        (
            "[text](http://x)![b](bad url.png)",
            "[http://x text]![b](bad url.png)",
            '<p><a class="ext-link" href="http://x">text</a>'
            "[b](bad url.png)</p>",
        ),
        # What the converter makes of a linked badge followed by a
        # failed image: the image's `[cov](bad u)` still reaches the
        # check, and blocks.
        (
            "[![CI](u)](l)![cov](bad u)",
            "[[Image(u, link=wiki:l, alt=CI)]]![cov](bad u)",
            '<p><a href="/wiki/l"><img src="u" /></a>[cov](bad u)</p>',
        ),
    ],
    ids=["after-converted-link", "after-linked-badge"],
)
def test_failed_image_after_a_link_still_blocks_end_to_end(
    markdown, tracwiki, rendered
):
    from trac_mcp_server.converters.markdown_to_tracwiki import (
        markdown_to_tracwiki,
    )
    from trac_mcp_server.preview.gate import classify

    assert markdown_to_tracwiki(markdown) == tracwiki
    warnings = build_warnings(
        markdown,
        tracwiki,
        extract_facts(rendered),
        probes={},
        check_targets=False,
        source_format="markdown",
    )
    blocking, _ = classify(warnings)
    assert [w["code"] for w in blocking] == ["literal_markup_in_render"]


def test_markdown_image_that_did_not_convert_still_blocks():
    """End to end: the converter stores `![alt](my image.png)` as typed,
    Trac eats the `!` and shows `[alt](my image.png)` (recorded render),
    and the gate refuses it."""
    from trac_mcp_server.converters.markdown_to_tracwiki import (
        markdown_to_tracwiki,
    )
    from trac_mcp_server.preview.gate import classify

    markdown = "![alt](my image.png) and"
    tracwiki = markdown_to_tracwiki(markdown)
    assert tracwiki == "![alt](my image.png) and"
    warnings = build_warnings(
        markdown,
        tracwiki,
        extract_facts("<p>[alt](my image.png) and</p>"),
        probes={},
        check_targets=False,
        source_format="markdown",
    )
    blocking, _ = classify(warnings)
    assert [w["code"] for w in blocking] == ["literal_markup_in_render"]


def test_inner_escape_prose_converts_and_passes_the_gate():
    """`handlers['get'](req[0], resp)` converts with an escape inside the
    span too (`req![0]`), and Trac shows both as text."""
    from trac_mcp_server.converters.markdown_to_tracwiki import (
        markdown_to_tracwiki,
    )
    from trac_mcp_server.preview.gate import classify

    markdown = "handlers['get'](req[0], resp)"
    tracwiki = markdown_to_tracwiki(markdown)
    assert tracwiki == "handlers!['get'](req![0], resp)"
    warnings = build_warnings(
        markdown,
        tracwiki,
        extract_facts("<p>handlers['get'](req[0], resp)</p>"),
        probes={},
        check_targets=False,
        source_format="markdown",
    )
    blocking, _ = classify(warnings)
    assert blocking == [], blocking


def test_first_literal_link_match_takes_prose_and_source():
    """The entry point a store sweep replays: (prose, tracwiki)."""
    from trac_mcp_server.preview.checks import first_literal_link_match

    prose = "handlers['get'](req, resp) and [t](u v)"
    source = "handlers!['get'](req, resp) and [t](u v)"
    match = first_literal_link_match(prose, source)
    assert match is not None and match.group(0) == "[t](u v)"
    assert first_literal_link_match("no link here", "") is None
    assert first_literal_link_match(prose, "") is not None


def test_escaped_code_like_prose_converts_and_passes_the_gate():
    """End to end: the converter escapes the shape (#241), Trac renders
    it as plain text (recorded render below), and the gate lets it by."""
    from trac_mcp_server.converters.markdown_to_tracwiki import (
        markdown_to_tracwiki,
    )
    from trac_mcp_server.preview.gate import classify

    tracwiki = markdown_to_tracwiki("handlers['get'](req, resp) ok.")
    assert tracwiki == "handlers!['get'](req, resp) ok."
    rendered = "<p>\nhandlers['get'](req, resp) ok.\n</p>\n"
    warnings = build_warnings(
        "handlers['get'](req, resp) ok.",
        tracwiki,
        extract_facts(rendered),
        probes={},
        check_targets=False,
        source_format="markdown",
    )
    blocking, _ = classify(warnings)
    assert blocking == [], blocking


# ---------------------------------------------------------------------
# Ticket #113: `attachment:` links in a pre-write render.
#
# Measured on the live server: `wiki.wikiToHtml` has no page/ticket
# context, so EVERY `attachment:` form renders as `<a class="missing
# attachment">LABEL</a>` with no href -- `[attachment:x.jpg label]`
# -> `<a class="missing attachment">label</a>`, bare `attachment:x.jpg`
# -> `<a class="missing attachment">attachment:x.jpg</a>`. A fully
# qualified `attachment:FILE:wiki:PAGE` resolves when that attachment
# exists and stays `missing attachment` when it does not.
# ---------------------------------------------------------------------

_MISSING_ATTACHMENT = '<a class="missing attachment">{}</a>'


def _attachment_findings(
    source, html, attachment_names, code="missing_local_target"
):
    kwargs = {}
    if attachment_names is not ...:
        kwargs["attachment_names"] = attachment_names
    return [
        w
        for w in build_warnings(
            None,
            source,
            extract_facts(html),
            probes={},
            check_targets=False,
            source_format="tracwiki",
            **kwargs,
        )
        if w["code"] == code
    ]


def test_113_present_bare_attachment_link_is_not_an_error():
    found = _attachment_findings(
        "See [attachment:x.jpg label] here.",
        "<p>See " + _MISSING_ATTACHMENT.format("label") + " here.</p>",
        frozenset({"x.jpg"}),
    )
    assert found == []


def test_113_present_bare_autolinked_attachment_is_not_an_error():
    found = _attachment_findings(
        "See attachment:x.jpg here.",
        "<p>See "
        + _MISSING_ATTACHMENT.format("attachment:x.jpg")
        + " here.</p>",
        frozenset({"x.jpg"}),
    )
    assert found == []


def test_113_absent_from_an_empty_list_stays_an_error():
    found = _attachment_findings(
        "See [attachment:x.jpg label] here.",
        "<p>See " + _MISSING_ATTACHMENT.format("label") + " here.</p>",
        frozenset(),
    )
    assert len(found) == 1
    assert found[0]["severity"] == "error"


def test_113_no_context_is_todays_behaviour():
    """`attachment_names=None` (the default) is no context: the anchor
    stays an error, exactly as before the parameter existed."""
    html = (
        "<p>See " + _MISSING_ATTACHMENT.format("label") + " here.</p>"
    )
    source = "See [attachment:x.jpg label] here."
    for names in (None, ...):
        found = _attachment_findings(source, html, names)
        assert len(found) == 1, names
        assert found[0]["severity"] == "error"


def test_113_only_the_attached_file_is_cleared():
    found = _attachment_findings(
        "[attachment:x.jpg a] and [attachment:y.jpg b]",
        "<p>"
        + _MISSING_ATTACHMENT.format("a")
        + " and "
        + _MISSING_ATTACHMENT.format("b")
        + "</p>",
        frozenset({"x.jpg"}),
    )
    assert len(found) == 1
    assert found[0]["severity"] == "error"


def test_113_two_tokens_for_one_present_file_clear_two_anchors():
    found = _attachment_findings(
        "[attachment:x.jpg a] [attachment:x.jpg b]",
        "<p>"
        + _MISSING_ATTACHMENT.format("a")
        + _MISSING_ATTACHMENT.format("b")
        + "</p>",
        frozenset({"x.jpg"}),
    )
    assert found == []


def test_113_three_anchors_two_tokens_leaves_one_error():
    """The budget is counted per token and never over-clears."""
    found = _attachment_findings(
        "[attachment:x.jpg a] [attachment:x.jpg b]",
        "<p>"
        + _MISSING_ATTACHMENT.format("a")
        + _MISSING_ATTACHMENT.format("b")
        + _MISSING_ATTACHMENT.format("c")
        + "</p>",
        frozenset({"x.jpg"}),
    )
    assert len(found) == 1


def test_113_qualified_form_never_draws_on_the_budget():
    """Trac resolves the qualified form itself, so a `missing` render
    of it is a genuinely missing attachment -- even though the same
    filename is attached to the page being written."""
    found = _attachment_findings(
        "See [attachment:x.jpg:wiki:Page label] here.",
        "<p>See " + _MISSING_ATTACHMENT.format("label") + " here.</p>",
        frozenset({"x.jpg"}),
    )
    assert len(found) == 1
    assert found[0]["severity"] == "error"


def test_113_bare_tokens_in_code_are_not_counted():
    html = "<p>" + _MISSING_ATTACHMENT.format("label") + "</p>"
    names = frozenset({"x.jpg"})
    for source in (
        "`[attachment:x.jpg label]` and [attachment:z.jpg label]",
        "```\n[attachment:x.jpg label]\n```\n[attachment:z.jpg label]",
    ):
        found = _attachment_findings(source, html, names)
        assert len(found) == 1, source


def test_113_a_missing_wiki_anchor_is_untouched():
    html = (
        '<p><a class="missing wiki" href="http://h/p/wiki/NoSuchPage">'
        "NoSuchPage</a></p>"
    )
    found = _attachment_findings(
        "[[NoSuchPage]]", html, frozenset({"NoSuchPage", "x.jpg"})
    )
    assert len(found) == 1
    assert found[0]["severity"] == "error"


_QUALIFIED_ATTACHMENT_HTML = (
    '<a class="attachment" href="http://h/p/attachment/wiki/'
    'b-node/bench/SonoffS31/x.jpg">label</a>'
)


def test_113_qualified_attachment_is_not_an_unconfigured_prefix():
    found = _attachment_findings(
        "[attachment:x.jpg:wiki:b-node/bench/SonoffS31 label]",
        f"<p>{_QUALIFIED_ATTACHMENT_HTML}</p>",
        frozenset(),
        code="unconfigured_intertrac_prefix",
    )
    assert found == []


def test_113_a_real_unconfigured_prefix_still_warns_beside_one():
    source = (
        "[attachment:x.jpg:wiki:b-node/bench/SonoffS31 label] "
        "and foo:wiki:Page"
    )
    found = _attachment_findings(
        source,
        f"<p>{_QUALIFIED_ATTACHMENT_HTML} and foo:wiki:Page</p>",
        frozenset(),
        code="unconfigured_intertrac_prefix",
    )
    assert len(found) == 1
    assert "foo:wiki:Page" in str(found[0])
    assert "x.jpg" not in str(found[0]["evidence"])


def test_113_a_real_unconfigured_prefix_still_warns_alone():
    found = _attachment_findings(
        "See foo:wiki:Page here.",
        "<p>See foo:wiki:Page here.</p>",
        None,
        code="unconfigured_intertrac_prefix",
    )
    assert len(found) == 1


# ---------------------------------------------------------------------
# Ticket #113, review fixes.
# ---------------------------------------------------------------------


def test_113_backtracking_cannot_turn_a_qualified_form_into_a_bare_one():
    """`attachment:ab:wiki:Page` must not be read as the bare token
    `attachment:a` by backtracking the filename one character."""
    found = _attachment_findings(
        "[attachment:ab:wiki:Page l]",
        "<p>" + _MISSING_ATTACHMENT.format("l") + "</p>",
        frozenset({"a"}),
    )
    assert len(found) == 1
    assert found[0]["severity"] == "error"


def test_113_an_escaped_token_is_not_counted():
    """`!attachment:ok.jpg` renders as plain text -- no anchor -- so it
    must not spend the budget the unescaped token's anchor needs."""
    found = _attachment_findings(
        "!attachment:ok.jpg and attachment:gone.jpg",
        "<p>attachment:ok.jpg and "
        + _MISSING_ATTACHMENT.format("attachment:gone.jpg")
        + "</p>",
        frozenset({"ok.jpg"}),
    )
    assert len(found) == 1


@pytest.mark.parametrize(
    "source",
    [
        "See attachment:x.jpg.",
        "(attachment:x.jpg)",
        "attachment:x.jpg,",
        "attachment:x.jpg: the picture",
        "Is it attachment:x.jpg?",
        "[attachment:x.jpg label]",
    ],
)
def test_113_trailing_punctuation_is_not_part_of_the_filename(source):
    found = _attachment_findings(
        source,
        "<p>" + _MISSING_ATTACHMENT.format("attachment:x.jpg") + "</p>",
        frozenset({"x.jpg"}),
    )
    assert found == [], source


def test_113_a_prefix_glued_to_an_attachment_link_still_warns():
    """`(attachment:x.jpg,foo:wiki:Page)`: only the attachment token is
    Trac's; `foo:wiki:Page` is a real unconfigured prefix."""
    found = _attachment_findings(
        "(attachment:x.jpg,foo:wiki:Page)",
        "<p>("
        + _MISSING_ATTACHMENT.format("attachment:x.jpg")
        + ",foo:wiki:Page)</p>",
        frozenset({"x.jpg"}),
        code="unconfigured_intertrac_prefix",
    )
    assert len(found) == 1
    assert "foo:wiki:Page" in str(found[0])


def test_113_a_qualified_attachment_in_parentheses_is_fully_blanked():
    found = _attachment_findings(
        "(attachment:x.jpg:wiki:b-node/bench/SonoffS31)",
        f"<p>({_QUALIFIED_ATTACHMENT_HTML})</p>",
        frozenset(),
        code="unconfigured_intertrac_prefix",
    )
    assert found == []


# ---------------------------------------------------------------------
# Ticket #115: a code span before a closing `'''` breaks the bold and
# the render reports clean.
#
# The HTML below is what Trac rendered for the ticket's two real
# sources (copied from the ticket body), not a hand-built guess. The
# severity is `warning`: a store sweep of 1,020 documents found
# legitimate hits for every pattern (pages that document `'''bold'''`
# or a literal backtick), so none can be a blocking `error` (#64's
# column; Rules/testing/RecallGateEveryTightening).
# ---------------------------------------------------------------------


def _broken_inline(html: str) -> list[dict]:
    return [
        w
        for w in build_warnings(
            None,
            "",
            extract_facts(html),
            probes={},
            check_targets=False,
        )
        if w["code"] == "broken_inline_markup_in_render"
    ]


def test_code_span_swallowing_the_closing_bold_quotes_is_flagged():
    """The ticket's first source: the span's content ends in `''''`
    and the bold flips for the rest of the bullet."""
    found = _broken_inline(
        "<li><strong>Contact point <code>telegram-operator'''' "
        "(type Telegram, bot </code>@nerpa_alerts_bot`, the chat)."
        "</strong>default<strong> now routes</strong></li>"
    )
    kinds = {w["evidence"]["pattern"] for w in found}
    assert "code_span_with_quote_run" in kinds, found
    assert "backtick_in_prose" in kinds, found
    assert all(w["severity"] == "warning" for w in found)


def test_empty_code_element_is_flagged():
    """The ticket's related shape: a span cut in two."""
    found = _broken_inline(
        "<p><code>…</code>telegram-operator<code></code></p>"
    )
    assert [w["evidence"]["pattern"] for w in found] == [
        "empty_code_span"
    ]


def test_quote_run_left_as_text_is_flagged():
    found = _broken_inline("<p>The word '''bold'' stayed literal.</p>")
    assert [w["evidence"]["pattern"] for w in found] == [
        "quote_run_in_prose"
    ]


@pytest.mark.parametrize(
    "html",
    [
        # A page documenting the syntax: balanced, opens with quotes.
        "<p>Write <code>'''bold'''</code> or <code>''italic''</code>."
        "</p>",
        # A backtick and a quote run inside a code BLOCK are code.
        "<pre class=\"wiki\">a ` b '''c'''</pre><p>clean prose</p>",
        # An apostrophe pair is not a run.
        "<p>It's the user's choice.</p>",
        # Empty-string literals are code, not a swallowed bold (the
        # #115 review): two quotes mid-span or at the end of a span.
        "<p>Set <code>name = ''</code> and <code>O''Brien</code>.</p>",
        # A <code> inside a <pre> is a code block, not an inline span.
        "<pre><code>x = '''y'''.strip()</code></pre><p>ok</p>",
        "<pre><code></code></pre><p>ok</p>",
        # A lone ``` is the Markdown-fence error's, not this check's.
        "<p>A stray fence ``` in prose.</p>",
        # A well-formed render.
        "<p><strong>Contact point:</strong> <code>telegram-operator"
        "</code></p>",
    ],
)
def test_legitimate_shapes_stay_silent_for_broken_inline_markup(html):
    assert _broken_inline(html) == []


def test_broken_inline_markup_is_advisory_not_blocking():
    from trac_mcp_server.preview.gate import BLOCKING_CODES

    assert "broken_inline_markup_in_render" not in BLOCKING_CODES


def test_blank_code_span_and_quote_count_message():
    """Review findings on #115: a whitespace-only span is empty too, and
    the quote-run message reports how many quotes, not a garbled
    quoted string."""
    blank = _broken_inline("<p><code> </code>x</p>")
    assert [w["evidence"]["pattern"] for w in blank] == [
        "empty_code_span"
    ]
    run = _broken_inline("<p>word ''' bold stayed</p>")
    assert "3 quotes" in run[0]["message"], run[0]["message"]


# ---------------------------------------------------------------------
# Ticket #163: a short link whose target Trac extended with the text
# after it, in the two places the gate fell short.
#
# (a) The LOCAL forms (`ticket:12's`, `wiki:WikiStart's`) were refused
# as `missing_local_target` -- "does not exist on this instance" -- when
# ticket 12 and the page both exist, so the obvious retry changed the
# target instead of ending the link before the suffix.
# (b) `auto_pm:#3/#4` was not a captured tail to the href check, which
# read only the LAST path segment of the dispatcher href; on a local
# dispatcher it was instead misdiagnosed as a missing `wiki:` realm.
#
# Every fixture row was rendered on /trac_mcp_server (2026-11-06).
# ---------------------------------------------------------------------


def _warnings_for(name, **kwargs):
    markdown_source, tracwiki, facts, source_format = _load(name)
    return build_warnings(
        markdown_source,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format=source_format,
        **kwargs,
    )


def _only(name, code, **kwargs):
    found = [
        w for w in _warnings_for(name, **kwargs) if w["code"] == code
    ]
    assert len(found) == 1, (name, code, found)
    return found[0]


ROW163_SUGGESTIONS = [
    (
        "row163a_ticket_possessive_local",
        "local_target_captured_tail",
        "#12's",
    ),
    (
        "row163b_ticket_hyphen_local",
        "local_target_captured_tail",
        "#12-ish",
    ),
    (
        "row163c_wiki_possessive_local",
        "local_target_captured_tail",
        "[[WikiStart]]'s",
    ),
    (
        "row163d_intertrac_slash_tail",
        "intertrac_target_captured_punctuation",
        "[auto_pm:#3 #3]/[auto_pm:#4 #4]",
    ),
    (
        "row163e_intertrac_dash_range",
        "intertrac_target_captured_punctuation",
        "[auto_pm:#3 #3]-[auto_pm:#5 #5]",
    ),
]


@pytest.mark.parametrize("row,code,expected", ROW163_SUGGESTIONS)
def test_row163_suggestion(row, code, expected):
    """Each seeded row names its code AND carries the exact fix. Every
    string here was rendered through the live daemon and came back with
    zero warnings (the silent controls, rows 163j-163l, are those
    renders)."""
    found = _only(row, code, local_intertrac_bases=_LOCAL_BASE)
    assert found["severity"] == "error"
    assert found["evidence"]["suggestion"] == expected


@pytest.mark.parametrize(
    "row",
    [
        "row163a_ticket_possessive_local",
        "row163b_ticket_hyphen_local",
        "row163c_wiki_possessive_local",
    ],
)
def test_local_captured_tail_replaces_missing_local_target(row):
    """INSTEAD of, not alongside: one diagnosis per anchor."""
    codes = [w["code"] for w in _warnings_for(row)]
    assert codes == ["local_target_captured_tail"], codes


def test_local_captured_tail_evidence_ticket():
    found = _only(
        "row163a_ticket_possessive_local", "local_target_captured_tail"
    )
    ev = found["evidence"]
    assert ev["token"] == "ticket:12"
    assert ev["resolved_as"] == "ticket:12's"
    assert ev["text"] == "ticket:12's"
    assert ev["href"] is None


def test_local_captured_tail_evidence_wiki():
    found = _only(
        "row163c_wiki_possessive_local", "local_target_captured_tail"
    )
    ev = found["evidence"]
    assert ev["token"] == "wiki:WikiStart"
    assert ev["resolved_as"] == "wiki:WikiStart's"
    assert ev["text"] == "wiki:WikiStart's"
    assert ev["href"].endswith("/trac_mcp_server/wiki/WikiStart's")


@pytest.mark.parametrize(
    "row,meant",
    [
        ("row163a_ticket_possessive_local", "if you meant ticket 12"),
        ("row163b_ticket_hyphen_local", "if you meant ticket 12"),
        (
            "row163c_wiki_possessive_local",
            "if you meant page WikiStart",
        ),
    ],
)
def test_local_captured_tail_message_is_shape_only(row, meant):
    """Ticket #163 design call: no probe of the stem. The message says
    "if you meant X" and never asserts X exists, and it tells the
    writer to end the link before the suffix."""
    message = _only(row, "local_target_captured_tail")["message"]
    assert meant in message, message
    assert "end the link before" in message, message
    assert "does not exist" not in message, message
    assert "exists" not in message, message


@pytest.mark.parametrize(
    "row",
    [
        "row163f_ticket_comment_fragment",
        "row163g_wiki_hyphen_page",
        "row163h_bracket_ticket_label",
        "row163i_bracket_wiki_possessive",
    ],
)
def test_row163_recall_stays_missing_local_target(row):
    """The writer typed the whole target (a `#comment:` fragment, a
    hyphenated page, a label, a bracket), so Trac did not extend it and
    the old diagnosis is the right one."""
    codes = [w["code"] for w in _warnings_for(row)]
    assert codes == ["missing_local_target"], codes


def test_local_captured_tail_is_blocking():
    """Same refusal as before for the same anchors: severity error, and
    entered in the inventory."""
    from trac_mcp_server.preview.gate import BLOCKING_CODES

    assert "local_target_captured_tail" in BLOCKING_CODES


def _missing_anchor_warnings(html):
    return build_warnings(
        None,
        "",
        extract_facts(html),
        probes={},
        check_targets=False,
        source_format="tracwiki",
    )


@pytest.mark.parametrize(
    "html,code,suggestion",
    [
        # `WikiStart's/Sub`: the tail runs from the apostrophe.
        (
            '<p><a class="missing wiki" '
            'href="http://h/p/wiki/WikiStart\'s/Sub" '
            'rel="nofollow">wiki:WikiStart\'s/Sub</a></p>',
            "local_target_captured_tail",
            "[[WikiStart]]'s/Sub",
        ),
        # A ticket tail starting with punctuation other than `'`/`-`.
        (
            '<p><a class="missing ticket">ticket:12/13</a></p>',
            "local_target_captured_tail",
            "#12/13",
        ),
        # Tail starts alphanumeric or `_`: a different, longer token.
        (
            '<p><a class="missing ticket">ticket:12abc</a></p>',
            "missing_local_target",
            None,
        ),
        (
            '<p><a class="missing ticket">ticket:12_x</a></p>',
            "missing_local_target",
            None,
        ),
        # `?` and `#` are Trac's own query and fragment separators.
        (
            '<p><a class="missing ticket">ticket:12?format=x</a></p>',
            "missing_local_target",
            None,
        ),
        (
            '<p><a class="missing ticket">'
            "ticket:99999#comment:1</a></p>",
            "missing_local_target",
            None,
        ),
        # No ticket number at all.
        (
            '<p><a class="missing ticket">ticket:abc\'s</a></p>',
            "missing_local_target",
            None,
        ),
        # Apostrophe not followed by a letter, or with an empty stem.
        (
            '<p><a class="missing wiki" href="http://h/p/wiki/Foo\'1" '
            'rel="nofollow">wiki:Foo\'1</a></p>',
            "missing_local_target",
            None,
        ),
        (
            '<p><a class="missing wiki" href="http://h/p/wiki/\'s" '
            'rel="nofollow">wiki:\'s</a></p>',
            "missing_local_target",
            None,
        ),
        # Hyphen and slash are page characters.
        (
            '<p><a class="missing wiki" '
            'href="http://h/p/wiki/Projects/trac-mcp-server" '
            'rel="nofollow">wiki:Projects/trac-mcp-server</a></p>',
            "missing_local_target",
            None,
        ),
        # Text is not `wiki:` + the page name (labelled form).
        (
            '<p><a class="missing wiki" href="http://h/p/wiki/Foo\'s" '
            'rel="nofollow">some label</a></p>',
            "missing_local_target",
            None,
        ),
        # A missing anchor that is neither ticket nor wiki.
        (
            '<p><a class="missing attachment">ticket:12\'s</a></p>',
            "missing_local_target",
            None,
        ),
    ],
)
def test_local_captured_tail_shape_boundaries(html, code, suggestion):
    warnings = _missing_anchor_warnings(html)
    assert [w["code"] for w in warnings] == [code], warnings
    assert warnings[0]["evidence"].get("suggestion") == suggestion


def test_local_captured_tail_does_not_disturb_the_incidental_budget():
    """An auto-linked CamelCase word still downgrades exactly as before:
    only the final `missing_local_target` append is affected."""
    codes = [
        w["code"] for w in _warnings_for("row79a_bare_prose_camelcase")
    ]
    assert "incidental_wiki_autolink" in codes
    assert "local_target_captured_tail" not in codes


def test_local_captured_tail_needs_no_source_in_verify():
    """`build_verify_warnings` passes `tracwiki=""` when no source could
    be paired: the new code needs no source, unlike the downgrade."""
    _, _, facts, _ = _load("row163a_ticket_possessive_local")
    codes = [
        w["code"]
        for w in build_verify_warnings(
            "", facts, probes={}, check_targets=False
        )
    ]
    assert codes == ["local_target_captured_tail"]


@pytest.mark.parametrize("row", [r for r, _, _ in ROW163_SUGGESTIONS])
def test_row163_both_assemblers_agree(row):
    _, tracwiki, facts, _ = _load(row)
    direct = build_warnings(
        None,
        tracwiki,
        facts,
        probes={},
        check_targets=False,
        source_format="tracwiki",
    )
    via_verify = build_verify_warnings(
        tracwiki, facts, probes={}, check_targets=False
    )
    assert direct == via_verify


def test_intertrac_slash_tail_is_captured_not_a_missing_realm():
    """Ticket #163 (b): `auto_pm:#3/#4` dispatches on `#3/#4`, a captured
    tail. With a LOCAL base supplied (so the realm check is live) it
    must be that one diagnosis, not also "insert wiki:"."""
    codes = [
        w["code"]
        for w in _warnings_for(
            "row163d_intertrac_slash_tail",
            local_intertrac_bases=_LOCAL_BASE,
        )
        if w["code"] != "target_check_disabled"
    ]
    assert codes == ["intertrac_target_captured_punctuation"], codes


def test_intertrac_slash_tail_is_captured_on_an_off_host_prefix():
    """Without a local base the realm check is gated off (the shape of
    the filed `rookery:#3/#4`), and the captured tail still fires."""
    codes = [
        w["code"]
        for w in _warnings_for("row163d_intertrac_slash_tail")
        if w["code"] != "target_check_disabled"
    ]
    assert codes == ["intertrac_target_captured_punctuation"], codes


def test_intertrac_slash_tail_evidence():
    ev = _only(
        "row163d_intertrac_slash_tail",
        "intertrac_target_captured_punctuation",
    )["evidence"]
    assert ev["token"] == "auto_pm:#3"
    assert ev["resolved_as"] == "auto_pm:#3/#4"


def test_wiki_realm_slashed_target_is_not_a_captured_tail():
    """Row 86's `wiki%3ARules/trac/...` and the realm-less forms start
    with no `#N`, so widening the href capture leaves them alone."""
    codes = _row86_codes(_LOCAL_BASE)
    assert "intertrac_target_captured_punctuation" not in codes
    assert "missing_intertrac_realm" in codes


@pytest.mark.parametrize(
    "token,tail,expected",
    [
        ("auto_pm:#87", "'s", "[auto_pm:#87 #87]'s"),
        ("auto_pm:#87", "-ish", "[auto_pm:#87 #87]-ish"),
        ("auto_pm:#3", "-#5", "[auto_pm:#3 #3]-[auto_pm:#5 #5]"),
        ("auto_pm:#3", "/#4", "[auto_pm:#3 #3]/[auto_pm:#4 #4]"),
        (
            "auto_pm:#3",
            "/#4/#5",
            "[auto_pm:#3 #3]/[auto_pm:#4 #4]/[auto_pm:#5 #5]",
        ),
        (
            "auto_pm:#3",
            "-#5/#6",
            "[auto_pm:#3 #3]-[auto_pm:#5 #5]/[auto_pm:#6 #6]",
        ),
        # A tail holding `#` in any shape but the measured `[-/]#N`
        # chain gets no suggestion: a bracket form we cannot vouch for
        # is worse than none (review fixes, ticket #163).
        ("auto_pm:#3", "/#x", None),
        ("auto_pm:#3", "-x#12", None),
        ("auto_pm:#3", "/#5abc", None),
        ("auto_pm:#3", "-#5x", None),
        ("auto_pm:#3", "#5", None),
        ("auto_pm:#3", "", None),
        ("nocolon", "'s", None),
        ("auto_pm:", "'s", None),
    ],
)
def test_bracket_form_for_captured_token(token, tail, expected):
    from trac_mcp_server.preview.checks import (
        _bracket_form_for_captured_token,
    )

    assert _bracket_form_for_captured_token(token, tail) == expected


# ---------------------------------------------------------------------
# Ticket #163 review fixes.
# ---------------------------------------------------------------------


def _pragma_warnings(html, *allowed, local_intertrac_bases=frozenset()):
    """`build_warnings` over `html` with one `allow` pragma per code, so
    only the pragma filter differs between the cases below."""
    tracwiki = "".join(
        f"preview-checks: allow {code}\n" for code in allowed
    )
    return [
        w
        for w in build_warnings(
            None,
            tracwiki + "x\n",
            extract_facts(html),
            probes={},
            check_targets=False,
            source_format="tracwiki",
            local_intertrac_bases=local_intertrac_bases,
        )
        if w["code"] != "target_check_disabled"
    ]


_TICKET_POSSESSIVE_HTML = (
    '<p><a class="missing ticket">ticket:12\'s</a></p>'
)
_WIKI_POSSESSIVE_HTML = (
    '<p><a class="missing wiki" href="http://h/p/wiki/WikiStart\'s" '
    'rel="nofollow">wiki:WikiStart\'s</a></p>'
)


def _html_for_row(name):
    return (FIXTURES_DIR / f"{name}.html").read_text()


@pytest.mark.parametrize(
    "html",
    [_TICKET_POSSESSIVE_HTML, _WIKI_POSSESSIVE_HTML],
)
def test_old_missing_local_target_pragma_still_passes_a_captured_tail(
    html,
):
    """`allow missing_local_target` let `ticket:12's` through before
    #163 renamed the finding; the new code carries `replaces_code` so
    the same pragma still does."""
    assert _pragma_warnings(html) != []
    assert _pragma_warnings(html, "missing_local_target") == []


@pytest.mark.parametrize(
    "html", [_TICKET_POSSESSIVE_HTML, _WIKI_POSSESSIVE_HTML]
)
def test_new_code_pragma_passes_a_local_captured_tail(html):
    assert _pragma_warnings(html, "local_target_captured_tail") == []


def test_local_captured_tail_names_the_code_it_replaces():
    warnings = _missing_anchor_warnings(_TICKET_POSSESSIVE_HTML)
    assert warnings[0]["evidence"]["replaces_code"] == (
        "missing_local_target"
    )


@pytest.mark.parametrize("local", [frozenset(), _LOCAL_BASE])
def test_old_realm_pragma_still_passes_a_slash_tail(local):
    """Before #163 `auto_pm:#3/#4` was `missing_intertrac_realm` on a
    local base and silent off-host; `allow missing_intertrac_realm`
    reproduces the old pass in both."""
    html = _html_for_row("row163d_intertrac_slash_tail")
    assert _pragma_warnings(html, local_intertrac_bases=local) != []
    assert (
        _pragma_warnings(
            html,
            "missing_intertrac_realm",
            local_intertrac_bases=local,
        )
        == []
    )


def test_slash_tail_names_the_code_it_replaces():
    ev = _only(
        "row163d_intertrac_slash_tail",
        "intertrac_target_captured_punctuation",
    )["evidence"]
    assert ev["replaces_code"] == "missing_intertrac_realm"


def test_own_code_pragma_still_passes_a_slash_tail():
    html = _html_for_row("row163d_intertrac_slash_tail")
    assert (
        _pragma_warnings(
            html,
            "intertrac_target_captured_punctuation",
            local_intertrac_bases=_LOCAL_BASE,
        )
        == []
    )


def test_realm_pragma_does_not_pass_a_dash_tail():
    """A `-` tail was `intertrac_target_captured_punctuation` before
    #163 too, so the realm pragma never covered it and must not now."""
    html = _html_for_row("row163e_intertrac_dash_range")
    codes = [
        w["code"]
        for w in _pragma_warnings(
            html,
            "missing_intertrac_realm",
            local_intertrac_bases=_LOCAL_BASE,
        )
    ]
    assert codes == ["intertrac_target_captured_punctuation"], codes


def test_dash_tail_carries_no_replaces_code():
    ev = _only(
        "row163e_intertrac_dash_range",
        "intertrac_target_captured_punctuation",
    )["evidence"]
    assert "replaces_code" not in ev


def test_wiki_surname_apostrophe_is_a_missing_page_not_a_tail():
    """`O'Brien`: the `'` is followed by a capital, so it is part of the
    page name, not a possessive."""
    html = (
        '<p><a class="missing wiki" href="http://h/p/wiki/O\'Brien" '
        'rel="nofollow">wiki:O\'Brien</a></p>'
    )
    warnings = _missing_anchor_warnings(html)
    assert [w["code"] for w in warnings] == ["missing_local_target"]


@pytest.mark.parametrize(
    "tail", ["'s", "'t", "'ll", "'re", "'ve", "'d"]
)
def test_wiki_contraction_tails_are_still_captured(tail):
    html = (
        f'<p><a class="missing wiki" href="http://h/p/wiki/Foo{tail}" '
        f'rel="nofollow">wiki:Foo{tail}</a></p>'
    )
    warnings = _missing_anchor_warnings(html)
    assert [w["code"] for w in warnings] == [
        "local_target_captured_tail"
    ]
    assert warnings[0]["evidence"]["suggestion"] == f"[[Foo]]{tail}"


@pytest.mark.parametrize(
    "text", ["ticket:12:5", "ticket:12.5", "ticket:12,5", "ticket:12(x"]
)
def test_ticket_tail_outside_the_rendered_shapes_stays_missing(text):
    """Only `-`, `/` and `'`+letter tails were rendered live; any other
    punctuation after the number is not vouched for."""
    html = f'<p><a class="missing ticket">{text}</a></p>'
    warnings = _missing_anchor_warnings(html)
    assert [w["code"] for w in warnings] == ["missing_local_target"]


@pytest.mark.parametrize(
    "text,suggestion",
    [
        ("ticket:12-ish", "#12-ish"),
        ("ticket:12/13", "#12/13"),
        ("ticket:12's", "#12's"),
        ("ticket:12'x", "#12'x"),
    ],
)
def test_ticket_tail_in_the_rendered_shapes_is_captured(
    text, suggestion
):
    html = f'<p><a class="missing ticket">{text}</a></p>'
    warnings = _missing_anchor_warnings(html)
    assert [w["code"] for w in warnings] == [
        "local_target_captured_tail"
    ]
    assert warnings[0]["evidence"]["suggestion"] == suggestion


def test_ticket_apostrophe_then_digit_stays_missing():
    html = '<p><a class="missing ticket">ticket:12\'5</a></p>'
    warnings = _missing_anchor_warnings(html)
    assert [w["code"] for w in warnings] == ["missing_local_target"]


@pytest.mark.parametrize(
    "target", ["WikiStart's#Sec", "WikiStart's?action=x"]
)
def test_wiki_fragment_or_query_is_not_a_captured_tail(target):
    """`wiki:WikiStart's#Sec`: the href carries a fragment/query after
    the page, so the stem/tail split is not the whole story."""
    html = (
        f'<p><a class="missing wiki" href="http://h/p/wiki/{target}" '
        f'rel="nofollow">wiki:{target}</a></p>'
    )
    warnings = _missing_anchor_warnings(html)
    assert [w["code"] for w in warnings] == ["missing_local_target"]


@pytest.mark.parametrize(
    "token,tail",
    [("auto_pm:#87", "'s"), ("auto_pm:#87", "-ish")],
)
def test_bracket_form_without_hash_in_tail_is_unchanged(token, tail):
    from trac_mcp_server.preview.checks import (
        _bracket_form_for_captured_token,
    )

    assert (
        _bracket_form_for_captured_token(token, tail)
        == f"[{token} #87]{tail}"
    )


# ---------------------------------------------------------------------
# Ticket #294: the converter now escapes Trac's inline toggles in prose
# (`**` -> `!**`, `''` -> `!''`, ...). Trac shows the token as typed, so
# `literal_markup_in_render` (blocking) must not read the Markdown bold
# the author meant as text, and `quote_run_in_prose` must not read a
# quote run the source escaped as emphasis that failed to convert.
# ---------------------------------------------------------------------


def _bold_findings(html, tracwiki=""):
    return [
        w
        for w in _literal_markup_findings(html, tracwiki)
        if w["evidence"]["matched"].startswith("**")
    ]


def test_escaped_bold_is_not_literal_markup():
    assert (
        _literal_markup_findings(
            "<p>Literal **stars** here</p>", "Literal !**stars!** here"
        )
        == []
    )


def test_unescaped_bold_still_blocks():
    found = _bold_findings(
        "<p>Literal **y** here</p>", "Literal **y** here"
    )
    assert [w["evidence"]["matched"] for w in found] == ["**y**"]
    assert found[0]["severity"] == "error"


def test_with_no_source_an_escaped_looking_bold_still_blocks():
    found = _bold_findings("<p>**stars**</p>", "")
    assert [w["evidence"]["matched"] for w in found] == ["**stars**"]


def test_an_escaped_bold_does_not_hide_an_unescaped_one_beside_it():
    found = _bold_findings(
        "<p>**x** and **y**</p>", "!**x!** and **y**"
    )
    assert [w["evidence"]["matched"] for w in found] == ["**y**"]


def test_an_escape_of_other_text_does_not_whitelist_a_bold():
    found = _bold_findings(
        "<p>**x** and **y**</p>", "!**y!** and **x**"
    )
    assert [w["evidence"]["matched"] for w in found] == ["**x**"]


def test_one_escaped_occurrence_skips_one_bold_match():
    # Two escaped, three in the render: the third is reported.
    html = "<p>**x** **x** **x**</p>"
    assert _bold_findings(html, "!**x!** !**x!**") != []
    assert _bold_findings(html, "!**x!** !**x!** !**x!**") == []


def test_an_escaped_bold_with_another_escape_inside_is_skipped():
    # `a__b` is written `a!__b`; the render shows `**a__b**`.
    assert _bold_findings("<p>**a__b**</p>", "!**a!__b!**") == []


def test_an_escape_inside_code_does_not_whitelist_a_bold():
    found = _bold_findings(
        "<p>**x**</p><pre>y</pre>", "{{{\n!**x!**\n}}}\n**x**"
    )
    assert [w["evidence"]["matched"] for w in found] == ["**x**"]
    found = _bold_findings("<p>**x**</p>", "`!**x!**` and **x**")
    assert [w["evidence"]["matched"] for w in found] == ["**x**"]


def test_converted_escaped_stars_pass_the_gate_end_to_end():
    from trac_mcp_server.converters.markdown_to_tracwiki import (
        markdown_to_tracwiki,
    )
    from trac_mcp_server.preview.gate import classify

    markdown = r"Literal \*\*stars\*\* and \_\_under\_\_"
    tracwiki = markdown_to_tracwiki(markdown)
    assert tracwiki == "Literal !**stars!** and !__under!__"
    warnings = build_warnings(
        markdown,
        tracwiki,
        extract_facts("<p>Literal **stars** and __under__</p>"),
        probes={},
        check_targets=False,
        source_format="markdown",
    )
    blocking, _ = classify(warnings)
    assert blocking == [], blocking
    assert [
        w
        for w in warnings
        if w["code"] == "broken_inline_markup_in_render"
    ] == []


def _quote_run_findings(html, tracwiki=""):
    return [
        w
        for w in build_warnings(
            None,
            tracwiki,
            extract_facts(html),
            probes={},
            check_targets=False,
        )
        if w["code"] == "broken_inline_markup_in_render"
        and w["evidence"]["pattern"] == "quote_run_in_prose"
    ]


@pytest.mark.parametrize(
    "tracwiki, rendered",
    [
        ("it!''s", "it''s"),
        ("a!'''b", "a'''b"),
        ("a!'''''b", "a'''''b"),
        ("x!'''''!''y", "x'''''''y"),
        ("x!''''y", "x''''y"),
    ],
    ids=["two", "three", "five", "seven", "four"],
)
def test_an_escaped_quote_run_is_not_broken_emphasis(
    tracwiki, rendered
):
    assert _quote_run_findings(f"<p>{rendered}</p>", tracwiki) == []


def test_an_unescaped_quote_run_still_warns_beside_an_escaped_one():
    found = _quote_run_findings(
        "<p>it''s and '''bold'' stayed</p>",
        "it!''s and '''bold'' stayed",
    )
    assert len(found) == 1
    assert found[0]["severity"] == "warning"


def test_one_escaped_quote_run_skips_one_render_run():
    html = "<p>a''b c''d</p>"
    assert _quote_run_findings(html, "a!''b c!''d") == []
    assert len(_quote_run_findings(html, "a!''b c''d")) == 1


def test_a_run_length_the_source_did_not_escape_still_warns():
    # The source escaped a pair; the render holds a run of three.
    assert len(_quote_run_findings("<p>a'''b</p>", "a!''b")) == 1


def test_converted_quote_runs_pass_the_gate_end_to_end():
    from trac_mcp_server.converters.markdown_to_tracwiki import (
        markdown_to_tracwiki,
    )

    markdown = "it''s and x'''''''y and z''''w"
    tracwiki = markdown_to_tracwiki(markdown)
    assert tracwiki == "it!''s and x!'''''!''y and z!''''w"
    assert (
        _quote_run_findings(
            "<p>it''s and x'''''''y and z''''w</p>", tracwiki
        )
        == []
    )


# ---------------------------------------------------------------------
# Ticket #294 review R2: the bold decision is count-based. The stored
# TracWiki holds markup (code, links, emphasis) where the render holds
# plain text, so a span keyed on the source text never matched the
# render's key and the blocking check refused a correct write.
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "tracwiki, html",
    [
        ("a !** `x` !** b", "<p>a ** <code>x</code> ** b</p>"),
        (
            "a !** [http://u l] !** b",
            '<p>a ** <a href="/u">l</a> ** b</p>',
        ),
        ("a !** ''e'' !** b", "<p>a ** <em>e</em> ** b</p>"),
    ],
    ids=["code", "link", "emphasis"],
)
def test_an_escaped_bold_pair_around_markup_is_not_refused(
    tracwiki, html
):
    assert _bold_findings(html, tracwiki) == []


def test_converted_bold_pair_around_markup_is_not_refused():
    from trac_mcp_server.converters.markdown_to_tracwiki import (
        markdown_to_tracwiki,
    )
    from trac_mcp_server.preview.gate import classify

    for markdown, html in [
        (r"a \*\* `x` \*\* b", "<p>a ** <code>x</code> ** b</p>"),
        (
            r"a \*\* [l](http://u) \*\* b",
            '<p>a ** <a href="http://u">l</a> ** b</p>',
        ),
        (r"a \*\* *e* \*\* b", "<p>a ** <em>e</em> ** b</p>"),
    ]:
        tracwiki = markdown_to_tracwiki(markdown)
        warnings = build_warnings(
            markdown,
            tracwiki,
            extract_facts(html),
            probes={},
            check_targets=False,
            source_format="markdown",
        )
        blocking, _ = classify(warnings)
        assert blocking == [], (markdown, tracwiki, blocking)


def test_one_escaped_pair_and_one_unescaped_bold_still_refuses_either_order():
    html = "<p>**a** and **b**</p>"
    for tracwiki in ("!**a!** and **b**", "**a** and !**b!**"):
        assert len(_bold_findings(html, tracwiki)) == 1, tracwiki


def test_an_odd_escaped_token_skips_floor_half():
    # Three tokens: one pair skipped, a second match is reported.
    html = "<p>**a** **b**</p>"
    assert len(_bold_findings(html, "!**a!** !**")) == 1
    assert _bold_findings(html, "!**a!** !**b!**") == []


def test_the_evidence_names_the_match_no_escaped_span_explains():
    found = _bold_findings(
        "<p>**x** and **y**</p>", "!**x!** and **y**"
    )
    assert [w["evidence"]["matched"] for w in found] == ["**y**"]
    found = _bold_findings(
        "<p>**x** and **y**</p>", "**x** and !**y!**"
    )
    assert [w["evidence"]["matched"] for w in found] == ["**x**"]
