"""Emphasis next to a literal `!` (ticket #335).

Trac reads a `!` directly before a toggle token (`''`, `'''`, `//`, `**`)
as an escape: the `!` vanishes, the closer shows as text and the span runs
on. Such a run is written `[[span(!)]]` instead. After a word holding a `:`
(Trac may read it as a link, whose target would swallow the macro) or after
a `[`, the `!` stays as it was, with a warning.
"""

import importlib
import re

import pytest

from tests.test_converter_flavors import (
    CPU_CEILING_S,
    GROWTH_FACTOR,
    GROWTH_LIMIT,
    _growth,
)
from trac_mcp_server.converters.html_to_markdown import (
    trac_html_to_markdown,
)
from trac_mcp_server.converters.markdown_to_tracwiki import (
    convert_with_warnings,
    markdown_to_tracwiki,
)

# The package re-exports the function `markdown_to_tracwiki` under the
# module's name, so the module is imported by path.
converter = importlib.import_module(
    "trac_mcp_server.converters.markdown_to_tracwiki"
)

_SENTINELS = "\ue000\ue001\ue002\ue003"

# (markdown, expected TracWiki)
_WRAPPED = [
    (
        "**Warning!** This text follows.",
        "'''Warning[[span(!)]]''' This text follows.",
    ),
    ("*wow!*", "''wow[[span(!)]]''"),
    ("***wow!***", "'''''wow[[span(!)]]'''''"),
    ("**a *b!***", "'''a ''b[[span(!)]]'''''"),
    ("**wow!!**", "'''wow[[span(!!)]]'''"),
    ("**!**", "'''[[span(!)]]'''"),
    ("Hey!*there*", "Hey[[span(!)]]''there''"),
    ("!**x**", "[[span(!)]]'''x'''"),
    ("Hey!!**x**", "Hey[[span(!!)]]'''x'''"),
    ("# Title **wow!**", "= Title '''wow[[span(!)]]''' ="),
    (
        "| **h!** | b |\n|---|---|\n| **c!** | d |",
        "||='''h[[span(!)]]'''=||=b=||\n||'''c[[span(!)]]'''||d||",
    ),
    (
        "| a:b | **x!** |\n|---|---|\n| 10:30 | **y!** |",
        "||=a:b=||='''x[[span(!)]]'''=||\n"
        "||10:30||'''y[[span(!)]]'''||",
    ),
    ("- **wow!** item", " * '''wow[[span(!)]]''' item"),
    ("> **wow!**", "  '''wow[[span(!)]]'''"),
    ("**'wow!**", "**'wow[[span(!)]]**"),
    ("!*'a'*", "[[span(!)]]//'a'//"),
    ("**Note:!**", "'''Note:[[span(!)]]'''"),
    ("Note:**Read this!**", "Note:'''Read this[[span(!)]]'''"),
    (
        "**see [lab](http://x.com)!**",
        "'''see [http://x.com lab][[span(!)]]'''",
    ),
    (
        "``a`{b`` **wow!** `x`",
        "{{{a`{b}}} '''wow[[span(!)]]''' `x`",
    ),
]

# The `!` stays as before, with a warning.
# (markdown, expected TracWiki, excerpt)
_KEPT = [
    (markdown, f"'''{inner}'''", excerpt)
    for markdown, inner, excerpt in [
        (
            "**see https://example.com!**",
            "see https://example.com!",
            "https://example.com!",
        ),
        ("**see ticket:1!**", "see ticket:1!", "ticket:1!"),
        ("**Note:done!**", "Note:done!", "Note:done!"),
        (
            "**see http://x.com/a,b!**",
            "see http://x.com/a,b!",
            "http://x.com/a,b!",
        ),
        (
            "**see http://x.com/a|b!**",
            "see http://x.com/a|b!",
            "http://x.com/a|b!",
        ),
        ("**see #3:done!**", "see #3:done!", "#3:done!"),
        ("**me@x.com:foo!**", "me@x.com:foo!", "me@x.com:foo!"),
        ('**see wiki:"Page"!**', 'see wiki:"Page"!', 'wiki:"Page"!'),
        ("**[a:b!**", "[a:b!", "[a:b!"),
        ("**[!**", "[!", "[!"),
        ("**`a:b`!**", "`a:b`!", "`a:b`!"),
        ("**10:30!**", "10:30!", "10:30!"),
    ]
] + [
    (
        "https://example.com!*a*",
        "https://example.com!''a''",
        "https://example.com!",
    ),
    (
        "**see *https://example.com*!**",
        "'''see ''https://example.com''!'''",
        "https://example.com!",
    ),
]

_UNCHANGED = [
    ("**wow**!", "'''wow'''!"),
    ("**a! b**", "'''a! b'''"),
    ("**`wow!`**", "'''`wow!`'''"),
    ("```\n**wow!**\n```", "{{{\n**wow!**\n}}}"),
    ("[**wow!**](http://a/b)", "[http://a/b \"'''wow!'''\"]"),
]


def _emphasis_warnings(result):
    return [w for w in result.warnings if w.startswith("Emphasis")]


@pytest.mark.parametrize(
    "markdown, expected",
    _WRAPPED + _UNCHANGED + [(m, e) for m, e, _ in _KEPT],
)
def test_output(markdown, expected):
    assert markdown_to_tracwiki(markdown) == expected


@pytest.mark.parametrize("markdown, expected", _WRAPPED + _UNCHANGED)
def test_no_warning(markdown, expected):
    assert not _emphasis_warnings(convert_with_warnings(markdown))


@pytest.mark.parametrize("markdown, expected, excerpt", _KEPT)
def test_kept_run_warns(markdown, expected, excerpt):
    result = convert_with_warnings(markdown)
    warned = _emphasis_warnings(result)
    assert len(warned) == 1, result.warnings
    assert warned[0].startswith(f'Emphasis next to "{excerpt}"')
    assert "[[span(!)]]" in warned[0]
    assert result.text == expected


def test_a_word_with_two_kept_runs_warns_once():
    result = convert_with_warnings("x:y,!*b*!*c*")
    assert result.text == "x:y,!''b''!''c''"
    assert len(_emphasis_warnings(result)) == 1, result.warnings


def test_long_excerpt_is_cut():
    url = "http://x.com/a,bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    result = convert_with_warnings(f"**{url}!**")
    assert _emphasis_warnings(result)[0].startswith(
        f'Emphasis next to "{url[:40]}..."'
    )


def test_kept_run_blocks_the_creole_form():
    result = convert_with_warnings("**'see http://x.com/a,b!**")
    assert result.text == "''''see http://x.com/a,b!'''"
    warned = _emphasis_warnings(result)
    assert any(w.startswith("Emphasis around") for w in warned)
    assert any(w.startswith("Emphasis next to") for w in warned)


def test_creole_warning_no_longer_cites_the_ticket():
    warned = _emphasis_warnings(
        convert_with_warnings("*'see http://x/y'*")
    )
    assert warned and "#335" not in warned[0]


@pytest.mark.parametrize(
    "markdown, expected",
    [
        (
            "# Title **wow!**",
            "= Title '''wow[[span(!)]]''' = #title-wow",
        ),
    ],
)
def test_heading_slug_is_unchanged(markdown, expected):
    assert (
        markdown_to_tracwiki(markdown, heading_anchors=True) == expected
    )


@pytest.mark.parametrize(
    "markdown",
    [m for m, _ in _WRAPPED + _UNCHANGED]
    + [m for m, _, _ in _KEPT]
    + ["**unclosed! *x"],
)
def test_no_sentinel_leaks(markdown):
    out = markdown_to_tracwiki(markdown)
    assert not any(ch in out for ch in _SENTINELS + "\x00")


def test_round_trip_reads_the_macro_back():
    html = "<p><strong>wow<span>!</span></strong></p>"
    assert trac_html_to_markdown(html, "").text.strip() == "**wow!**"


# -- Linear time -------------------------------------------------------------

_HOSTILE = {
    "runs in one word": lambda n: "a!*b*" * n,
    "bang run": lambda n: "!" * n,
    "bang run then emphasis": lambda n: "!" * n + "*a*",
    "kept word": lambda n: "x:y,!*b*" * n,
    "open brackets": lambda n: "[a:b " * n + "!*c*",
}

# The helper on its own, on text holding sentinels.
_S = _SENTINELS[0]
_HELPER_HOSTILE = {
    "colons": lambda n: "a:" * n + "!" + _S,
    "pipes in a word": lambda n: "a|" * n + "!" + _S,
    "pipes": lambda n: "|" * n + "!" + _S,
    "brackets": lambda n: ("[!" + _S) * n,
    "many runs": lambda n: ("!" + _S) * n,
    "long word, many runs": lambda n: "a" * n + ("!" + _S) * n,
    "kept, many runs": lambda n: "x:y," + ("!" + _S) * n,
}


def _assert_linear(fn, build, n):
    ratio, small, big = _growth(fn, build, n, repeats=7)
    assert ratio < GROWTH_LIMIT, (
        f"CPU time grew {ratio:.1f}x for {GROWTH_FACTOR}x the input: "
        f"{small:.4f}s, {big:.4f}s"
    )
    assert big < CPU_CEILING_S


@pytest.mark.parametrize(
    "build", list(_HOSTILE.values()), ids=list(_HOSTILE)
)
def test_conversion_grows_linearly(build):
    _assert_linear(
        convert_with_warnings, build, 64 * 1024 // len(build(1))
    )


@pytest.mark.parametrize(
    "build", list(_HELPER_HOSTILE.values()), ids=list(_HELPER_HOSTILE)
)
def test_bang_scan_grows_linearly(build):
    _assert_linear(
        lambda text: converter._resolve_emphasis(text, _SENTINELS),
        build,
        64 * 1024,
    )


# -- Live: the real renderer on /trac_test ------------------------------------

_LIVE = [
    (
        "**Warning!** more",
        "<strong>Warning<span>!</span></strong> more",
    ),
    ("**wow!!** more", "<strong>wow<span>!!</span></strong> more"),
    ("Hey!*there*", "Hey<span>!</span><em>there</em>"),
    ("**'wow!** more", "<strong>'wow<span>!</span></strong> more"),
    ("**Note:!** more", "<strong>Note:<span>!</span></strong> more"),
]


@pytest.mark.live
@pytest.mark.parametrize("markdown, fragment", _LIVE)
def test_live_emphasis_next_to_a_bang(markdown, fragment):
    from tests.live_helpers import TEST_INSTANCE, trac_test_registry
    from trac_mcp_server.config_bootstrap import bootstrap_config
    from trac_mcp_server.core.client import TracClient

    config, _ = bootstrap_config()
    client = TracClient(
        trac_test_registry(config).resolve(TEST_INSTANCE)
    )
    html = client.wiki_to_html(markdown_to_tracwiki(markdown))
    html = html.replace("&#39;", "'")
    assert fragment in re.sub(r"\s+", " ", html), (markdown, html)
