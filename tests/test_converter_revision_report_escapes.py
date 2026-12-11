"""`r<N>` and `{N}` in converted prose (Trac /trac_mcp_server #257).

Trac 1.6 links `r12` (changeset, `changeset.py`; log, `log.py`) and `{1}`
(report, `ticket/report.py`) anywhere in prose. Markdown has neither as
syntax, so one reaching `text()` is literal and needs Trac's `!` escape.
`text()` also gets one mistune text token at a time while Trac sees the
joined output, so adjacent text tokens are merged before they render
(`r12\\_x` arrives as `r12`, `_`, `x`).
"""

import importlib
import time

import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    convert_with_warnings,
    markdown_to_tracwiki,
)


class TestLinkedShapesAreEscaped:
    @pytest.mark.parametrize(
        "markdown, expected",
        [
            ("see r12 now", "see !r12 now"),
            ("r0", "!r0"),
            ("(r12)", "(!r12)"),
            ("-r12-", "-!r12-"),
            ("fixed in r12.", "fixed in !r12."),
            ("r1:3", "!r1:3"),
            ("r1:3/p", "!r1:3/p"),
            ("r1-3", "!r1-3"),
            ("r1,3", "!r1,3"),
            ("r12/path", "!r12/path"),
            ("{1}", "!{1}"),
            ("x{1}y", "x!{1}y"),
            ("{trac 1}", "!{trac 1}"),
            ("{trac1}", "!{trac1}"),
            ("{rookery 1}", "!{rookery 1}"),
            ("{{1}}", "{!{1}}"),
            ("{abc 1}", "!{abc 1}"),
            ("{ 1}", "!{ 1}"),
            ("r1 and r2 and {3}", "!r1 and !r2 and !{3}"),
        ],
    )
    def test_escaped(self, markdown, expected):
        assert markdown_to_tracwiki(markdown) == expected


class TestNotMatchedStaysUntouched:
    @pytest.mark.parametrize(
        "text",
        [
            "xr12",
            "r12x",
            "_r12",
            "R12",
            "{auto_pm 1}",
            "{1,2}",
            "r",
            "{}",
            "{a}",
        ],
    )
    def test_untouched(self, text):
        assert markdown_to_tracwiki(text) == text


class TestTypedBang:
    def test_bang_before_revision_is_literal(self):
        assert markdown_to_tracwiki("x!r12") == "x!!r12"

    def test_bang_before_report_is_literal(self):
        assert markdown_to_tracwiki("!{1}") == "!!{1}"


class TestSkips:
    def test_link_label_is_unchanged(self):
        assert (
            markdown_to_tracwiki("[r12 {1}](http://x)")
            == "[http://x r12 {1}]"
        )

    def test_bare_url(self):
        assert (
            markdown_to_tracwiki("see http://h/r12 ok")
            == "see http://h/r12 ok"
        )

    def test_bare_traclinks(self):
        assert (
            markdown_to_tracwiki("see report:1 ok") == "see report:1 ok"
        )
        assert (
            markdown_to_tracwiki("see changeset:12 ok")
            == "see changeset:12 ok"
        )

    def test_prose_around_a_url_is_escaped(self):
        assert (
            markdown_to_tracwiki("r1 http://h/r12 r2")
            == "!r1 http://h/r12 !r2"
        )

    def test_code_span_and_fence(self):
        assert markdown_to_tracwiki("`r12 {1}`") == "`r12 {1}`"
        assert (
            markdown_to_tracwiki("```\nr12 {1}\n```")
            == "{{{\nr12 {1}\n}}}"
        )


class TestContainers:
    def test_heading(self):
        assert markdown_to_tracwiki("# fix r12") == "= fix !r12 ="

    def test_heading_anchor_slug_is_unchanged(self):
        out = markdown_to_tracwiki(
            "# fix r12 {1}", heading_anchors=True
        )
        plain = markdown_to_tracwiki(
            "# fix x12 x1x", heading_anchors=True
        )
        assert out.endswith(" #fix-r12-1"), out
        assert plain.endswith(" #fix-x12-x1x"), plain
        assert "!r12" in out and "!{1}" in out

    def test_table_cell(self):
        out = markdown_to_tracwiki("| h r1 |\n|---|\n| r12 | {1} |\n")
        assert "!r1" in out and "!r12" in out and "!{1}" in out

    def test_list_item(self):
        assert (
            markdown_to_tracwiki("- r12 and {1}") == " * !r12 and !{1}"
        )

    def test_emphasis_and_strong(self):
        assert markdown_to_tracwiki("*r12*") == "''!r12''"
        assert markdown_to_tracwiki("**{1}**") == "'''!{1}'''"

    def test_strikethrough(self):
        assert markdown_to_tracwiki("~~r12~~") == "~~!r12~~"


class TestFragments:
    def test_escaped_underscore_after_a_revision_is_no_boundary(self):
        # `r12_x`: `_` is a word character, so Trac does not link `r12`.
        assert markdown_to_tracwiki(r"r12\_x") == "r12_x"

    def test_escaped_brace_report_is_escaped(self):
        assert markdown_to_tracwiki(r"x\{1}") == "x!{1}"

    def test_escaped_brace_at_start(self):
        assert markdown_to_tracwiki(r"\{1}") == "!{1}"

    def test_escaped_underscores_stay_a_toggle_escape(self):
        assert markdown_to_tracwiki(r"\__x") == "!__x"

    def test_merged_run_in_a_heading_and_a_cell(self):
        assert markdown_to_tracwiki(r"# r12\_x") == "= r12_x ="
        out = markdown_to_tracwiki("| h |\n|---|\n| x\\{1} |\n")
        assert "x!{1}" in out

    def test_merged_run_in_emphasis(self):
        assert markdown_to_tracwiki(r"*r12\_x*") == "''r12_x''"

    def test_start_of_line_entity_still_strips_leading_spaces(self):
        assert markdown_to_tracwiki("&#32;&#32;x r12") == "x !r12"


def _time_it(fn, repeats=3):
    best = float("inf")
    for _ in range(repeats):
        t = time.process_time()
        fn()
        best = min(best, time.process_time() - t)
    return best


class TestLinear:
    @pytest.mark.parametrize(
        "unit",
        [
            "r" + "1" * 1000 + "x ",
            "{" + "a" * 1000 + " ",
            "r1" * 500 + " ",
            "{ " * 500,
            "{a" * 500 + " ",
            "{" * 1000 + " ",
            "r" * 1000 + " ",
            "{" + " " * 1000 + "x ",
        ],
        ids=[
            "digits-then-x",
            "open-brace-letters",
            "r1-repeated",
            "brace-space-repeated",
            "brace-a-repeated",
            "braces",
            "rs",
            "brace-spaces",
        ],
    )
    def test_cpu_time_grows_linearly(self, unit):
        small = unit * 8
        big = unit * 64
        t_small = _time_it(lambda: markdown_to_tracwiki(small))
        t_big = _time_it(lambda: markdown_to_tracwiki(big))
        assert t_big < max(t_small * 16, 0.05), (t_small, t_big)
        assert t_big < 5.0

    def test_long_single_run_is_fast(self):
        for text in (
            "r" + "1" * 50000 + "x",
            "{" + "a" * 50000,
            "r1" * 25000,
        ):
            assert (
                _time_it(lambda t=text: markdown_to_tracwiki(t), 1)
                < 2.0
            )


class TestNoNewWarnings:
    def test_escaping_adds_no_conversion_warning(self):
        result = convert_with_warnings(
            "fixed in r12, see {1} and x\\{2}"
        )
        assert result.warnings == []
        assert result.text == "fixed in !r12, see !{1} and x!{2}"


# -- Live: the real renderer on /trac_test ---------------------------------

_LIVE_INPUTS = [
    "fixed in r12 and (r12) and -r12- and r12.",
    "ranges r1:3 and r1-3 and r1,3 and r12/path",
    "reports {1} and x{1}y and {trac 1} and {trac1} and {rookery 1}",
    "nested {{1}} and {abc 1} and { 1}",
    r"fragments r12\_x and x\{1} and \{1}",
    "typed x!r12 and !{1}",
]

_LIVE_SHOWN = {
    _LIVE_INPUTS[0]: ["r12"],
    _LIVE_INPUTS[1]: ["r1:3", "r1-3", "r1,3", "r12/path"],
    _LIVE_INPUTS[2]: [
        "{1}",
        "x{1}y",
        "{trac 1}",
        "{trac1}",
        "{rookery 1}",
    ],
    _LIVE_INPUTS[3]: ["{{1}}", "{abc 1}", "{ 1}"],
    _LIVE_INPUTS[4]: ["r12_x", "x{1}", "{1}"],
    _LIVE_INPUTS[5]: ["x!r12", "!{1}"],
}


@pytest.mark.live
def test_live_revision_and_report_shapes_render_literally():
    """Ticket #257 acceptance, against Trac's own renderer on /trac_test
    (read-only: `wiki.wikiToHtml` writes nothing): no changeset, source or
    report anchor appears and the text shows as typed, with no `!` that
    was not typed."""
    import re

    from tests.live_helpers import TEST_INSTANCE, trac_test_registry
    from trac_mcp_server.config_bootstrap import bootstrap_config
    from trac_mcp_server.core.client import TracClient

    config, _ = bootstrap_config()
    client = TracClient(
        trac_test_registry(config).resolve(TEST_INSTANCE)
    )
    for markdown in _LIVE_INPUTS:
        html = client.wiki_to_html(markdown_to_tracwiki(markdown))
        for cls in ("changeset", "source", "report"):
            assert f'class="{cls}"' not in html, (markdown, cls, html)
        assert not re.search(
            r'href="[^"]*/(changeset|log|report)/', html
        ), (
            markdown,
            html,
        )
        visible = re.sub(r"<[^>]+>", "", html)
        for text in _LIVE_SHOWN[markdown]:
            assert text in visible, (markdown, text, visible)
        typed_bangs = markdown.count("!")
        assert visible.count("!") == typed_bangs, (markdown, visible)


class TestCharacterReferencesStayApart:
    def test_escaped_ampersand_is_not_joined_into_a_reference(self):
        # `\&amp;` is the literal text `&amp;`; merging its pieces `&` and
        # `amp; x` must not let `text()` decode it.
        assert markdown_to_tracwiki(r"\&amp; x") == "&amp; x"

    def test_escaped_numeric_reference_start(self):
        assert markdown_to_tracwiki(r"\&#35; x") == "&#35; x"

    def test_a_real_reference_still_decodes_next_to_a_revision(self):
        assert markdown_to_tracwiki("&amp;r12") == "&!r12"


class TestPartialReferenceGuardIsExact:
    def test_name_like_tail_that_is_no_reference_merges(self):
        # `&r12` looks like the start of an entity name but `&r12_x` is no
        # reference, so the pieces merge and `r12` is no revision.
        assert markdown_to_tracwiki(r"Q&r12\_x") == "Q&r12_x"
        assert markdown_to_tracwiki(r"a &r1\_b") == "a &r1_b"

    def test_seven_digit_numeric_reference_stays_literal(self):
        # `_CHAR_REF_RE` decodes up to seven digits; the escaped `;` is
        # the author's literal.
        assert markdown_to_tracwiki("&#0000065\\; x") == "&#0000065; x"

    def test_other_escaped_references_stay_literal(self):
        assert markdown_to_tracwiki(r"\&amp; x") == "&amp; x"
        assert markdown_to_tracwiki(r"&#65\; x") == "&#65; x"
        assert markdown_to_tracwiki(r"&#x10FFFF\; x") == "&#x10FFFF; x"

    def test_escaped_semicolon_after_a_name_stays_literal(self):
        assert markdown_to_tracwiki(r"&amp\; x") == "&amp; x"

    def test_escaped_ampersand_and_semicolon_stay_literal(self):
        assert markdown_to_tracwiki(r"\&amp\; x") == "&amp; x"


class TestInlineCommentDoesNotSplitTheRun:
    def test_comment_between_revision_and_word_character(self):
        assert (
            markdown_to_tracwiki("fixed r12<!-- note -->_x here")
            == "fixed r12_x here"
        )

    def test_comment_inside_a_report_shape(self):
        assert markdown_to_tracwiki("fix{<!-- c -->1}") == "fix!{1}"

    def test_comment_inside_a_revision(self):
        assert markdown_to_tracwiki("a r<!-- -->12") == "a !r12"

    def test_comment_is_still_recorded(self):
        mod = importlib.import_module(
            "trac_mcp_server.converters.markdown_to_tracwiki"
        )
        events: list[str] = []
        mod._render_markdown(
            "a r<!-- -->12",
            heading_anchors=False,
            flavor=mod.DEFAULT_FLAVOR,
            html_comment_events=events,
        )
        assert events == ["inline"]

    def test_other_inline_html_still_ends_the_run(self):
        assert (
            markdown_to_tracwiki("r12<span>x</span>")
            == "!r12<span>x</span>"
        )
