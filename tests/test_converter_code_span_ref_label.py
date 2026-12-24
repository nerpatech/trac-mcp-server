"""A reference label that holds a code span (Trac /trac_mcp_server #342).

The stash gives each code span its own placeholder, so the label of a
definition never equalled the label of a reference, and both stayed as
typed. Labels are compared as typed now, where a definition is stored and
where a reference is looked up. Real case: `CONTRIBUTING.md` of node-gyp.
"""

import itertools
import re

import mistune
import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    convert_with_warnings,
    markdown_to_tracwiki,
)

_URL = "https://e.com/cfg"
_DEF = f"\n\n[`cfg`]: {_URL}"


@pytest.mark.parametrize(
    "markdown, expected",
    [
        ("See [`cfg`][] end", f"See [{_URL} `cfg`] end"),
        ("See [`cfg`] end", f"See [{_URL} `cfg`] end"),
        ("See [text][`cfg`] end", f"See [{_URL} text] end"),
        ("See [a `b` c][`cfg`] end", f"See [{_URL} a `b` c] end"),
        # Labels ignore case and runs of whitespace.
        ("See [text][`CFG`] end", f"See [{_URL} text] end"),
        (
            "[`cfg`][] and [`cfg`][]",
            f"[{_URL} `cfg`] and [{_URL} `cfg`]",
        ),
        ("![alt][`cfg`]", f"[[Image({_URL}, alt=alt)]]"),
        ("# H [`cfg`][]", f"= H [{_URL} `cfg`] ="),
        ("- [`cfg`][]", f" * [{_URL} `cfg`]"),
        ("| a |\n|---|\n| [`cfg`][] |", f"||=a=||\n||[{_URL} `cfg`]||"),
        # An inline destination still wins over the definition.
        ("[`cfg`](https://e.com/x)", "[https://e.com/x `cfg`]"),
    ],
)
def test_a_reference_resolves(markdown, expected):
    assert markdown_to_tracwiki(markdown + _DEF) == expected


@pytest.mark.parametrize(
    "markdown, expected",
    [
        # Text around the span, and whitespace that differs.
        (
            "[the `a`  option][]\n\n[The `a` option]: https://e.com/a",
            "[https://e.com/a the `a`  option]",
        ),
        # The span's delimiters are part of the label.
        (
            "[x][``a`b``]\n\n[``a`b``]: https://e.com/a",
            "[https://e.com/a x]",
        ),
        ("[x][``a``]\n\n[`a`]: https://e.com/a", "[x][`a`]"),
        # The first of two definitions wins, whatever the later one holds.
        (
            "[`a`][]\n\n[`a`]: https://e.com/1\n[`a`]: https://e.com/2",
            "[https://e.com/1 `a`]",
        ),
        (
            "[`a`][]\n\n[`a`]: https://e.com/1\n"
            "[`a`]: <https://e.com/`2`>",
            "[https://e.com/1 `a`]",
        ),
        (
            "[`a`][] [`b`][]\n\n"
            "[`a`]: https://e.com/a\n[`b`]: https://e.com/b",
            "[https://e.com/a `a`] [https://e.com/b `b`]",
        ),
        # A definition inside a quote counts for the whole document.
        (
            "[`a`][]\n\n> [`a`]: https://e.com/a\n>\n> q",
            "[https://e.com/a `a`]\n\n  q",
        ),
        # A span in the destination too.
        (
            "[`a`][]\n\n[`a`]: <https://e.com/`x`>",
            "[https://e.com/%60x%60 `a`]",
        ),
    ],
)
def test_labels_are_compared_as_typed(markdown, expected):
    assert markdown_to_tracwiki(markdown) == expected


def test_the_title_is_reported_like_any_other():
    result = convert_with_warnings(
        '[`a`][]\n\n[`a`]: https://e.com/a "The `a` function"'
    )
    assert result.text == "[https://e.com/a `a`]"
    assert any("The `a` function" in w for w in result.warnings)


@pytest.mark.parametrize(
    "markdown",
    [
        # As typed, a bare bracket ends the label: no definition.
        "[`a]b`]: https://e.com/a\n\n[x][`a]b`]",
        "[`a[b`]: https://e.com/a\n\n[x][`a[b`]",
        # No destination, or something behind it.
        "[`a`]:\n\n[`a`][]",
        "[`a`]: https://e.com/a b\n\n[`a`][]",
        # Another line of a paragraph.
        "para\n[`a`]: https://e.com/a\n\n[`a`][]",
        # No definition of that label.
        "[`b`][] [x][`b`]",
    ],
)
def test_what_defines_nothing_stays_as_text(markdown):
    assert markdown_to_tracwiki(markdown) == markdown


def test_a_formula_in_a_label():
    assert (
        markdown_to_tracwiki(
            "[x][\\(a\\)]\n\n[\\(a\\)]: https://e.com/a",
            flavor="chatgpt",
        )
        == "[https://e.com/a x]"
    )


# -- Against mistune on the typed text --------------------------------------

_LABELS = [
    "`a`",
    "`A`",
    "`` a ``",
    "x `a`",
    "x  `a`",
    "`a` `b`",
    "`a\\]b`",
    "`a\\`",
    "`&amp;`",
    "\\`a`",
    "a",
]


def _urls(markdown):
    tokens, _ = mistune.create_markdown(renderer=None).parse(markdown)
    found = []

    def walk(tokens):
        for token in tokens:
            if token["type"] == "link":
                found.append(token["attrs"]["url"])
            walk(token.get("children") or [])

    walk(tokens)
    return found


@pytest.mark.parametrize("form", ["[t][{}]", "[{}][]", "[{}]"])
def test_the_same_references_resolve_as_in_mistune(form):
    for used, defined in itertools.product(_LABELS, repeat=2):
        markdown = (
            f"{form.format(used)}\n\n[{defined}]: https://e.com/u"
        )
        text = markdown_to_tracwiki(markdown)
        assert re.findall(r"\[(https://\S+) ", text) == _urls(
            markdown
        ), (markdown, text)


# -- Live: the real renderer on /trac_test ----------------------------------


@pytest.mark.live
def test_live_the_node_gyp_reference_renders_as_a_link():
    from tests.live_helpers import TEST_INSTANCE, trac_test_registry
    from trac_mcp_server.config_bootstrap import bootstrap_config
    from trac_mcp_server.core.client import TracClient

    config, _ = bootstrap_config()
    client = TracClient(
        trac_test_registry(config).resolve(TEST_INSTANCE)
    )
    html = client.wiki_to_html(
        markdown_to_tracwiki(
            "synced from [`gyp-next`][] with\n\n"
            "[`gyp-next`]: https://github.com/nodejs/gyp-next\n"
        )
    )
    link = re.search(
        r'<a\b[^>]*href="https://github.com/nodejs/gyp-next"[^>]*>(.*?)</a>',
        html,
    )
    # Trac shows backticks in a link label literally, as for an inline link.
    assert link and "`gyp-next`" in link.group(1), html
