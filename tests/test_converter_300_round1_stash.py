"""Review round 1 of ticket #300: the code-span stash keeps the source."""

import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    markdown_to_tracwiki,
)


class TestStashKeepsTheDelimiters:
    def test_fenced_block_keeps_a_multi_backtick_span(self):
        md = "```\nx = ``a`b`` y\n```\n"
        assert (
            markdown_to_tracwiki(md).strip()
            == "{{{\nx = ``a`b`` y\n}}}"
        )

    def test_macro_keeps_a_multi_backtick_span(self):
        out = markdown_to_tracwiki("[[``x`y``]]")
        assert "[[``x`y``]]" in out

    def test_padding_is_kept_outside_a_code_span_too(self):
        md = "```\na `` `x` `` b\n```\n"
        assert (
            markdown_to_tracwiki(md).strip()
            == "{{{\na `` `x` `` b\n}}}"
        )

    @pytest.mark.parametrize(
        "md, expected",
        [
            ("``a`b``", "{{{a`b}}}"),
            ("`` `x` ``", "{{{`x`}}}"),
            ("`x`", "`x`"),
        ],
    )
    def test_a_parsed_span_is_unchanged(self, md, expected):
        assert markdown_to_tracwiki(md).strip() == expected
