"""Review round 1 of ticket #300: the preview scanners and inline `{{{ }}}`."""

from trac_mcp_server.converters.common import (
    blank_code_fences,
    blank_inline_code_spans,
)
from trac_mcp_server.converters.markdown_to_tracwiki import (
    markdown_to_tracwiki,
)
from trac_mcp_server.preview import checks
from trac_mcp_server.preview.facts import extract_facts


class TestBlankCodeFences:
    def test_one_line_span_blanks_only_the_span(self):
        text = "{{{a`b}}} and PR #12"
        out = blank_code_fences(text)
        assert out == " " * 9 + " and PR #12"

    def test_two_spans_on_a_line(self):
        out = blank_code_fences("{{{a}}} x {{{b}}} y")
        assert out == " " * 7 + " x " + " " * 7 + " y"

    def test_multi_line_block_is_still_blanked_whole(self):
        text = "{{{\nPR #12\n}}} tail\nPR #13\n"
        out = blank_code_fences(text)
        assert "PR #12" not in out
        assert "PR #13" in out
        assert len(out) == len(text)


class TestBlankInlineCodeSpans:
    def test_default_ignores_triple_braces(self):
        assert blank_inline_code_spans("{{{x}}} y") == "{{{x}}} y"

    def test_triple_brace_span_is_blanked(self):
        out = blank_inline_code_spans(
            "{{{a`b}}} and `c` PR #12", triple_brace=True
        )
        assert out == " " * 9 + " and " + " " * 3 + " PR #12"

    def test_backtick_inside_does_not_pair_with_a_later_one(self):
        text = "{{{a`b}}} x `c` y"
        out = blank_inline_code_spans(text, triple_brace=True)
        assert out == " " * 9 + " x " + " " * 3 + " y"
        assert len(out) == len(text)

    def test_newlines_are_kept(self):
        text = "{{{a}}}\n{{{b}}}\n"
        out = blank_inline_code_spans(text, triple_brace=True)
        assert out == " " * 7 + "\n" + " " * 7 + "\n"


def _facts(*numbers):
    html = "<p>" + " ".join(
        f'<a class="ticket" href="/ticket/{n}">#{n}</a>'
        for n in numbers
    )
    return extract_facts(html + "</p>")


class TestChecksSeeProseAfterAnInlineTripleBraceSpan:
    def test_conversion_is_the_triple_brace_form(self):
        text = markdown_to_tracwiki("``a`b`` and PR #12")
        assert text.strip() == "{{{a`b}}} and PR #12"

    def test_pr_number_check_reports_the_pr(self):
        text = markdown_to_tracwiki("``a`b`` and PR #12")
        found = checks._check_pr_number_as_ticket(text, _facts(12))
        assert [w["evidence"]["token"] for w in found] == ["PR #12"]

    def test_pr_number_check_ignores_the_span(self):
        text = markdown_to_tracwiki("``PR #12`x`` and ok")
        assert text.strip() == "{{{PR #12`x}}} and ok"
        assert checks._check_pr_number_as_ticket(text, _facts(12)) == []

    def test_dangling_comment_ref_reports_the_ref(self):
        text = markdown_to_tracwiki("``a`b`` and comment:5")
        found = checks._check_dangling_comment_ref(text, frozenset({1}))
        assert [w["evidence"]["token"] for w in found] == ["comment:5"]

    def test_dangling_comment_ref_ignores_the_span(self):
        text = markdown_to_tracwiki("``comment:5`x`` and ok")
        assert (
            checks._check_dangling_comment_ref(text, frozenset({1}))
            == []
        )
