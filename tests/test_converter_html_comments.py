"""HTML comments in Markdown (ticket #294).

A Markdown HTML comment is text the author wrote for themselves: no
renderer shows it. The converter used to pass it through unchanged, and
Trac escapes the `<`, so the note was published as visible text.

TracWiki has `{{{#!comment}}}`, which renders nothing. A block comment is
written as one; an inline comment is dropped (TracWiki has no inline
comment). `{{{#!htmlcomment}}}` was measured on Trac 1.6 and is not used: it
refuses any body holding `--` and shows an error on the page, where
`#!comment` hides a body holding `--` and `}}`.

The body of a `#!comment` block still counts for Trac's `{{{` / `}}}` depth
(`_fence_body_depth_problem`, ticket #293): a stray `}}}` line would end the
block early and the rest of the comment would render as wiki markup, so such
a comment is dropped with a warning instead.
"""

from trac_mcp_server.converters.markdown_to_tracwiki import (
    convert_with_warnings,
    markdown_to_tracwiki,
)

WRITTEN = "{n} HTML comment block(s) written as hidden {{{{{{#!comment}}}}}} blocks."
INLINE = "{n} inline HTML comment(s) dropped (TracWiki has no inline comment)."
DROPPED = (
    "{n} HTML comment block(s) dropped: the body has a `}}}}` / `{{{{` line "
    "that would break a {{{{{{#!comment}}}}}} block."
)
UNTERMINATED = (
    "An unterminated HTML comment (`<!--` with no `-->`) hides everything "
    "after it, to the end of its block (the document, or the list item or "
    "quote it is in)."
)
GENERIC_HTML = (
    "HTML tags detected - these may not render correctly in TracWiki."
)


class TestTheTicketInputs:
    def test_block_comment_becomes_a_hidden_block(self):
        result = convert_with_warnings(
            "<!-- TODO: internal note -->\n\nVisible text."
        )
        assert (
            result.text
            == "{{{#!comment\nTODO: internal note\n}}}\n\nVisible text."
        )
        assert result.warnings == [WRITTEN.format(n=1)]

    def test_inline_comment_is_dropped(self):
        result = convert_with_warnings("para <!-- hidden --> end")
        assert result.text == "para  end"
        assert result.warnings == [INLINE.format(n=1)]


class TestBlockComments:
    def test_multi_line_comment_keeps_its_inner_text(self):
        md = "<!--\nline one\n  indented\nline three\n-->\n\nText"
        assert (
            markdown_to_tracwiki(md)
            == "{{{#!comment\nline one\n  indented\nline three\n}}}\n\nText"
        )

    def test_body_with_double_hyphen_is_kept(self):
        # `#!htmlcomment` refuses this body; `#!comment` hides it.
        assert (
            markdown_to_tracwiki("<!-- a -- b -- c -->\n\nT")
            == "{{{#!comment\na -- b -- c\n}}}\n\nT"
        )

    def test_empty_comment(self):
        assert (
            markdown_to_tracwiki("<!---->\n\nT")
            == "{{{#!comment\n}}}\n\nT"
        )

    def test_text_after_the_closer_on_the_same_line_passes_through(
        self,
    ):
        result = convert_with_warnings(
            "<!-- c --> trailing words\n\nNext"
        )
        assert (
            result.text
            == "{{{#!comment\nc\n}}}\ntrailing words\n\nNext"
        )
        assert result.warnings == [WRITTEN.format(n=1)]

    def test_two_consecutive_comments_are_two_blocks(self):
        result = convert_with_warnings("<!-- a -->\n<!-- b -->\n\nT")
        assert (
            result.text
            == "{{{#!comment\na\n}}}\n\n{{{#!comment\nb\n}}}\n\nT"
        )
        assert result.warnings == [WRITTEN.format(n=2)]

    def test_two_comments_on_one_line_are_two_blocks(self):
        result = convert_with_warnings("<!-- a --><!-- b -->\n\nT")
        assert (
            result.text
            == "{{{#!comment\na\n}}}\n\n{{{#!comment\nb\n}}}\n\nT"
        )
        assert result.warnings == [WRITTEN.format(n=2)]

    def test_comment_between_paragraphs(self):
        assert (
            markdown_to_tracwiki("x\n<!-- c -->\ny")
            == "x\n\n{{{#!comment\nc\n}}}\n\ny"
        )

    def test_indented_comment(self):
        assert (
            markdown_to_tracwiki("   <!-- c -->\n\nT")
            == "{{{#!comment\nc\n}}}\n\nT"
        )

    def test_trac_markup_in_the_body_is_not_touched(self):
        # The body is hidden text: no toggle escapes, no CamelCase `!`.
        assert (
            markdown_to_tracwiki(
                "<!-- WikiWord a^b '''x''' [[BR]] -->\n\nT"
            )
            == "{{{#!comment\nWikiWord a^b '''x''' [[BR]]\n}}}\n\nT"
        )

    def test_balanced_nesting_in_the_body_is_kept(self):
        md = "<!--\n{{{\ncode\n}}}\n-->\n\nT"
        assert (
            markdown_to_tracwiki(md)
            == "{{{#!comment\n{{{\ncode\n}}}\n}}}\n\nT"
        )

    def test_code_span_in_the_body_is_restored(self):
        assert (
            markdown_to_tracwiki("<!-- see `x` -->\n\nT")
            == "{{{#!comment\nsee `x`\n}}}\n\nT"
        )

    def test_a_code_span_hiding_a_closer_is_judged_restored(self):
        # With the span stashed the line reads as an opener nothing closes;
        # restored it holds `}}}`, so it is neither an opener nor a closer.
        md = "<!--\n{{{#!python `}}}`\n-->\n\nT"
        result = convert_with_warnings(md)
        assert (
            result.text == "{{{#!comment\n{{{#!python `}}}`\n}}}\n\nT"
        )
        assert result.warnings == [WRITTEN.format(n=1)]


class TestRefusedBodies:
    def test_stray_closer_drops_the_comment_with_a_warning(self):
        result = convert_with_warnings(
            "<!--\nnote\n}}}\nmore\n-->\n\nT"
        )
        assert result.text == "T"
        assert result.warnings == [DROPPED.format(n=1)]

    def test_unclosed_opener_drops_the_comment_with_a_warning(self):
        result = convert_with_warnings("<!--\n{{{#!python\n-->\n\nT")
        assert result.text == "T"
        assert result.warnings == [DROPPED.format(n=1)]

    def test_a_good_comment_beside_a_dropped_one_is_kept(self):
        result = convert_with_warnings(
            "<!-- ok -->\n\n<!--\n}}}\n-->\n\nT"
        )
        assert result.text == "{{{#!comment\nok\n}}}\n\nT"
        assert result.warnings == [
            WRITTEN.format(n=1),
            DROPPED.format(n=1),
        ]

    def test_text_after_a_dropped_comment_still_passes_through(self):
        result = convert_with_warnings("<!--\n}}}\n--> tail\n\nT")
        assert result.text == "tail\n\nT"
        assert result.warnings == [DROPPED.format(n=1)]


class TestUnterminated:
    def test_runs_to_the_end_of_the_document_and_is_hidden(self):
        result = convert_with_warnings(
            "Intro\n\n<!-- never closed\n\nmore text\n\n# Heading"
        )
        assert (
            result.text
            == "Intro\n\n{{{#!comment\nnever closed\n\nmore text\n\n"
            "# Heading\n}}}"
        )
        assert result.warnings == [WRITTEN.format(n=1), UNTERMINATED]

    def test_an_unterminated_comment_with_a_bad_body_is_dropped(self):
        result = convert_with_warnings("Intro\n\n<!-- open\n}}}\nrest")
        assert result.text == "Intro"
        assert result.warnings == [DROPPED.format(n=1), UNTERMINATED]


class TestInlineComments:
    def test_dropped_between_words(self):
        assert markdown_to_tracwiki("a<!-- c -->b") == "ab"

    def test_several_are_counted_in_one_warning(self):
        result = convert_with_warnings("a <!-- 1 --> b <!-- 2 --> c")
        assert result.text == "a  b  c"
        assert result.warnings == [INLINE.format(n=2)]

    def test_a_comment_is_not_html_tags_detected(self):
        result = convert_with_warnings("a <!-- c --> b")
        assert GENERIC_HTML not in result.warnings

    def test_other_inline_html_is_unchanged(self):
        result = convert_with_warnings("a <span>b</span> c")
        assert result.text == "a <span>b</span> c"
        assert result.warnings == [GENERIC_HTML]


class TestWarningsOrder:
    def test_one_warning_per_kind_in_order_of_first_appearance(self):
        md = (
            "a <!-- i --> b\n\n<!-- x -->\n\n<!--\n}}}\n-->\n\n"
            "c <!-- j --> d\n\n<!-- y -->"
        )
        result = convert_with_warnings(md)
        assert result.warnings == [
            INLINE.format(n=2),
            WRITTEN.format(n=2),
            DROPPED.format(n=1),
        ]

    def test_no_comment_no_comment_warning(self):
        assert convert_with_warnings("plain text").warnings == []


class TestNesting:
    def test_comment_in_a_list_item(self):
        md = "- item\n\n  <!-- c -->\n\n  more"
        assert (
            markdown_to_tracwiki(md)
            == " * item\n\n   {{{#!comment\n   c\n   }}}\n\n   more"
        )

    def test_comment_in_a_block_quote(self):
        md = "> <!-- c -->\n>\n> text"
        assert (
            markdown_to_tracwiki(md)
            == "  {{{#!comment\n  c\n  }}}\n  \n  text"
        )

    def test_comment_opening_a_list_item_goes_on_the_next_line(self):
        # A `{{{#!comment}}}` after the marker renders as visible text
        # (Trac 1.6); on its own line it hides. The item is empty, as it
        # is in Markdown.
        assert (
            markdown_to_tracwiki("- <!-- c -->\n- b")
            == " * \n   {{{#!comment\n   c\n   }}}\n * b"
        )
        assert (
            markdown_to_tracwiki("1. <!-- c -->\n2. b")
            == " 1. \n    {{{#!comment\n    c\n    }}}\n 2. b"
        )

    def test_comment_in_a_nested_item(self):
        assert (
            markdown_to_tracwiki("- a\n  - <!-- c -->\n  - b")
            == " * a\n   * \n     {{{#!comment\n     c\n     }}}\n   * b"
        )

    def test_text_after_the_closer_stays_in_the_list_item(self):
        # A blank line before it would end the list in Trac.
        assert (
            markdown_to_tracwiki("- <!-- c --> tail\n- b")
            == " * \n   {{{#!comment\n   c\n   }}}\n   tail\n * b"
        )

    def test_comment_in_a_quote_in_a_list_item(self):
        assert (
            markdown_to_tracwiki("- item\n  > <!-- q -->\n  > text")
            == " * item\n   > {{{#!comment\n   > q\n   > }}}\n   >\n   > text"
        )

    def test_unterminated_comment_in_a_list_item_ends_with_the_item(
        self,
    ):
        result = convert_with_warnings("- a\n\n  <!-- open\n- b")
        assert (
            result.text
            == " * a\n\n   {{{#!comment\n   open\n   }}}\n * b"
        )
        assert result.warnings == [WRITTEN.format(n=1), UNTERMINATED]


class TestInATable:
    def test_a_comment_in_a_cell_is_dropped(self):
        md = "| a |\n|---|\n| x <!-- c --> y |\n"
        assert markdown_to_tracwiki(md) == "||=a=||\n||x  y||"

    def test_a_cell_holding_only_a_comment_is_empty(self):
        md = "| a |\n|---|\n| <!-- c --> |\n"
        assert markdown_to_tracwiki(md) == "||=a=||\n|| ||"
