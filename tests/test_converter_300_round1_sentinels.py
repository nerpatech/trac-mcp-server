"""Review round 1 of ticket #300: sentinels avoid decoded character references."""

import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    markdown_to_tracwiki,
)

_CHARS = ["\ue000", "\ue001", "\ue002", "\ue003"]


@pytest.mark.parametrize("char", _CHARS)
@pytest.mark.parametrize("form", ["hex", "decimal"])
def test_a_private_use_reference_is_the_character(char, form):
    ref = f"&#x{ord(char):X};" if form == "hex" else f"&#{ord(char)};"
    out = markdown_to_tracwiki(f"x {ref} y")
    assert out.strip() == f"x {char} y"


def test_references_beside_real_emphasis():
    out = markdown_to_tracwiki("&#xE002;**b**&#xE003; and *i* &#xE000;")
    assert out.strip() == "\ue002'''b'''\ue003 and ''i'' \ue000"


def test_reference_pair_does_not_become_emphasis():
    out = markdown_to_tracwiki("x &#xE002;b&#xE003;")
    assert out.strip() == "x \ue002b\ue003"
