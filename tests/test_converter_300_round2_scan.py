"""Review round 2 of ticket #300: the code-fence and inline-code scanners."""

from trac_mcp_server.converters.common import (
    blank_code_fences,
    blank_inline_code_spans,
)


class TestBlankCodeFencesTracRule:
    """Finding 1: a block opens on Trac's rule, not on a brace count."""

    def test_inline_span_with_extra_opener_does_not_open_a_block(self):
        text = "{{{a`b}}} opens with `{{{` then PR #100\n\nnext PR #200"
        out = blank_code_fences(text)
        assert "PR #100" in out
        assert "PR #200" in out
        assert len(out) == len(text)

    def test_processor_line_with_closer_is_inline_code(self):
        text = "{{{#!python`x}}}\nPR #5\n"
        out = blank_code_fences(text)
        assert "PR #5" in out
        assert len(out) == len(text)

    def test_plain_opener_blanks_to_the_closer(self):
        text = "{{{\nPR #1\n}}}\nPR #2\n"
        out = blank_code_fences(text)
        assert "PR #1" not in out
        assert "PR #2" in out

    def test_processor_opener_with_args_opens(self):
        text = "{{{#!div class=x\nPR #1\n}}}\nPR #2\n"
        out = blank_code_fences(text)
        assert "PR #1" not in out
        assert "PR #2" in out

    def test_nested_opener_nests_one_deeper(self):
        text = "{{{\n{{{\nPR #1\n}}}\nPR #2\n}}}\nPR #3\n"
        out = blank_code_fences(text)
        assert "PR #1" not in out
        assert "PR #2" not in out
        assert "PR #3" in out

    def test_closer_with_other_text_is_block_content(self):
        text = "{{{\nx }}}\nPR #1\n}}}\nPR #2\n"
        out = blank_code_fences(text)
        assert "PR #1" not in out
        assert "PR #2" in out

    def test_opener_with_trailing_prose_is_not_a_block(self):
        text = "{{{ x\nPR #1\n"
        out = blank_code_fences(text)
        assert "PR #1" in out


class TestInlineTripleBraceVersusBackticks:
    """Finding 2: one left-to-right scan, as Trac's inline parser."""

    def test_braces_inside_two_backtick_spans_do_not_pair(self):
        text = "Write `{{{` then PR #100 and `}}}` end"
        out = blank_inline_code_spans(text, triple_brace=True)
        assert "PR #100" in out
        assert out == (
            "Write " + " " * 5 + " then PR #100 and " + " " * 5 + " end"
        )

    def test_triple_brace_span_still_blanked(self):
        text = "{{{a`b}}} x `c` y"
        out = blank_inline_code_spans(text, triple_brace=True)
        assert out == " " * 9 + " x " + " " * 3 + " y"

    def test_backtick_span_first_hides_a_brace_pair(self):
        text = "`{{{a}}}` PR #1"
        out = blank_inline_code_spans(text, triple_brace=True)
        assert out == " " * 9 + " PR #1"
