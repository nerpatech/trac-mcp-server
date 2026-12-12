"""Markdown -> TracWiki: link labels holding `]` (Trac /trac_mcp_server #265).

Trac ends an unquoted bracket-link label at the first `]`, and reads a
label that is exactly one quoted string as the quotes' content. So
`_bracket_link` writes such a label quoted (`"..."`, else `'...'`, else the
double-bracket form), and the `[text](url)` fallback (a `:` url that is no
TracLink scheme) is prose, so its label gets the prose escapes.
"""

import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    markdown_to_tracwiki,
)

ROWS = {
    "fallback label, numeric shape": (
        "[x[0]](foo:bar)",
        "[x![0]](foo:bar)",
    ),
    "fallback label, CamelCase": (
        "[FooBar x](foo:bar)",
        "[!FooBar x](foo:bar)",
    ),
    "fallback label, toggle": (
        "[a ''b''](foo:bar)",
        "[a !''b!''](foo:bar)",
    ),
    "fallback label, plain": ("[label](foo:bar)", "[label](foo:bar)"),
    "fallback with a path": (
        "[label](foo:bar/baz)",
        "[label](foo:bar/baz)",
    ),
    "quoted shapes and bracket": (
        "[l ['q'] x[0]](http://h)",
        "[http://h \"l ['q'] x[0]\"]",
    ),
    "numeric shape": ("[x[0]](http://h)", '[http://h "x[0]"]'),
    "label is a double-quoted string": (
        '["hi"](http://h)',
        "[http://h '\"hi\"']",
    ),
    "label is a single-quoted string": (
        "['hi'](http://h)",
        "[http://h \"'hi'\"]",
    ),
    "no bracket stays bare": ("[a b](http://h)", "[http://h a b]"),
    "both quote kinds and a bracket": (
        "[a\"b'c\\] d](http://h)",
        "[[http://h|a\"b'c] d]]",
    ),
    "both quote kinds, ends in a bracket": (
        "[a\"b'x[0]](http://h)",
        "[[http://h|a\"b'x[0] ]]",
    ),
    "wiki target": ("[a \\] b](wiki:Foo)", '[wiki:Foo "a ] b"]'),
    "anchor target": ("[x [0]](#anchor)", '[#anchor "x [0]"]'),
    "server-relative target": (
        "[x [0]](//trac_test/ticket/1)",
        '[//trac_test/ticket/1 "x [0]"]',
    ),
    "code span holding a bracket": (
        "[`x[0]`](http://h)",
        '[http://h "`x[0]`"]',
    ),
    "inner link holding a bracket": (
        "[see [wiki:Foo bar] x](http://h)",
        '[http://h "see [wiki:Foo bar] x"]',
    ),
    "code span with a double quote and a bracket": (
        '[x[0] `a"b`](http://h)',
        "[http://h 'x[0] `a\"b`']",
    ),
    "label with both quote kinds around words": (
        '["a" or "b"](http://h)',
        '[http://h \'"a" or "b"\']',
    ),
    "emphasis label starts and ends with a quote": (
        "[*x*](http://h)",
        "[http://h \"''x''\"]",
    ),
    "empty quoted label": (
        '[\\"\\"](http://h)',
        "[http://h '\"\"']",
    ),
    "lone double quote label": (
        '[\\"](http://h)',
        "[http://h '\"']",
    ),
    "quote-bounded label with an inner apostrophe and bracket": (
        '["it\'s [0]"](http://h)',
        '[[http://h|"it\'s [0]" ]]',
    ),
    "internal page": ("[x [0]](Page)", '[wiki:Page "x [0]"]'),
}


@pytest.mark.parametrize(
    ("md", "expected"), ROWS.values(), ids=ROWS.keys()
)
def test_row(md, expected):
    assert markdown_to_tracwiki(md).strip() == expected


def test_a_double_close_inside_the_label_is_split():
    out = markdown_to_tracwiki("[a\"b'c\\]\\] d](http://h)").strip()
    assert out == "[[http://h|a\"b'c] ] d]]"
    assert "]]" not in out[len("[[http://h|") : -2]
