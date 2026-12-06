"""Numeric changeset and log bracket shapes in prose (ticket #249).

**Measured on Trac's own renderer (this host, render only; Trac 1.6,
trac/versioncontrol/web_ui/changeset.py and log.py):** a bracket holding a
number renders as a changeset or log link, so Markdown prose such as
``x[0]`` or ``rows[12]`` becomes one (and the write gate refuses the push).
Rendered as links: ``x[0]``, ``rows[12]``, ``x[1:3]``, ``x[0,1]``,
``x[1-3]``, ``x[deadbeef]``, ``x[12/path]``, ``x[1:3/p]``, ``x[12?a]``,
``x[12#b]`` and ``x[trac 12]`` (a known InterTrac prefix).
Rendered as plain text (not a link): ``x[0, 1]``, ``x[1.5]``, ``x[-1]``,
``x[0:]``, ``x[:3]``, ``x[i+1]``, ``x[.5]``, ``x[n-1:n]``, ``x[cafe]`` (hex
shorter than 8) and, where Trac's regex matches but the link resolver gives
up, ``x[abc 12]``, ``x[ 12]``, ``x[abc12]`` (an unknown prefix).

Trac's ``!`` escape on every shape that matches the pattern renders plain
text with no visible bang (measured for all of the above, the unknown
prefixes and ``x![-1]``, ``x![i+1]``, ``x![.5]`` included), so the rule
escapes every match of the mirrored pattern. Inside a Trac bracket-link
label the escape is NOT consumed (``[http://x a ![0] b]`` renders the
label ``a ![0``) while the bare ``[http://x a [0] b]`` links nothing, so a
label is left alone, unlike the quoted bracket of #241.

**Write leg.** A mistune inline rule (registered before ``link``) turns a
match in prose into a ``numeric_bracket`` token, which the renderer writes
with the ``!``. Real links come first; a scheme run before the shape and a
link label are left as they were.
"""

import time

import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    _DEFERRED_LINK_CLOSE,
    markdown_to_tracwiki,
)

ESCAPED = {
    "index": ("x[0] y", "x![0] y"),
    "word and number": ("rows[12] y", "rows![12] y"),
    "colon range": ("x[1:3] y", "x![1:3] y"),
    "comma list": ("x[0,1] y", "x![0,1] y"),
    "dash range": ("x[1-3] y", "x![1-3] y"),
    "long hex": ("x[deadbeef] y", "x![deadbeef] y"),
    "number and path": ("x[12/path] y", "x![12/path] y"),
    "range and path": ("x[1:3/p] y", "x![1:3/p] y"),
    "number and query": ("x[12?a] y", "x![12?a] y"),
    "number and fragment": ("x[12#b] y", "x![12#b] y"),
    "known intertrac prefix": ("x[trac 12] y", "x![trac 12] y"),
    # Trac's regex matches these but its link resolver yields text; the
    # escape renders as plain text too, measured.
    "unknown prefix with a space": ("x[abc 12] y", "x![abc 12] y"),
    "leading space": ("x[ 12] y", "x![ 12] y"),
    "unknown prefix, no space": ("x[abc12] y", "x![abc12] y"),
    # These match Trac's pattern but resolve to text, so the escape is
    # harmless noise in the stored text. It is kept so that the regex stays
    # an exact mirror of Trac's (no exclusion rule to justify).
    "match that resolves to text: minus one": ("x[-1] y", "x![-1] y"),
    "match that resolves to text: i plus one": (
        "x[i+1] y",
        "x![i+1] y",
    ),
    "match that resolves to text: dot five": ("x[.5] y", "x![.5] y"),
    # Trac's RANGES allow a zero-width space after a comma (U+200B).
    "comma, zero-width space": ("x[0,\u200b1] y", "x![0,\u200b1] y"),
    "chained": ("m[0][1]", "m![0]![1]"),
    # A `!` in Markdown is a literal character, and Trac reads `!` before a
    # bracket as its escape, so a typed one is not an escape.
    "a typed bang is a literal": ("Wow![0] ok", "Wow!![0] ok"),
    "list item": ("- a[0]", " * a![0]"),
    "table cell": (
        "| h |\n|---|\n| d[0] |",
        "||=h=||\n||d![0]||",
    ),
    "heading": ("# a[0]", "= a![0] ="),
}


@pytest.mark.parametrize(
    ("markdown", "wiki"),
    list(ESCAPED.values()),
    ids=list(ESCAPED),
)
def test_a_numeric_bracket_in_prose_gets_the_escape(markdown, wiki):
    assert markdown_to_tracwiki(markdown) == wiki


UNCHANGED = {
    "comma and space": "x[0, 1] y",
    "decimal": "x[1.5] y",
    "open range at the end": "x[0:] y",
    "open range at the start": "x[:3] y",
    "expression range": "x[n-1:n] y",
    "short hex": "x[cafe] y",
    "code span": "`x[0]`",
    "bare url": "http://e.com/a[0] z",
}


@pytest.mark.parametrize(
    "markdown", list(UNCHANGED.values()), ids=list(UNCHANGED)
)
def test_text_trac_does_not_link_is_unchanged(markdown):
    assert markdown_to_tracwiki(markdown) == markdown


def test_a_fenced_code_block_is_unchanged():
    assert markdown_to_tracwiki("```\nx[0]\n```") == "{{{\nx[0]\n}}}"


# Each expected value below is what master gave before ticket #249: a real
# Markdown link keeps mistune's conversion even when its label or reference
# is a number.
REAL_LINKS = {
    "inline link": ("[1](http://x)", "[http://x 1]"),
    "full reference link": (
        "[1][r]\n\n[r]: http://x",
        "[http://x 1]",
    ),
    "shortcut reference link": (
        "see [1].\n\n[1]: http://x",
        "see [http://x 1].",
    ),
    "image": ("![1](x.png)", "[[Image(x.png)]]"),
    # A real link directly after a `word:` is not a scheme-run escape: the
    # rule tries mistune's link parser before the scheme-run check.
    "inline link after a colon": (
        "Note:[1](http://x)",
        "Note:[http://x 1]",
    ),
    "shortcut reference link after a colon": (
        "see:[1].\n\n[1]: http://x",
        "see:[http://x 1].",
    ),
}


@pytest.mark.parametrize(
    ("markdown", "wiki"),
    list(REAL_LINKS.values()),
    ids=list(REAL_LINKS),
)
def test_a_real_link_keeps_its_conversion(markdown, wiki):
    assert markdown_to_tracwiki(markdown) == wiki


def test_a_link_label_holding_a_numeric_bracket_gets_no_escape():
    """Pinned to master: the escape would show as a visible `!` inside a
    Trac bracket-link label, and the bare form links nothing."""
    assert markdown_to_tracwiki("[a [0] b](http://x)") == (
        "[http://x a [0] b]"
    )


# -- mistune 3.4 resolves a link at its `]` (ticket #263) ----------------------
#
# Under mistune 3.2/3.3 `parse_link` answered at the `[`; 3.4 pushes an
# opener and decides at the `]`. These rows pin the shapes where the two
# differ, and every expected value below is what the 3.2 code gave (both
# versions must produce it).
DEFERRED_CLOSE = {
    # A shape inside a real link label is plain text there, and must not
    # close the link's own opener early.
    "inside a real link label": (
        "[x[0] docs](http://e.com)",
        "[http://e.com x[0] docs]",
    ),
    "inside a real link label, then prose": (
        "[x[0] z](http://e.com) and a[1]",
        "[http://e.com x[0] z] and a![1]",
    ),
    # `!` before a shape is a typed literal, but before a real image it is
    # the image marker.
    "a real image after a bang": (
        "![0](http://e.com/i.png)",
        "[[Image(http://e.com/i.png)]]",
    ),
    "a typed bang before a shape": ("Wow![0]", "Wow!![0]"),
    # `(` follows the shape but starts no destination.
    "a paren that is not a destination": (
        "x[0](a b) y",
        "x![0](a b) y",
    ),
    "an open paren at the end": ("x[0](  y", "x![0](  y"),
    # A reference definition exists, but not for this shape.
    "a definition that does not match": (
        "x[0] y\n\n[b]: http://x",
        "x![0] y",
    ),
}


@pytest.mark.parametrize(
    ("markdown", "wiki"),
    list(DEFERRED_CLOSE.values()),
    ids=list(DEFERRED_CLOSE),
)
def test_a_numeric_bracket_where_mistune_decides_at_the_close(
    markdown, wiki
):
    assert markdown_to_tracwiki(markdown) == wiki


# The escape is decided by where the shape RENDERS, not by where mistune
# parsed it (ticket #263 review): a shape that is not a real link is always
# a `numeric_bracket` token, written raw inside a link's label (Trac does
# not consume the `!` there) and with the `!` everywhere else.
#
# On 3.4 an inner link inside an outer label deactivates the outer opener
# (CommonMark), so no outer link forms and the shape is prose: it needs the
# escape. On 3.2/3.3 the outer link wins and the label is raw text.
INNER_LINK_IN_LABEL = {
    "inline destination": (
        "[x[0] [b](http://u)](http://v)",
        "[x![0] [http://u b]](http://v)",
        "[http://v x[0] [b](http://u)]",
    ),
    "reference label": (
        "[[0] [b](http://u)][r]\n\n[r]: http://r",
        "[![0] [http://u b]][http://r r]",
        "[http://r [0] [b](http://u)]",
    ),
}


@pytest.mark.parametrize(
    ("markdown", "wiki_34", "wiki_32"),
    list(INNER_LINK_IN_LABEL.values()),
    ids=list(INNER_LINK_IN_LABEL),
)
def test_a_shape_beside_an_inner_link_follows_the_outer_one(
    markdown, wiki_34, wiki_32
):
    expected = wiki_34 if _DEFERRED_LINK_CLOSE else wiki_32
    assert markdown_to_tracwiki(markdown) == expected


EMPHASIS_AND_HTML = {
    # mistune 3.4 leaves the emphasis delimiter in the source the scheme-run
    # scan reads; `x:` is a scheme run all the same.
    "emphasis before a scheme run": ("_x:[0]_", "''x:[0]''"),
    "strong and emphasis before a scheme run": (
        "**_x:[0]_**",
        "'''''x:[0]'''''",
    ),
    "shape right after the opening delimiter": (
        "x:_[0]_",
        "x:''![0]''",
    ),
    # `~~` is strikethrough (#294), a delimiter like `_`: `x:` is a scheme
    # run all the same, so the shape is not escaped. Escaped, Trac reads
    # `~~x:![0]~~` as an InterTrac link to `![0` (measured on Trac 1.6).
    "strikethrough before a scheme run": ("~~x:[0]~~", "~~x:[0]~~"),
    # `<a name=q>` sets `in_link` in mistune, but is no link label.
    "inside an inline-html anchor": (
        "<a name=q> y[0] z",
        "<a name=q> y![0] z",
    ),
}


@pytest.mark.parametrize(
    ("markdown", "wiki"),
    list(EMPHASIS_AND_HTML.values()),
    ids=list(EMPHASIS_AND_HTML),
)
def test_a_numeric_bracket_beside_emphasis_or_inline_html(
    markdown, wiki
):
    assert markdown_to_tracwiki(markdown) == wiki


def test_an_unclosed_delimiter_before_a_bare_scheme_run():
    """KNOWN RESIDUAL (Trac #264). An unclosed `_` or `*` directly before
    a bare `word:` is plain text on both versions, but on 3.4 it still
    ends the scheme-run token, so the shape after `x:` is left bare where
    3.2 escapes it. Bare `word:` prefixes are wrong both ways in Trac and
    are being redesigned on #264, so the 3.4 output is pinned, not fixed."""
    for md in ("_x:[0]", "*x:[0]"):
        expected = md if _DEFERRED_LINK_CLOSE else md[:-3] + "![0]"
        assert markdown_to_tracwiki(md) == expected


# Unclosed openers make `[`-matching quadratic if every shape rescans to the
# end of the source (1.3 s at n=100 on mistune 3.4, 8x per doubling).
@pytest.mark.skipif(
    not _DEFERRED_LINK_CLOSE,
    reason="mistune 3.2/3.3 rescan to the end of the source per `[` in "
    "their own link parser (5 s here at n=2000, unchanged from before "
    "#263); the bound is for the 3.4 path's bracket map",
)
@pytest.mark.parametrize(
    "markdown",
    [
        "[" * 2000 + "[0] " * 2000,
        "[0 [b] " * 2000,
    ],
    ids=["open run, then shapes", "unclosed nested label"],
)
def test_many_open_brackets_and_shapes_convert_in_linear_time(markdown):
    start = time.perf_counter()
    markdown_to_tracwiki(markdown)
    # 10 s, not tighter: the bracket map takes about 0.05 s at n=2000 and the
    # per-shape rescan about 100 s or more, so the bound keeps a margin of
    # 200x either way and cannot flake on a loaded runner.
    assert time.perf_counter() - start < 10.0


# -- Linear time: the regex must not backtrack catastrophically ---------------

# Sized so that the first version of the regex (three optional tails, an
# unbounded lazy prefix) took well over a minute on each: cubic in the
# `?#` run (49 s at 4000 characters), quadratic in the `a` runs (32 s at
# 20000). The bound is generous; a linear-time regex takes milliseconds.
PATHOLOGICAL = {
    "tails": "x[1/" + "?#" * 5000,
    "unclosed hex run": "x[" + "a" * 40000,
    "closed hex run": "x[" + "a" * 40000 + "z]",
    "comma list": "x[" + "1," * 20000,
    "range list": "x[" + "1-1," * 10000,
}


@pytest.mark.parametrize(
    "markdown", list(PATHOLOGICAL.values()), ids=list(PATHOLOGICAL)
)
def test_a_pathological_bracket_converts_in_linear_time(markdown):
    start = time.perf_counter()
    markdown_to_tracwiki(markdown)
    assert time.perf_counter() - start < 2.0
