"""Review round 1 of ticket #300: a code span in a link label keeps its `!`."""

from trac_mcp_server.converters.markdown_to_tracwiki import (
    markdown_to_tracwiki,
)


def test_bang_typed_in_a_code_span_survives_a_link_label():
    out = markdown_to_tracwiki("[`!FooBar`](http://x.com)")
    assert out.strip() == "[http://x.com `!FooBar`]"


def test_camelcase_outside_the_span_is_still_unescaped_in_a_label():
    out = markdown_to_tracwiki("[`x` FooBar](http://x.com)")
    assert out.strip() == "[http://x.com `x` FooBar]"


def test_backtick_span_in_a_label_is_quoted_by_the_final_form():
    out = markdown_to_tracwiki("[``a`b``](http://x.com)")
    assert out.strip() == "[http://x.com {{{a`b}}}]"
