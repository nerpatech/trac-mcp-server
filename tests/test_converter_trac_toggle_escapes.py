"""Trac's inline on/off toggles in converted prose (ticket #294).

Trac 1.6 (`trac/wiki/parser.py`, `_pre_rules`) reads these as formatting
toggles anywhere in prose: `'''''` (bold italic), `'''` (bold), `''`
(italic), `**` (bold), `//` (italic), `__` (underline), `~~` (strike-out),
`,,` (subscript) and `^` (superscript), tried in that order. Markdown has
none of them as syntax (apart from the ones the converter itself writes),
so a token that reaches `text()` is literal text and needs Trac's `!`
escape, as CamelCase has had since #27.

Measured on Trac 1.6: in prose a leading `!` escapes each token and is not
shown; inside a link label Trac does not format the label, so the token
shows literally already and an added `!` would show as a literal `!`.
"""

import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    convert_with_warnings,
    markdown_to_tracwiki,
)


class TestEachTokenInProse:
    @pytest.mark.parametrize(
        "markdown, expected",
        [
            ("O(n^2) here", "O(n!^2) here"),
            ("a,,b,, c", "a!,,b!,, c"),
            ("Use // for it", "Use !// for it"),
            (r"x \*\*stars\*\* y", "x !**stars!** y"),
            (r"x \_\_under\_\_ y", "x !__under!__ y"),
            ("snake__case__name", "snake!__case!__name"),
            (r"x \~\~tilde\~\~ y", "x !~~tilde!~~ y"),
            ("it''s", "it!''s"),
            ("a'''b", "a!'''b"),
            ("a'''''b", "a!'''''b"),
        ],
        ids=[
            "caret",
            "double-comma",
            "double-slash",
            "double-star",
            "double-underscore",
            "snake-case",
            "double-tilde",
            "two-quotes",
            "three-quotes",
            "five-quotes",
        ],
    )
    def test_token_is_escaped(self, markdown, expected):
        assert markdown_to_tracwiki(markdown) == expected

    def test_seven_quotes_are_five_then_two(self):
        # Trac tries `'''''` before `''`, left to right, so each token of
        # the run gets its own `!`.
        assert markdown_to_tracwiki("x'''''''y") == "x!'''''!''y"

    def test_four_quotes_are_three_then_a_plain_one(self):
        assert markdown_to_tracwiki("x''''y") == "x!''''y"

    def test_a_single_quote_and_single_toggle_characters_are_untouched(
        self,
    ):
        text = "it's a/b, c_d, e~f, g*h, i,j"
        assert markdown_to_tracwiki(text) == text

    def test_a_typed_bang_is_literal_so_the_escape_still_goes_on(self):
        # `Wow!^2` written as `Wow!^2` would let Trac eat the typed `!`.
        assert markdown_to_tracwiki("Wow!^2") == "Wow!!^2"

    def test_the_pass_does_not_run_twice_on_a_camelcase_word(self):
        assert markdown_to_tracwiki("FooBar^2") == "!FooBar!^2"


class TestTheTicketInputs:
    def test_superscript(self):
        assert (
            markdown_to_tracwiki(
                "Complexity is O(n^2) in the worst case and O(n^3) here."
            )
            == "Complexity is O(n!^2) in the worst case and O(n!^3) here."
        )

    def test_subscript(self):
        assert (
            markdown_to_tracwiki("Values a,,b,, and c,,d,, here")
            == "Values a!,,b!,, and c!,,d!,, here"
        )

    def test_italic_slashes(self):
        assert (
            markdown_to_tracwiki("Use // for comments; see // below.")
            == "Use !// for comments; see !// below."
        )

    def test_escaped_markdown_stars_unders_tildes(self):
        assert (
            markdown_to_tracwiki(
                r"Literal \*\*stars\*\* and \_\_under\_\_ and \~\~tilde\~\~"
            )
            == "Literal !**stars!** and !__under!__ and !~~tilde!~~"
        )


class TestTokenSplitByABackslashEscape:
    """A backslash escape inside a toggle (ticket #317).

    mistune ends a `text` token at each escaped character, so ``'\\''``
    reaches the renderer as ``'``, ``'``, ``'``, and no single `text()`
    call saw the whole ``'''``: before #257 merged runs of text tokens in
    `render_tokens`, these came out as live toggles (``'\\'' q`` gave
    ``''' q``, a bold opener). One row per split shape.
    """

    @pytest.mark.parametrize(
        "markdown, expected",
        [
            (r"'\'' q", "!''' q"),
            (r"/\/ x \/\/", "!// x !//"),
            (r"a ,\, b", "a !,, b"),
            (r"a ^\^ b", "a !^!^ b"),
            (r"*\* x", "!** x"),
            (r"_\_ x", "!__ x"),
            (r"~\~ x", "!~~ x"),
            (r"a \'\' b", "a !'' b"),
            (r"'''\'' x", "!''''' x"),
            (r"x '\'\'\'' y", "x !''''' y"),
        ],
        ids=[
            "three-quotes",
            "double-slash",
            "double-comma",
            "caret-each-alone",
            "double-star",
            "double-underscore",
            "double-tilde",
            "two-quotes-both-escaped",
            "five-quotes-escape-at-four",
            "five-quotes-three-escapes",
        ],
    )
    def test_split_token_is_escaped_whole(self, markdown, expected):
        assert markdown_to_tracwiki(markdown) == expected

    def test_split_token_next_to_a_character_reference(self):
        # The run-merge stops where joining would build a reference
        # (`_joins_into_char_ref`); a decoded reference beside a split
        # toggle still lets the toggle be seen whole.
        assert markdown_to_tracwiki(r"&amp; '\'' q") == "& !''' q"

    def test_split_token_after_a_start_of_line_reference(self):
        # #239 strips the leading spaces of a token that begins with `&`
        # at the start of a line; the merged run begins with it, so the
        # strip still applies and the toggle after it is still escaped.
        assert markdown_to_tracwiki(r"&#32;&#32;'\'' q") == "!''' q"


class TestLinkLabelsAndAddresses:
    def test_link_label_gets_no_escape(self):
        assert (
            markdown_to_tracwiki("[label O(n^2) a__b__](http://x)")
            == "[http://x label O(n^2) a__b__]"
        )

    @pytest.mark.parametrize(
        "token", ["^", ",,", "//", "__", "~~", "''", "'''", "'''''"]
    )
    def test_every_token_in_a_label_is_literal(self, token):
        # Markdown `**` in a label is parsed as strong, so it is not here.
        out = markdown_to_tracwiki(f"[a{token}b](http://x)")
        assert out == f"[http://x a{token}b]"

    def test_escaped_stars_in_a_label_are_literal(self):
        assert (
            markdown_to_tracwiki(r"[\*\*s\*\*](http://x)")
            == "[http://x **s**]"
        )

    def test_autolink_label_equal_to_target_still_collapses(self):
        assert (
            markdown_to_tracwiki("<wiki:Foo//bar>") == "[wiki:Foo//bar]"
        )

    def test_bare_url_is_untouched(self):
        assert (
            markdown_to_tracwiki("see http://x.org//a__b ok")
            == "see http://x.org//a__b ok"
        )

    def test_bare_traclink_is_untouched(self):
        assert (
            markdown_to_tracwiki("see wiki:Foo//bar ok")
            == "see wiki:Foo//bar ok"
        )

    def test_prose_around_a_bare_url_is_still_escaped(self):
        assert (
            markdown_to_tracwiki("a//b http://x.org//c d//e")
            == "a!//b http://x.org//c d!//e"
        )

    def test_code_span_and_fence_are_untouched(self):
        assert (
            markdown_to_tracwiki("`a^b` and `c//d`")
            == "`a^b` and `c//d`"
        )
        assert (
            markdown_to_tracwiki("```\na^b // c__d\n```")
            == "{{{\na^b // c__d\n}}}"
        )


class TestOtherBlocks:
    def test_heading(self):
        assert (
            markdown_to_tracwiki("# O(n^2) a__b") == "= O(n!^2) a!__b ="
        )

    @pytest.mark.parametrize(
        "heading, slug",
        [
            ("O(n^2) a__b", "on2-a__b"),
            ("it''s a,,b,,", "its-ab"),
            ("x // y ~~ z", "x-y-z"),
            ("a'''b'''''c", "abc"),
        ],
    )
    def test_heading_anchor_slug_is_unchanged_by_the_escapes(
        self, heading, slug
    ):
        # The `!` is dropped by the slug's punctuation filter, as the
        # CamelCase one always was; the anchor must not change.
        out = markdown_to_tracwiki(f"# {heading}", heading_anchors=True)
        assert out.endswith(f" #{slug}"), out
        assert "!" in out.split(" #")[0]

    def test_emphasis_and_strong(self):
        assert markdown_to_tracwiki("*a^b*") == "''a!^b''"
        assert markdown_to_tracwiki("**a//b**") == "'''a!//b'''"

    def test_table_cell(self):
        md = "| h^1 | h2 |\n|---|---|\n| x//y | z__w |\n"
        out = markdown_to_tracwiki(md)
        assert "x!//y" in out and "z!__w" in out and "h!^1" in out

    def test_list_item_and_quote(self):
        assert markdown_to_tracwiki("- a^b") == " * a!^b"
        assert markdown_to_tracwiki("> a^b") == "  a!^b"

    def test_image_alt_and_title_are_emitted_unescaped(self):
        # The macro's arguments are not wiki-formatted (#300): no `!`.
        assert (
            markdown_to_tracwiki('![a^b__c](http://x/i.png "t^1")')
            == "[[Image(http://x/i.png, alt=a^b__c, title=t^1)]]"
        )

    def test_a_linked_image_is_an_image_with_link(self):
        assert (
            markdown_to_tracwiki("[![a^b](http://x/i.png)](http://x/p)")
            == "[[Image(http://x/i.png, link=http://x/p, alt=a^b)]]"
        )


class TestNoNewWarnings:
    def test_escaping_adds_no_conversion_warning(self):
        result = convert_with_warnings("O(n^2) and it''s and a//b")
        assert result.warnings == []
        assert result.text == "O(n!^2) and it!''s and a!//b"


class TestStrikethrough:
    """R3: Markdown `~~x~~` is strikethrough (GFM; html_to_markdown writes
    `<del>` as `~~`), so it is converted, not escaped. Only a `~~` that
    pairs with nothing is literal text and gets the toggle escape."""

    def test_pair_is_strikethrough(self):
        assert markdown_to_tracwiki("x ~~old~~ y") == "x ~~old~~ y"

    def test_escaped_tildes_are_literal(self):
        assert markdown_to_tracwiki(r"\~\~x\~\~") == "!~~x!~~"
        assert (
            markdown_to_tracwiki(r"a \~\~tilde\~\~ b")
            == "a !~~tilde!~~ b"
        )

    def test_unpaired_is_escaped(self):
        assert markdown_to_tracwiki("a~~b") == "a!~~b"
        assert markdown_to_tracwiki("a ~~ b") == "a !~~ b"

    def test_inner_tokens_are_escaped_like_in_emphasis(self):
        assert markdown_to_tracwiki("~~a^b~~") == "~~a!^b~~"

    def test_children_render_like_emphasis(self):
        assert (
            markdown_to_tracwiki("~~a **b** `c`~~")
            == "~~a '''b''' `c`~~"
        )

    def test_in_a_list_item_and_a_table_cell(self):
        assert markdown_to_tracwiki("- a ~~b~~ c") == " * a ~~b~~ c"
        out = markdown_to_tracwiki("| h |\n|---|\n| ~~x~~ y |\n")
        assert out == "||=h=||\n||~~x~~ y||"

    def test_in_a_heading(self):
        assert markdown_to_tracwiki("# a ~~b~~ c") == "= a ~~b~~ c ="

    def test_a_strikethrough_in_a_link_label_is_left_as_written(self):
        assert (
            markdown_to_tracwiki("[a ~~b~~](http://x)")
            == "[http://x a ~~b~~]"
        )

    def test_no_warning(self):
        assert convert_with_warnings("x ~~old~~ y").warnings == []

    def test_round_trip_of_html_to_markdown_del(self):
        from trac_mcp_server.converters.html_to_markdown import (
            trac_html_to_markdown,
        )

        exported = trac_html_to_markdown(
            "<p>a <del>gone</del> b ~literal~ and ~~two~~</p>"
        )
        markdown = getattr(exported, "text", exported)
        assert (
            markdown.strip()
            == r"a ~~gone~~ b \~literal\~ and \~\~two\~\~"
        )
        assert (
            markdown_to_tracwiki(markdown)
            == "a ~~gone~~ b ~literal~ and !~~two!~~"
        )

    @pytest.mark.parametrize("flavor", ["chatgpt", "gemini"])
    def test_every_flavour_converts_it(self, flavor):
        assert (
            markdown_to_tracwiki("x ~~old~~ y", flavor=flavor)
            == "x ~~old~~ y"
        )


# -- Live: the real renderer on /trac_test ---------------------------------

_LIVE_INPUTS = [
    "Complexity is O(n^2) in the worst case and O(n^3) here.",
    "Values a,,b,, and c,,d,, here",
    "Use // for comments; see // below.",
    r"Literal \*\*stars\*\* and \_\_under\_\_ and \~\~tilde\~\~",
    "snake__case__name and it''s and a'''b and c'''''d and e'''''''f",
    "<!-- TODO: internal note -->\n\nVisible text.",
    "para <!-- hidden --> end",
    r"Split '\'' bold, /\/ italic, ,\, sub and ~\~ strike here",
]

# What Trac makes of each toggle when it is not escaped.
_TOGGLE_TAGS = (
    "<sup",
    "<sub",
    "<em",
    "<i>",
    "<i ",
    "<strong",
    "<b>",
    "<b ",
    "<u>",
    "<u ",
    "<del",
)


@pytest.mark.live
def test_live_toggles_render_literally_and_comments_vanish():
    """Ticket #294 acceptance, against Trac's own renderer on /trac_test
    (read-only: `wiki.wikiToHtml` writes nothing): the ticket's inputs go
    through the converter and the renderer, no token becomes markup, the
    comment text is not in the page, and the gate has nothing to block."""
    from tests.live_helpers import TEST_INSTANCE, trac_test_registry
    from trac_mcp_server.config_bootstrap import bootstrap_config
    from trac_mcp_server.core.client import TracClient
    from trac_mcp_server.preview.checks import build_warnings
    from trac_mcp_server.preview.facts import extract_facts
    from trac_mcp_server.preview.gate import classify

    config, _ = bootstrap_config()
    client = TracClient(
        trac_test_registry(config).resolve(TEST_INSTANCE)
    )

    shown = {
        _LIVE_INPUTS[0]: ["O(n^2)", "O(n^3)"],
        _LIVE_INPUTS[1]: ["a,,b,,", "c,,d,,"],
        _LIVE_INPUTS[2]: ["Use // for comments; see // below."],
        _LIVE_INPUTS[3]: ["**stars**", "__under__", "~~tilde~~"],
        _LIVE_INPUTS[4]: [
            "snake__case__name",
            "it''s",
            "a'''b",
            "c'''''d",
            "e'''''''f",
        ],
        _LIVE_INPUTS[5]: ["Visible text."],
        _LIVE_INPUTS[6]: ["para", "end"],
        _LIVE_INPUTS[7]: [
            "Split ''' bold",
            "// italic",
            ",, sub",
            "~~ strike",
        ],
    }
    for markdown in _LIVE_INPUTS:
        tracwiki = markdown_to_tracwiki(markdown)
        html = client.wiki_to_html(tracwiki)
        for tag in _TOGGLE_TAGS:
            assert tag not in html, (markdown, tag, html)
        for text in shown[markdown]:
            assert text in html, (markdown, text, html)
        assert "internal note" not in html, html
        assert "hidden" not in html, html
        assert "error" not in html.lower() or "error" in markdown, html
        warnings = build_warnings(
            markdown,
            tracwiki,
            extract_facts(html),
            probes={},
            check_targets=False,
            source_format="markdown",
        )
        blocking, _ = classify(warnings)
        assert blocking == [], (markdown, blocking)
