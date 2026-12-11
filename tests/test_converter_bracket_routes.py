"""Three routes past the bracket escapes of #241 and #249 (ticket #258).

**Measured on Trac's own renderer (`/trac_test`, `convert_preview
format=tracwiki`, render only, 2026-12-11):**

1. *Directly after a bare `word:`* (`Sources:[3]`, `x:['a']`). Trac's shref
   needs a non-empty target that starts with `[\\w/?!#@]` (not `_`), so it
   does not take the bracket and `[3]` / `['a']` link. The plain escape
   shows a visible `!` (`Sources:![3]`). `Sources:[[span()]]![3]` renders
   plain text, with an empty `<span>` and no warning. After a target that
   starts with another character (`x:.[0]`) the bracket links too, and
   `x:.![0]` is plain text. Where the shref does take the bracket (`x:a[0]`,
   `x:/[0]`, `über:x[0]`, `a_b:x[0]`: the scheme can start mid-token at any
   ASCII letter) the shape is plain text bare and shows a `!` escaped.
2. *A backslash-escaped bracket* (`x\\[1]`, `rows\\[0\\]`): mistune's escape
   rule emits the `[` as text, so neither bracket rule sees it and the
   output `x[1]` links. `text()` finds the shape in the merged run (#257).
3. *A character reference inside the span*: the rule wrote the raw bytes,
   so Trac showed a literal `&amp;`.

Every row runs on the mistune the suite is installed with, so the 3.4
(deferred link close) and 3.2/3.3 paths are each covered where that
version is installed (`_DEFERRED_LINK_CLOSE`).
"""

import time

import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    _DEFERRED_LINK_CLOSE,
    markdown_to_tracwiki,
)

SPAN = "[[span()]]!"

# (markdown, tracwiki), each as the acceptance table of the ticket.
ROWS = {
    # -- route 1: a bare `word:` directly before the bracket ------------
    "numeric after a bare colon": (
        "Sources:[3] e",
        f"Sources:{SPAN}[3] e",
    ),
    "quoted after a bare colon": ("x:['a'] e", f"x:{SPAN}['a'] e"),
    "quoted after a known namespace": (
        "wiki:['a'] e",
        f"wiki:{SPAN}['a'] e",
    ),
    "numeric after an intertrac prefix": (
        "auto_pm:[0] e",
        f"auto_pm:{SPAN}[0] e",
    ),
    "dotted scheme": ("a.b:['a'] e", f"a.b:{SPAN}['a'] e"),
    "inside emphasis": ("*x:['a']*", f"''x:{SPAN}['a']''"),
    "inside emphasis, numeric": ("_x:[0]_", f"''x:{SPAN}[0]''"),
    "target starts with a dot": ("x:.[0] e", "x:.![0] e"),
    "non-ascii letter before the scheme": (
        "über:x[0] e",
        "über:x[0] e",
    ),
    "target before the bracket": ("x:a[0] e", "x:a[0] e"),
    "url path before the bracket": (
        "https://e.com/a['b'] e",
        "https://e.com/a['b'] e",
    ),
    # -- route 2: a backslash-escaped bracket ---------------------------
    "escaped numeric after a word": ("x\\[1] e", "x![1] e"),
    "escaped numeric at the start": ("\\[1] e", "![1] e"),
    "escaped range": ("x\\[1:3] e", "x![1:3] e"),
    "both brackets escaped": ("rows\\[0\\] e", "rows![0] e"),
    "escaped quoted, single quotes": ("\\['KEY'] e", "!['KEY'] e"),
    "escaped quoted, double quotes": ('\\["Page"] e', '!["Page"] e'),
    "escaped intertrac prefix": ("\\[trac 12] e", "![trac 12] e"),
    "escaped after a bare colon": (
        "Sources:\\[3] e",
        f"Sources:{SPAN}[3] e",
    ),
    "escaped quoted after a bare colon": (
        "x:\\['a'] e",
        f"x:{SPAN}['a'] e",
    ),
    "escaped after a target": ("x:a\\[0] e", "x:a[0] e"),
    "escaped after a url path": (
        "https://e.com/a\\['b'] e",
        "https://e.com/a['b'] e",
    ),
    "escaped in a link label, escaped close": (
        "[x\\[0\\]](http://e.com)",
        "[http://e.com x[0]]",
    ),
    "escaped quoted in a link label": (
        "[x\\['a'\\]](http://e.com)",
        "[http://e.com x!['a']]",
    ),
    "typed bang before an escaped shape": ("x!\\['a']", "x!!['a']"),
    "typed bang before a shape": ("x!['a']", "x!!['a']"),
    "escaped shape next to a revision": (
        "r12\\[0] e",
        "!r12![0] e",
    ),
    # -- route 3: a character reference inside the span -----------------
    "numeric with a reference": ("x[1?a&amp;b] y", "x![1?a&b] y"),
    "quoted with a reference": ("x['a&amp;b'] y", "x!['a&b'] y"),
    "escaped numeric with a reference": (
        "x\\[1?a&amp;b] y",
        "x![1?a&b] y",
    ),
    "reference after a bare colon": (
        "x:['a&amp;b'] y",
        f"x:{SPAN}['a&b'] y",
    ),
}


@pytest.mark.parametrize(
    ("markdown", "wiki"), list(ROWS.values()), ids=list(ROWS)
)
def test_row(markdown, wiki):
    assert markdown_to_tracwiki(markdown) == wiki


@pytest.mark.parametrize("markdown", [m for m, _ in ROWS.values()])
def test_no_row_has_a_double_bang_it_did_not_type(markdown):
    out = markdown_to_tracwiki(markdown)
    if "!" not in markdown:
        assert "!!" not in out


def test_the_label_row_as_typed_is_not_a_markdown_link():
    """`[x\\[0]](url)`: mistune does not count the escaped `[`, so the
    first `]` closes the label and no link forms (the same on master). The
    shape is escaped as prose."""
    assert markdown_to_tracwiki("[x\\[0]](http://e.com)") == (
        "[x![0]](http://e.com)"
    )


# -- inside a link label -----------------------------------------------------
LABELS = {
    # Not at the label's start: `[x:...` is taken by the
    # `_SINGLE_BRACKET_LINK_RE` pre-stash before mistune runs (a separate
    # defect, not covered here).
    # A macro cannot sit in a label: quoted keeps the plain `!` (#241),
    # numeric stays bare (#249), as the renderers always did.
    "quoted after a bare colon in a label": (
        "[see x:['a'] y](http://e.com)",
        "[http://e.com see x:!['a'] y]",
    ),
    "numeric after a bare colon in a label": (
        "[see x:[0] y](http://e.com)",
        "[http://e.com see x:[0] y]",
    ),
    "numeric in a label": (
        "[a [0] b](http://e.com)",
        "[http://e.com a [0] b]",
    ),
    "escaped numeric after a bare colon in a label": (
        "[see x:\\[0\\] y](http://e.com)",
        "[http://e.com see x:[0] y]",
    ),
    "escaped quoted after a bare colon in a label": (
        "[see x:\\['a'\\] y](http://e.com)",
        "[http://e.com see x:!['a'] y]",
    ),
}


@pytest.mark.parametrize(
    ("markdown", "wiki"), list(LABELS.values()), ids=list(LABELS)
)
def test_label_row(markdown, wiki):
    out = markdown_to_tracwiki(markdown)
    assert out == wiki
    assert SPAN not in out


# -- two paths never escape one shape ----------------------------------------
def test_a_shape_the_rules_took_is_escaped_once_in_a_long_prose_line():
    md = "Sources:[3] a x:['k'] b y\\[1] c z[2] d rows\\[0\\] e"
    assert markdown_to_tracwiki(md) == (
        f"Sources:{SPAN}[3] a x:{SPAN}['k'] b y![1] c z![2] d rows![0] e"
    )


def test_escapes_compose_with_camelcase_toggle_and_report_escapes():
    md = "WiFi x\\[1] ** r5 {3} a\\['K'] //"
    out = markdown_to_tracwiki(md)
    assert out == "!WiFi x![1] !** !r5 !{3} a!['K'] !//"


def test_a_shape_after_a_url_span_is_still_found():
    md = "see https://e.com/p and y\\[1] now"
    assert markdown_to_tracwiki(md) == (
        "see https://e.com/p and y![1] now"
    )


def test_the_run_start_counts_as_a_boundary_after_emphasis():
    # `*a*` ends before the run `x\[1]`: nothing before it, so plain.
    assert markdown_to_tracwiki("*a*x\\[1]") == "''a''x![1]"


# -- linear time -------------------------------------------------------------
def _time(fn):
    start = time.perf_counter()
    fn()
    return time.perf_counter() - start


PATHOLOGICAL = {
    "many escaped numeric shapes": "x\\[0] " * 4000,
    "many escaped shapes, no spaces": "\\[0]" * 4000,
    "many scheme tokens": "x: " * 4000 + "y\\[0]",
    "many scheme tokens glued": "x:" * 1000 + "\\[0]",
    "long run, one shape": "a" * 40000 + "\\[0]",
    "escaped openers, no close": "\\['a' " * 4000,
    "escaped openers, one close": "\\['a' " * 4000 + "]",
    "bare colon shapes": "x:[0] " * 4000,
    "bare colon quoted shapes": "x:['a'] " * 2000,
}


@pytest.mark.parametrize(
    "markdown", list(PATHOLOGICAL.values()), ids=list(PATHOLOGICAL)
)
def test_a_long_run_converts_in_linear_time(markdown):
    if not _DEFERRED_LINK_CLOSE and "[0] " in markdown[:8]:
        pytest.skip(
            "mistune 3.2/3.3 rescan per `[` in their own parser"
        )
    assert _time(lambda: markdown_to_tracwiki(markdown)) < 10.0
