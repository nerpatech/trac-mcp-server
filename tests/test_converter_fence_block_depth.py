"""A fence body whose ``{{{`` / ``}}}`` lines do not balance (ticket #293).

``block_code`` emits a Markdown fence body verbatim inside ``{{{ }}}``. Trac
counts block depth over those lines with its own rule (Trac 1.6,
``trac/wiki/parser.py:142`` and ``trac/wiki/formatter.py:1181,1315-1319``):

* a line OPENS a level iff it has no ``}}}`` and ``_startblock_re`` matches
  it (start-anchored, leading whitespace allowed, ``{{{`` then ``#!proc`` or
  end of line);
* otherwise it CLOSES a level iff ``line.strip() == "}}}"``.

A stray closer ends the code block early and the rest of the fence renders
as wiki markup; an unclosed opener nests a level and the rest of the page
vanishes into the code block. Both used to convert with no warning. They are
now refused; balanced nesting (tickets #72, #88) converts byte for byte as
before.
"""

import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    markdown_to_tracwiki,
)

STRAY_MSG = "no `{{{` open before it"
UNCLOSED_MSG = "opens a `{{{` block that nothing closes"


def _fence(body: str, info: str = "") -> str:
    return f"```{info}\n{body}\n```"


class TestTicketReproductions:
    def test_stray_closer_is_refused(self):
        md = "```\nif x:\n}}}\nmore\n```\n\nAfter."
        with pytest.raises(ValueError) as exc:
            markdown_to_tracwiki(md)
        msg = str(exc.value)
        assert msg.startswith("markdown_to_tracwiki:")
        assert "line 2 of the fence body, '}}}'" in msg
        assert STRAY_MSG in msg
        assert "render the rest of the fence as wiki markup" in msg
        assert "(ticket #293)" in msg
        assert 'format="tracwiki"' in msg
        assert "Balance every `{{{` opener" in msg

    def test_unclosed_opener_is_refused(self):
        md = "```\n{{{#!python\n```\n\nAfter the fence.\n\n# Heading"
        with pytest.raises(ValueError) as exc:
            markdown_to_tracwiki(md)
        msg = str(exc.value)
        assert msg.startswith("markdown_to_tracwiki:")
        assert "line 1 of the fence body, '{{{#!python'" in msg
        assert UNCLOSED_MSG in msg
        assert "swallow the rest of the page" in msg
        assert "(ticket #293)" in msg
        assert 'format="tracwiki"' in msg

    def test_unclosed_names_the_last_unmatched_opener(self):
        md = _fence("{{{\na\n{{{#!python\nb\n}}}\n{{{\nc")
        with pytest.raises(ValueError) as exc:
            markdown_to_tracwiki(md)
        msg = str(exc.value)
        assert "line 6 of the fence body, '{{{'" in msg
        assert UNCLOSED_MSG in msg

    def test_stray_closer_after_balanced_pair_is_refused(self):
        md = _fence("{{{\na\n}}}\n}}}")
        with pytest.raises(ValueError) as exc:
            markdown_to_tracwiki(md)
        assert "line 4 of the fence body, '}}}'" in str(exc.value)


class TestTracRuleForOpenersAndClosers:
    def test_closer_with_surrounding_whitespace_is_stray(self):
        md = _fence("a\n  }}}  \nb")
        with pytest.raises(ValueError) as exc:
            markdown_to_tracwiki(md)
        msg = str(exc.value)
        assert "line 2 of the fence body, '  }}}  '" in msg
        assert STRAY_MSG in msg

    def test_indented_opener_counts(self):
        md = _fence("a\n  {{{\nb")
        with pytest.raises(ValueError) as exc:
            markdown_to_tracwiki(md)
        msg = str(exc.value)
        assert "line 2 of the fence body, '  {{{'" in msg
        assert UNCLOSED_MSG in msg

    def test_space_before_processor_counts_as_opener(self):
        md = _fence("{{{ #!python\nx")
        with pytest.raises(ValueError) as exc:
            markdown_to_tracwiki(md)
        msg = str(exc.value)
        assert "line 1 of the fence body, '{{{ #!python'" in msg
        assert UNCLOSED_MSG in msg

    def test_opener_with_trailing_whitespace_counts(self):
        md = _fence("{{{   \nx")
        with pytest.raises(ValueError) as exc:
            markdown_to_tracwiki(md)
        assert UNCLOSED_MSG in str(exc.value)

    def test_brace_line_that_is_not_an_opener_converts(self):
        # No processor and not at end of line: Trac opens no level here.
        assert (
            markdown_to_tracwiki(_fence("{{{ not an opener\nx"))
            == "{{{\n{{{ not an opener\nx\n}}}"
        )

    def test_opener_and_closer_on_one_line_is_neither(self):
        out = markdown_to_tracwiki(_fence("{{{#!python }}}\nx"))
        assert out == "{{{\n{{{#!python }}}\nx\n}}}"

    def test_string_holding_both_delimiters_is_neither(self):
        out = markdown_to_tracwiki(_fence('x = "{{{ }}}"\ny'))
        assert out == '{{{\nx = "{{{ }}}"\ny\n}}}'

    def test_closer_text_inside_a_longer_line_is_not_a_closer(self):
        out = markdown_to_tracwiki(_fence("a }}} b\nc"))
        assert out == "{{{\na }}} b\nc\n}}}"


class TestBalancedNestingUnchanged:
    def test_one_level(self):
        out = markdown_to_tracwiki(_fence("{{{\ninner\n}}}"))
        assert out == "{{{\n{{{\ninner\n}}}\n}}}"

    def test_one_level_with_processor(self):
        out = markdown_to_tracwiki(_fence("{{{#!python\nx\n}}}"))
        assert out == "{{{\n{{{#!python\nx\n}}}\n}}}"

    def test_two_levels(self):
        out = markdown_to_tracwiki(
            _fence("{{{\n{{{#!python\nx\n}}}\ny\n}}}")
        )
        assert out == "{{{\n{{{\n{{{#!python\nx\n}}}\ny\n}}}\n}}}"

    def test_sibling_blocks(self):
        out = markdown_to_tracwiki(_fence("{{{\na\n}}}\n{{{\nb\n}}}"))
        assert out == "{{{\n{{{\na\n}}}\n{{{\nb\n}}}\n}}}"

    def test_plain_fence_without_braces(self):
        assert (
            markdown_to_tracwiki(_fence("x = 1")) == "{{{\nx = 1\n}}}"
        )


class TestWhereTheFenceSits:
    def test_with_info_string_is_checked(self):
        md = "```python\nx = 1\n}}}\ny = 2\n```"
        with pytest.raises(ValueError) as exc:
            markdown_to_tracwiki(md)
        assert "line 2 of the fence body, '}}}'" in str(exc.value)

    def test_with_info_string_unclosed_is_checked(self):
        with pytest.raises(ValueError) as exc:
            markdown_to_tracwiki("```python\n{{{#!python\nx = 1\n```")
        assert UNCLOSED_MSG in str(exc.value)

    def test_with_info_string_balanced_converts(self):
        out = markdown_to_tracwiki("```python\n{{{\nx = 1\n}}}\n```")
        assert out == "{{{#!python\n{{{\nx = 1\n}}}\n}}}"

    def test_in_a_list_item_is_checked(self):
        md = "- item\n\n  ```\n  a\n  }}}\n  b\n  ```\n"
        with pytest.raises(ValueError) as exc:
            markdown_to_tracwiki(md)
        msg = str(exc.value)
        assert "line 2 of the fence body, '}}}'" in msg
        assert STRAY_MSG in msg

    def test_in_a_block_quote_is_checked(self):
        md = "> ```\n> a\n> }}}\n> b\n> ```\n"
        with pytest.raises(ValueError) as exc:
            markdown_to_tracwiki(md)
        msg = str(exc.value)
        assert "line 2 of the fence body, '}}}'" in msg
        assert STRAY_MSG in msg

    def test_balanced_in_a_list_item_converts(self):
        md = "- item\n\n  ```\n  {{{\n  a\n  }}}\n  ```\n"
        assert markdown_to_tracwiki(md) == (
            " * item\n   {{{\n   {{{\n   a\n   }}}\n   }}}"
        )
