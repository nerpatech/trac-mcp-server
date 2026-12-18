"""Code spans that hold a backtick (ticket #300, CG9a).

A TracWiki code span written with backticks cannot hold a backtick, so the
converter wrote ``a`b`` as `` `a`b` `` (cut in two). `{{{ }}}` holds one, but
ends at the first `}}}`, and a `}` right before the closer joins it
(`{{{a`}}}}}` is code "a`" then a literal "}}"). `code_span_markup` writes
adjacent spans for those texts.
"""

import re

import pytest

from trac_mcp_server.converters.flavors import (
    code_span_markup,
    inline_math_markup,
)
from trac_mcp_server.converters.markdown_to_tracwiki import (
    markdown_to_tracwiki,
)


class TestHelper:
    @pytest.mark.parametrize(
        "text, expected",
        [
            ("x", "`x`"),
            ("a}}}b", "`a}}}b`"),
            ("a}", "`a}`"),
            ("a`b", "{{{a`b}}}"),
            ("a``b", "{{{a``b}}}"),
            ("`x`", "{{{`x`}}}"),
            ("{a`b", "{{{{a`b}}}"),
            (" a`b ", "{{{ a`b }}}"),
            # a `}}}` and a backtick: adjacent spans
            ("a}}}`b", "`a}}}`{{{`b}}}"),
            ("`a}}}b", "{{{`a}}}`}}}b`"),
            ("a`b}}}c", "{{{a`b}}}`}}}c`"),
            ("`a}}}`b", "{{{`a}}}`}}}`{{{`b}}}"),
            # a trailing `}`
            ("a`}", "{{{a`}}}`}`"),
            ("a`}}", "{{{a`}}}`}}`"),
            ("a`b}}}}", "{{{a`b}}}`}}}}`"),
        ],
    )
    def test_forms(self, text, expected):
        assert code_span_markup(text) == expected

    @pytest.mark.parametrize(
        "text",
        ["a`b", "a}}}`b", "a`}", "`a}}}b", "a`b}}}c`d}", "}}}`}}}"],
    )
    def test_content_is_kept(self, text):
        out = code_span_markup(text)
        # Reading the output back as Trac does gives the text again.
        pos, got = 0, ""
        while pos < len(out):
            if out.startswith("{{{", pos):
                end = out.index("}}}", pos + 3)
                got += out[pos + 3 : end]
                pos = end + 3
            else:
                assert out[pos] == "`", out
                end = out.index("`", pos + 1)
                got += out[pos + 1 : end]
                pos = end + 1
        assert got == text

    def test_math_uses_the_same_helper(self):
        assert inline_math_markup("a`}") == code_span_markup("a`}")
        assert inline_math_markup("x") == "`x`"


class TestConverter:
    @pytest.mark.parametrize(
        "markdown, expected",
        [
            ("``a`b``", "{{{a`b}}}"),
            ("```a``b```", "{{{a``b}}}"),
            ("`` `x` ``", "{{{`x`}}}"),
            ("`x`", "`x`"),
            ("``a}}}`b``", "`a}}}`{{{`b}}}"),
            ("``a`}``", "{{{a`}}}`}`"),
            ("t ``a`b`` u", "t {{{a`b}}} u"),
        ],
    )
    def test_code_spans(self, markdown, expected):
        assert markdown_to_tracwiki(markdown) == expected

    def test_double_backtick_span_in_a_table_cell(self):
        # The table-row stash (`_CODE_SPAN_RE`) reads single-backtick
        # spans only, so it takes the inner `a` of ``a`b`` out; the cell
        # must still come out whole.
        md = "| h | k |\n|---|---|\n| ``a`b`` | `y` |\n"
        assert markdown_to_tracwiki(md) == (
            "||=h=||=k=||\n||{{{a`b}}}||`y`||"
        )

    def test_double_backtick_span_with_a_pipe_in_a_table_cell(self):
        md = "| h | k |\n|---|---|\n| ``a\\|b`c`` | z |\n"
        out = markdown_to_tracwiki(md)
        assert "{{{" in out and "}}}" in out
        assert out.count("||") == 6, out


@pytest.mark.live
def test_live_code_span_forms_render_as_adjacent_code():
    from tests.live_helpers import TEST_INSTANCE, trac_test_registry
    from trac_mcp_server.config_bootstrap import bootstrap_config
    from trac_mcp_server.core.client import TracClient

    config, _ = bootstrap_config()
    client = TracClient(
        trac_test_registry(config).resolve(TEST_INSTANCE)
    )
    cases = {
        "``a`b``": ["a`b"],
        "```a``b```": ["a``b"],
        "`` `x` ``": ["`x`"],
        "``a}}}`b``": ["a}}}", "`b"],
        "``a`}``": ["a`", "}"],
        "``}}}`}}}``": ["}}}", "`", "}}}"],
    }
    for markdown, codes in cases.items():
        html = client.wiki_to_html(markdown_to_tracwiki(markdown))
        found = re.findall(r"<code[^>]*>(.*?)</code>", html, re.S)
        assert found == codes, (markdown, html)
        # Nothing but code elements: no stray `}}` or backtick as text.
        rest = re.sub(r"<code[^>]*>.*?</code>", "", html, flags=re.S)
        assert re.sub(r"</?p>|\s", "", rest) == "", (markdown, html)
