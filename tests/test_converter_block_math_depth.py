"""Display math whose ``{{{`` / ``}}}`` lines do not balance (ticket #316).

``block_math`` wraps a formula verbatim in ``{{{#!latex ... }}}``, so a bare
``}}}`` line closes Trac's block early and an unclosed ``{{{`` line swallows
the rest of the page. Reached only through the ``chatgpt`` flavour's
``\\[ ... \\]``. Same rule and refusal as ``block_code`` (#293); a balanced
body converts byte for byte as before.
"""

import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    markdown_to_tracwiki,
)

STRAY_MSG = "is a `}}}` with no `{{{` open before it"
UNCLOSED_MSG = "opens a `{{{` block that nothing closes"


def _conv(md: str) -> str:
    return markdown_to_tracwiki(md, flavor="chatgpt")


class TestRefused:
    def test_stray_closer_is_refused(self):
        with pytest.raises(ValueError) as exc:
            _conv("\\[\na\n}}}\nb\n\\]\n")
        msg = str(exc.value)
        assert msg.startswith("markdown_to_tracwiki:")
        assert "display math block 1, line 2 of its body, '}}}'" in msg
        assert STRAY_MSG in msg
        assert "render the rest of the formula as wiki markup" in msg
        assert "(ticket #316)" in msg
        assert 'format="tracwiki"' in msg
        assert (
            "Balance every `{{{` opener line inside the formula" in msg
        )

    def test_unclosed_opener_is_refused(self):
        with pytest.raises(ValueError) as exc:
            _conv("\\[\n{{{\n\\]\n")
        msg = str(exc.value)
        assert msg.startswith("markdown_to_tracwiki:")
        assert "display math block 1, line 1 of its body, '{{{'" in msg
        assert UNCLOSED_MSG in msg
        assert "swallow the rest of the page into the math block" in msg
        assert "(ticket #316)" in msg
        assert 'format="tracwiki"' in msg

    def test_unclosed_names_the_last_unmatched_opener(self):
        with pytest.raises(ValueError) as exc:
            _conv("\\[\n{{{\na\n{{{#!python\nb\n}}}\n{{{\nc\n\\]\n")
        msg = str(exc.value)
        assert "line 6 of its body, '{{{'" in msg
        assert UNCLOSED_MSG in msg

    def test_second_block_is_numbered_two(self):
        md = "\\[\nx = 1\n\\]\n\n\\[\na\n}}}\n\\]\n"
        with pytest.raises(ValueError) as exc:
            _conv(md)
        assert "display math block 2, line 2 of its body" in str(
            exc.value
        )


class TestStillConverts:
    def test_balanced_body_unchanged(self):
        assert (
            _conv("\\[\n{{{\nx\n}}}\n\\]\n")
            == "{{{#!latex\n{{{\nx\n}}}\n}}}"
        )

    def test_ordinary_display_math(self):
        assert _conv("\\[\nx = 1\n\\]\n") == "{{{#!latex\nx = 1\n}}}"

    def test_default_flavour_never_reaches_block_math(self):
        # Prose, not display math: no #316 refusal.
        out = markdown_to_tracwiki("\\[\na\n}}}\nb\n\\]\n")
        assert isinstance(out, str)
