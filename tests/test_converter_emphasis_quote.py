"""Emphasis next to a literal quote (ticket #300, CG9b).

`*'a'*` was written `'''a'''`: Trac reads the `'` as part of a bold token.
A span whose own token would touch a literal `'` is written with Trac's
WikiCreole tokens (`//` italic, `**` bold) instead, decided in a final pass
(`_resolve_emphasis`) because the right-hand neighbour is not known when the
span is written. The creole form is wrong in a few places (a URL in italic,
a `/` or `:` beside the italic, a `*` beside the bold): those keep the quote
form and warn.
"""

import re

import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    convert_with_warnings,
    markdown_to_tracwiki,
)

_SENTINELS = "\ue000\ue001\ue002\ue003"

# (markdown, expected TracWiki)
_CREOLE = [
    ("*'a'*", "//'a'//"),
    ("**'a'**", "**'a'**"),
    ("*x*'s", "//x//'s"),
    ("'*x*", "'//x//"),
    ("*a'*", "//a'//"),
    ("**it''**", "**it!''**"),
    ("''**b**", "!''**b**"),
    ("''*x*", "!''//x//"),
    ("***'x'***", "''**'x'**''"),
    ("a/**'b'**/c", "a/**'b'**/c"),
    ("*'x:y z'*", "//'x:y z'//"),
    ("*'see: done'*", "//'see: done'//"),
    ("**'Note:done'**", "**'Note:done'**"),
    ("- *'a'* item", " * //'a'// item"),
    (
        "| h | k |\n|---|---|\n| *'a'* | **b** |",
        "||=h=||=k=||\n||//'a'//||'''b'''||",
    ),
]

# No literal quote touches a token: today's output, byte for byte.
_UNCHANGED = [
    ("*a*", "''a''"),
    ("**a**", "'''a'''"),
    ("***x***", "'''''x'''''"),
    ("___x___", "'''''x'''''"),
    ("*a **b** c*", "''a '''b''' c''"),
    ("**a *b* c**", "'''a ''b'' c'''"),
    ("*a 'b' c*", "''a 'b' c''"),
    ("*a*\n*b*", "''a''\n''b''"),
    ("*x*''s", "''x''!''s"),
    ("*x*[[BR]]", "''x''[[BR]]"),
    ("[*x*](http://a/b)", "[http://a/b \"''x''\"]"),
    ("[**'x'**](http://a/b)", "[http://a/b \"''''x''''\"]"),
    ("# *x* y", "= ''x'' y ="),
]

# The creole form is wrong here: the quote form is kept, with a warning.
_HAZARDS = [
    ("*'see http://x/y'*", "'''see http://x/y'''"),
    ("x:*'a'*", "x:'''a'''"),
    ("x/*'a'*", "x/'''a'''"),
    ("*'a'*/y", "'''a'''/y"),
    ("**'a\\***", "''''a*'''"),
    ("*'a/*", "'''a/''"),
    ("*'Note:done'* more", "'''Note:done''' more"),
    ("*'see ticket:12'*", "'''see ticket:12'''"),
    ("*'see wiki:Page/'*", "'''see wiki:Page/'''"),
]


@pytest.mark.parametrize(
    "markdown, expected", _CREOLE + _UNCHANGED + _HAZARDS
)
def test_output(markdown, expected):
    assert markdown_to_tracwiki(markdown) == expected


@pytest.mark.parametrize("markdown, expected", _CREOLE + _UNCHANGED)
def test_no_warning_when_the_form_is_safe(markdown, expected):
    result = convert_with_warnings(markdown)
    assert not [w for w in result.warnings if w.startswith("Emphasis")]


@pytest.mark.parametrize("markdown, expected", _HAZARDS)
def test_hazard_warns_and_names_the_span(markdown, expected):
    result = convert_with_warnings(markdown)
    warned = [w for w in result.warnings if w.startswith("Emphasis")]
    assert len(warned) == 1, result.warnings
    assert result.text == expected


def test_warning_names_the_span_text():
    result = convert_with_warnings("*'see http://x/y'*")
    assert any(
        w.startswith("Emphasis around \"'see http://x/y'\"")
        for w in result.warnings
    )


@pytest.mark.parametrize(
    "markdown",
    [m for m, _ in _CREOLE + _UNCHANGED + _HAZARDS]
    + ["*a* **b** `c` [d](http://e) ''", "**unclosed *x"],
)
def test_no_sentinel_leaks(markdown):
    out = markdown_to_tracwiki(markdown)
    assert not any(ch in out for ch in _SENTINELS)


def test_private_use_characters_in_the_input_survive():
    # The converter's own sentinels are chosen from characters the input
    # does not hold, so typed ones are never read as tokens.
    md = "a \ue000b\ue001 \ue002 *'x'* \ue003"
    assert (
        markdown_to_tracwiki(md)
        == "a \ue000b\ue001 \ue002 //'x'// \ue003"
    )


def test_heading_slug_ignores_emphasis_tokens():
    out = markdown_to_tracwiki("# *'x'* y", heading_anchors=True)
    assert out == "= //'x'// y = #x-y"


def test_creole_form_in_a_link_label_stays_quote_tokens():
    # Trac formats nothing in a label; the label reads as before.
    out = markdown_to_tracwiki("[*'x'*](http://a/b)")
    assert out == "[http://a/b \"'''x'''\"]"


# -- Live: the real renderer on /trac_test ---------------------------------

_LIVE = [
    ("*'a'*", "<em>'a'</em>"),
    ("**'a'**", "<strong>'a'</strong>"),
    ("*x*'s", "<em>x</em>'s"),
    ("'*x*", "'<em>x</em>"),
    ("*a'*", "<em>a'</em>"),
    ("**it''**", "<strong>it''</strong>"),
    ("''**b**", "''<strong>b</strong>"),
    ("''*x*", "''<em>x</em>"),
    ("***'x'***", "<em><strong>'x'</strong></em>"),
    ("a/**'b'**/c", "a/<strong>'b'</strong>/c"),
    ("*'x:y z'* more", "<em>'x:y z'</em> more"),
    ("*'see: done'* more", "<em>'see: done'</em> more"),
    ("**'Note:done'** more", "<strong>'Note:done'</strong> more"),
]


@pytest.mark.live
@pytest.mark.parametrize("markdown, fragment", _LIVE)
def test_live_emphasis_next_to_a_quote(markdown, fragment):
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


# The quote form is kept for a TracLink-shaped last word: the span must
# still close before " more" (the creole form lost the closing `//` to the
# short link's target).
_LIVE_LINK_SHAPED = [
    "*'Note:done'* more",
    "*'see ticket:12'* more",
    "*'see wiki:Page/'* more",
]


@pytest.mark.live
@pytest.mark.parametrize("markdown", _LIVE_LINK_SHAPED)
def test_live_link_shaped_last_word_closes(markdown):
    from tests.live_helpers import TEST_INSTANCE, trac_test_registry
    from trac_mcp_server.config_bootstrap import bootstrap_config
    from trac_mcp_server.core.client import TracClient

    config, _ = bootstrap_config()
    client = TracClient(
        trac_test_registry(config).resolve(TEST_INSTANCE)
    )
    html = client.wiki_to_html(markdown_to_tracwiki(markdown))
    html = re.sub(r"\s+", " ", html.replace("&#39;", "'"))
    assert re.search(r"</(strong|em)> more </p>", html), (
        markdown,
        html,
    )
