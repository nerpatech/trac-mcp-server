"""Images, image links and link titles (ticket #300, CG10).

`image()` wrote `[[Image(url)]]` and dropped the alt text and title; a link
whose only child is an image became a text link showing the macro source
(`[http://x/p "[[Image(http://x/i.png)]]"]`); a link title vanished.
Trac's Image macro takes `alt=`, `title=` and `link=`. Measured on Trac
1.6: values are split on commas; a value is quoted with `"` (or `'` when it
holds a `"`) and there is no escape; a quoted `link=` value drops the link,
so `link=` is never quoted and a comma in an http target is `%2C`.
"""

import re

import pytest
from mistune.util import escape_url

from trac_mcp_server.converters import markdown_to_tracwiki as mod
from trac_mcp_server.converters.markdown_to_tracwiki import (
    convert_with_warnings,
    find_list_item_splits,
    markdown_to_tracwiki,
)

_IMG = [
    (
        '![Architecture diagram](x.png "Title")',
        "[[Image(x.png, alt=Architecture diagram, title=Title)]]",
    ),
    ("![](x.png)", "[[Image(x.png)]]"),
    ("![alt text](image.png)", "[[Image(image.png, alt=alt text)]]"),
    ("![](x.png 'T')", "[[Image(x.png, title=T)]]"),
    # a comma splits the macro's arguments: quote the value
    (
        "![a, b](http://x/a,b.png)",
        '[[Image("http://x/a,b.png", alt="a, b")]]',
    ),
    # a `"` makes it `'`
    (
        '![say "hi", ok](x.png)',
        "[[Image(x.png, alt='say \"hi\", ok')]]",
    ),
    ("![it's, ok](x.png)", '[[Image(x.png, alt="it\'s, ok")]]'),
    # an apostrophe alone truncates an unquoted value
    ("![it's](x.png)", '[[Image(x.png, alt="it\'s")]]'),
    # alt is the plain text of the children, not their TracWiki
    ("![a *b* `c` d](x.png)", "[[Image(x.png, alt=a b c d)]]"),
    (
        "![a^b__c](x.png 't^1')",
        "[[Image(x.png, alt=a^b__c, title=t^1)]]",
    ),
    ("![a &amp; b](x.png)", "[[Image(x.png, alt=a & b)]]"),
    ("![a)=b](x.png)", "[[Image(x.png, alt=a)=b)]]"),
    ("![a\nb](x.png)", "[[Image(x.png, alt=a b)]]"),
]

# Unwritable values: the attribute is dropped, with a warning.
_DROPPED = [
    ("![a\\]\\]b](x.png)", "[[Image(x.png)]]"),
    ("![](x.png 'a]]b')", "[[Image(x.png)]]"),
    # a comma and both quote characters
    ('![say "hi", it\'s](x.png)', "[[Image(x.png)]]"),
]

_LINKED = [
    (
        "[![a](x.png)](Some%20Page)",
        "[[Image(x.png, link=wiki:Some%20Page, alt=a)]]",
    ),
    (
        "[![alt](http://x/i.png)](http://x/p)",
        "[[Image(http://x/i.png, link=http://x/p, alt=alt)]]",
    ),
    (
        "[![alt](http://x/i.png)](http://x/p,q)",
        "[[Image(http://x/i.png, link=http://x/p%2Cq, alt=alt)]]",
    ),
    (
        "[![](x.png)](Some/Page)",
        "[[Image(x.png, link=wiki:Some/Page)]]",
    ),
    (
        "[![alt](x.png)](wiki:WikiStart)",
        "[[Image(x.png, link=wiki:WikiStart, alt=alt)]]",
    ),
    (
        "[![alt](x.png)](ticket:5)",
        "[[Image(x.png, link=ticket:5, alt=alt)]]",
    ),
    (
        "[![alt](x.png)](http://x/p?a=1&b=2)",
        "[[Image(x.png, link=http://x/p?a=1&b=2, alt=alt)]]",
    ),
    (
        '[![a](x.png "I")](http://x/p)',
        "[[Image(x.png, link=http://x/p, alt=a, title=I)]]",
    ),
]

# The link cannot be written: the image alone, with a warning.
_LINK_DROPPED = [
    ("[![a](x.png)](wiki:A,B)", "[[Image(x.png, alt=a)]]"),
    ("[![a](x.png)](#frag)", "[[Image(x.png, alt=a)]]"),
    ("[![a](x.png)](//x/y)", "[[Image(x.png, alt=a)]]"),
]


@pytest.mark.parametrize(
    "markdown, expected", _IMG + _DROPPED + _LINKED + _LINK_DROPPED
)
def test_output(markdown, expected):
    assert markdown_to_tracwiki(markdown) == expected


@pytest.mark.parametrize("markdown, expected", _IMG + _LINKED)
def test_no_warning_for_a_writable_image(markdown, expected):
    assert convert_with_warnings(markdown).warnings == []


@pytest.mark.parametrize("markdown, expected", _DROPPED + _LINK_DROPPED)
def test_warns_for_a_dropped_value(markdown, expected):
    result = convert_with_warnings(markdown)
    assert len(result.warnings) == 1, result.warnings
    assert result.warnings[0].startswith("Image")


def test_link_title_is_dropped_with_a_warning():
    result = convert_with_warnings('[x](http://x/ "T")')
    assert result.text == "[http://x/ x]"
    assert result.warnings == [
        'Link title "T" dropped: a Trac bracket link has no title.'
    ]


def test_link_without_title_has_no_warning():
    assert convert_with_warnings("[x](http://x/)").warnings == []


def test_a_link_with_an_image_and_text_is_still_a_text_link():
    out = markdown_to_tracwiki("[a ![i](x.png)](http://x/p)")
    assert out == '[http://x/p "a [[Image(x.png, alt=i)]]"]'


# -- A stashed span inside a link tail (Trac /trac_mcp_server #336) ---------
#
# `_stash_bracket_syntax` put NUL placeholders inside a link's title or
# `<...>` destination, and mistune refuses a NUL there, so the link read as
# plain text and went through unconverted, with no warning. The
# placeholder is `\x01WKn\x01` now, and the renderer restores it in the
# token's title and url.


def _link_note(title):
    return f'Link title "{title}" dropped: a Trac bracket link has no title.'


def _assert_no_sentinel(result):
    for text in (result.text, *result.warnings):
        assert "\x00" not in text
        assert "\x01" not in text
        assert "%01" not in text


_TITLES = ["has `tick` in it", "has [[BR]] x", "has [wiki:Foo] x"]
_QUOTES = ['"{}"', "'{}'", "({})"]


@pytest.mark.parametrize("quoted", _QUOTES)
@pytest.mark.parametrize("title", _TITLES)
@pytest.mark.parametrize(
    "markdown",
    [
        "[l](https://e.com {})",
        "[l][r]\n\n[r]: https://e.com {}",
        "[l][r]\r\n\r\n[r]: https://e.com {}\r\n",
        "[l](https://e.com {})\r\n",
    ],
    ids=["inline", "reference", "crlf-reference", "crlf-inline"],
)
def test_a_link_title_with_a_stashable_span(markdown, title, quoted):
    result = convert_with_warnings(
        markdown.format(quoted.format(title))
    )
    assert result.text.strip() == "[https://e.com l]"
    assert result.warnings == [_link_note(title)]
    _assert_no_sentinel(result)


@pytest.mark.parametrize("quoted", _QUOTES)
@pytest.mark.parametrize(
    "markdown",
    ["![a](a.png {})", "![a][r]\n\n[r]: a.png {}"],
    ids=["inline", "reference"],
)
@pytest.mark.parametrize(
    "title", ["has `tick` in it", "has [wiki:Foo] x"]
)
def test_an_image_title_with_a_stashable_span(markdown, title, quoted):
    result = convert_with_warnings(
        markdown.format(quoted.format(title))
    )
    assert result.text == f"[[Image(a.png, alt=a, title={title})]]"
    assert result.warnings == []


def test_an_image_title_holding_a_macro_close_is_dropped_with_a_note():
    result = convert_with_warnings('![a](a.png "x [[BR]]")')
    assert result.text == "[[Image(a.png, alt=a)]]"
    assert result.warnings == [
        'Image title "x [[BR]]" dropped: the Image macro cannot hold it '
        "(it has `]]`, or both quote characters)."
    ]


def test_linked_image_with_stashable_spans_in_both_titles():
    result = convert_with_warnings(
        '[![a](x.png "in `i`")](http://x/p "out `o`")'
    )
    assert (
        result.text
        == "[[Image(x.png, link=http://x/p, alt=a, title=in `i`)]]"
    )
    assert result.warnings == [_link_note("out `o`")]


# The shapes of #337: the definition inside a blockquote or a list item.
@pytest.mark.parametrize(
    "markdown, expected",
    [
        (
            '> [r]: https://e.com "has `tick`"\n\n[x][r]',
            "  \n\n[https://e.com x]",
        ),
        (
            '- [r]: https://e.com "has `tick`"\n\n[x][r]',
            " * \n\n[https://e.com x]",
        ),
        (
            '> q\n> [x][r]\n>\n> [r]: https://e.com "has `tick`"',
            "  q\n  [https://e.com x]",
        ),
        (
            '- i\n\n  [r]: https://e.com "has `tick`"\n\n[x][r]',
            " * i\n\n[https://e.com x]",
        ),
    ],
)
def test_a_nested_definition_with_a_stashable_title(markdown, expected):
    result = convert_with_warnings(markdown)
    assert result.text == expected
    assert result.warnings == [_link_note("has `tick`")]


# A `<...>` destination: the url must be what mistune gives for the raw
# text, not for the text holding placeholders.
_DESTINATIONS = [
    (
        "[l](<https://e.com/`x`/y>)",
        "https://e.com/`x`/y",
        "[{} l]",
    ),
    (
        "[l](<https://e.com/[[BR]]/y>)",
        "https://e.com/[[BR]]/y",
        "[{} l]",
    ),
    (
        "[l][r]\n\n[r]: <https://e.com/`x`/y>",
        "https://e.com/`x`/y",
        "[{} l]",
    ),
    (
        "![a](<a`x`.png>)",
        "a`x`.png",
        "[[Image({}, alt=a)]]",
    ),
    (
        "![a][r]\n\n[r]: <a`x`.png>",
        "a`x`.png",
        "[[Image({}, alt=a)]]",
    ),
]


@pytest.mark.parametrize("markdown, raw, shape", _DESTINATIONS)
def test_a_stashable_span_in_a_bracketed_destination(
    markdown, raw, shape
):
    result = convert_with_warnings(markdown)
    assert result.text == shape.format(escape_url(raw))
    _assert_no_sentinel(result)


def test_a_backslash_in_a_stashed_destination_span_stays_as_typed():
    # The code span's body is hidden from mistune, but the url equals what
    # mistune makes of the raw text, escapes removed.
    result = convert_with_warnings("[l](<https://e.com/`a\\_b`/y>)")
    assert result.text == "[https://e.com/%60a_b%60/y l]"
    _assert_no_sentinel(result)


def test_a_linked_image_with_stashable_destinations():
    result = convert_with_warnings("[![a](<a`x`.png>)](<http://x/`p`>)")
    assert (
        result.text
        == "[[Image(a%60x%60.png, link=http://x/%60p%60, alt=a)]]"
    )
    _assert_no_sentinel(result)


def test_a_typed_percent_01_shape_outside_the_table_is_left_alone():
    assert (
        markdown_to_tracwiki("[l](https://e.com/%01WK9%01)")
        == "[https://e.com/%01WK9%01 l]"
    )


@pytest.mark.parametrize(
    "markdown",
    [
        "[label](https://ex.com/`x`/y)",
        "[label](https://ex.com/[[BR]]/y)",
    ],
)
def test_known_limit_unbracketed_destination_stays_as_typed(markdown):
    # Known limit, not a wish: mistune refuses control characters in an
    # unbracketed destination, so the placeholder unlinks it.
    assert markdown_to_tracwiki(markdown) == markdown


@pytest.mark.parametrize(
    "markdown",
    ['[l](https://e.com "\\( x \\)")', '![a](a.png "\\( x \\)")'],
)
def test_math_in_a_title_leaves_no_sentinel(markdown):
    result = convert_with_warnings(markdown, flavor="chatgpt")
    _assert_no_sentinel(result)
    if markdown.startswith("!"):
        assert result.text == "[[Image(a.png, alt=a, title=`x`)]]"
    else:
        assert result.text == "[https://e.com l]"
        assert result.warnings == [_link_note("`x`")]


def test_a_lone_control_character_passes_through():
    assert markdown_to_tracwiki("a \x01 b") == "a \x01 b"
    assert (
        markdown_to_tracwiki("a `\x01` [[\x01]] b")
        == "a `\x01` [[\x01]] b"
    )


def test_a_surviving_placeholder_is_refused(monkeypatch):
    # As a stash/restore bug would leave it; typed input is refused
    # earlier.
    monkeypatch.setattr(
        mod,
        "_stash_for_flavor",
        lambda text, flavor: ("a \x01WK b", []),
    )
    with pytest.raises(ValueError, match="unrestored placeholder"):
        markdown_to_tracwiki("a")


# The stash hides the character that would end the link from mistune, so
# it is deliberate that these become links: the title or destination reads
# as the author wrote it.
@pytest.mark.parametrize(
    "markdown, expected, warnings",
    [
        ('[a](u "t `"` z")', "[wiki:u a]", [_link_note('t `"` z')]),
        ('[a](u "t `)` z")', "[wiki:u a]", [_link_note("t `)` z")]),
        ('[a](u "[[x\\"]]")', "[wiki:u a]", [_link_note('[[x\\"]]')]),
        (
            '[a](u "x [[a "b]]")',
            "[wiki:u a]",
            [_link_note('x [[a "b]]')],
        ),
    ],
)
def test_a_hidden_closing_character_in_a_title(
    markdown, expected, warnings
):
    result = convert_with_warnings(markdown)
    assert result.text == expected
    assert result.warnings == warnings


def test_a_hidden_closing_character_in_a_destination():
    assert (
        markdown_to_tracwiki("[a](<https://e.com/`a>b`/y>)")
        == "[https://e.com/%60a%3Eb%60/y a]"
    )


# -- A sentinel typed in the input is refused (#336) ------------------------
#
# Restoring one raised IndexError or never ended. `no_stash` fails such a
# test at once if the refusal regresses, so none can hang.

_TYPED = {
    "prose": "a \x01WK0\x01 b",
    "code-span": "`\x01WK0\x01`",
    "title": '[l](u "\x01WK0\x01")',
    "out-of-range": "a \x01WK9\x01 b",
    "no-closer": "a \x01WK b",
    "nul-wk": "`\x00WK0\x00`",
    "nul-mt": "a \x00MT0\x00 b",
    "nul-mt-code": "`\x00MT0\x00`",
    # a reference that spells the letters
    "ref-letter": "`q` \x01&#87;K9\x01",
    "ref-hex-nul": "`q` \x00M&#x54;0\x00",
    "ref-in-alt": "`q` ![\x01&#87;K9\x01](a.png)",
    # a reference that the url and fence info decoding removes
    "ref-removed-url": "`q` [a](<\x01&#1;WK0\x01>)",
    "ref-removed-fence": "```\x01&#1;WK9\x01\nx\n```",
}


@pytest.fixture
def no_stash(monkeypatch):
    def fail(text):
        raise AssertionError("a typed sentinel reached the stash")

    monkeypatch.setattr(mod, "_stash_bracket_syntax", fail)


@pytest.mark.parametrize("flavor", ["commonmark", "chatgpt"])
@pytest.mark.parametrize(
    "markdown", list(_TYPED.values()), ids=list(_TYPED)
)
@pytest.mark.parametrize(
    "convert",
    [
        markdown_to_tracwiki,
        convert_with_warnings,
        find_list_item_splits,
    ],
)
def test_a_typed_sentinel_is_refused(
    no_stash, convert, markdown, flavor
):
    with pytest.raises(ValueError, match="remove") as exc:
        convert(markdown, flavor=flavor)
    message = str(exc.value)
    assert "U+0001" in message
    assert "\x00" not in message
    assert "\x01" not in message


def test_the_refusal_names_the_line():
    with pytest.raises(ValueError, match="line 3"):
        markdown_to_tracwiki("a\n\nb \x01WK c")


@pytest.mark.parametrize("flavor", ["commonmark", "chatgpt"])
@pytest.mark.parametrize(
    "markdown",
    [
        # no reference decodes to U+0001, so this forms no sentinel
        "a &#1;WK0&#1; b",
        "a \x01 WK b",
        "a \x01MT0\x01 b",
    ],
)
def test_what_is_no_sentinel_passes_through(markdown, flavor):
    assert markdown_to_tracwiki(markdown, flavor=flavor) == markdown


# -- The stash still protects, and no false link appears (#336 review) ------

_TABLE = "| a | b |\n|---|---|\n| `x | y` | z |"
_SPLIT_TABLE = "\n\n||=a=||=b=||\n\n| `x | y` | z |"

# Literal output of the converter before #336.
_UNCHANGED = [
    ("[a `b` c](https://e.com)", "[https://e.com a `b` c]"),
    ("[x [[BR]] y](https://e.com)", '[https://e.com "x [[BR]] y"]'),
    ('`see [a](b "c")`', '`see [a](b "c")`'),
    ('```\n[a](b "`c`")\n```', '{{{\n[a](b "`c`")\n}}}'),
    (_TABLE, "||=a=||=b=||\n||`x | y`||z||"),
    ("[a `b](c)` d", "[a `b](c)` d"),
    ('x](y "[[PageOutline]] ...")', 'x](y "[[PageOutline]] ...")'),
    (
        'para\n[r]: https://e.com "a [[PageOutline]] b"',
        'para\n[r]: https://e.com "a [[PageOutline]] b"',
    ),
    (
        "| a | b |\n|---|---|\n| `[x](y) | z` | w |",
        "||=a=||=b=||\n||`[x](y) | z`||w||",
    ),
    (
        "| a | b |\n|---|---|\n| `f(a](b) | c` | w |",
        "||=a=||=b=||\n||`f(a](b) | c`||w||",
    ),
    (
        '[a [b](c) d](u "[[PageOutline]]")',
        '[a [wiki:c b] d](u "[[PageOutline]]")',
    ),
    (
        f'[a [b](c) d](u "x\n{_TABLE}")',
        f'[a [wiki:c b] d](u "x{_SPLIT_TABLE}")',
    ),
    (
        '[[WikiStart]](u "[[PageOutline]]")',
        '[[WikiStart]](u "[[PageOutline]]")',
    ),
    (
        f'[[WikiStart]](u "x\n{_TABLE}")',
        f'[[WikiStart]](u "x{_SPLIT_TABLE}")',
    ),
    (
        '[a](u "x\n# [[PageOutline]] y")',
        '[a](u "x\n\n= [[PageOutline]] y") =',
    ),
    (
        f'[a](u "x\n# y\n{_TABLE}")',
        '[a](u "x\n\n= y =\n||=a=||=b=||\n\n| `x | y` | z |")',
    ),
    (f'x](y "x\n{_TABLE}")', f'x](y "x{_SPLIT_TABLE}")'),
    (
        f'para\n[r]: https://e.com "a\n{_TABLE}"',
        f'para\n[r]: https://e.com "a{_SPLIT_TABLE}"',
    ),
]


@pytest.mark.parametrize("markdown, expected", _UNCHANGED)
def test_no_false_link(markdown, expected):
    assert markdown_to_tracwiki(markdown) == expected


# -- Live: the real renderer on /trac_test ---------------------------------

_LIVE = [
    '![Architecture diagram](http://x/i.png "Title")',
    "![a, b](http://x/a,b.png)",
    "![it's, ok](http://x/i.png)",
    "![a^b__c](http://x/i.png 't^1')",
    "[![alt](http://x/i.png)](http://x/p)",
    "[![alt](http://x/i.png)](http://x/p,q)",
    "[![alt](http://x/i.png)](http://x/p?a=1&b=2)",
    "[![alt](http://x/i.png)](Some/Page)",
]


def _live_html(markdown):
    from tests.live_helpers import TEST_INSTANCE, trac_test_registry
    from trac_mcp_server.config_bootstrap import bootstrap_config
    from trac_mcp_server.core.client import TracClient

    config, _ = bootstrap_config()
    client = TracClient(
        trac_test_registry(config).resolve(TEST_INSTANCE)
    )
    return client.wiki_to_html(markdown_to_tracwiki(markdown))


def _img(html):
    tag = re.search(r"<img\b[^>]*>", html)
    assert tag, html
    return {
        k: v.replace("&#34;", '"').replace("&amp;", "&")
        for k, v in re.findall(r'(\w+)="([^"]*)"', tag.group(0))
    }


@pytest.mark.live
def test_live_alt_and_title_reach_the_img():
    img = _img(_live_html(_LIVE[0]))
    assert img["alt"] == "Architecture diagram"
    assert img["title"] == "Title"
    assert img["src"] == "http://x/i.png"


@pytest.mark.live
def test_live_a_comma_in_src_and_alt_survives():
    img = _img(_live_html(_LIVE[1]))
    assert img["src"] == "http://x/a,b.png"
    assert img["alt"] == "a, b"


@pytest.mark.live
def test_live_an_apostrophe_in_alt_survives():
    assert _img(_live_html(_LIVE[2]))["alt"] == "it's, ok"


@pytest.mark.live
def test_live_toggle_characters_in_alt_and_title_are_literal():
    img = _img(_live_html(_LIVE[3]))
    assert img["alt"] == "a^b__c"
    assert img["title"] == "t^1"


@pytest.mark.live
@pytest.mark.parametrize(
    "markdown, href",
    [
        (_LIVE[4], "http://x/p"),
        (_LIVE[5], "http://x/p%2Cq"),
        (_LIVE[6], "http://x/p?a=1&b=2"),
    ],
)
def test_live_an_image_link_wraps_the_image_in_a_link(markdown, href):
    html = _live_html(markdown)
    link = re.search(r'<a\b[^>]*href="([^"]*)"[^>]*>\s*<img', html)
    assert link, html
    assert link.group(1).replace("&amp;", "&") == href
    assert _img(html)["alt"] == "alt"


@pytest.mark.live
def test_live_an_image_linked_to_a_wiki_page():
    html = _live_html(_LIVE[7])
    link = re.search(r'<a\b[^>]*href="([^"]*)"[^>]*>\s*<img', html)
    assert link and link.group(1).endswith("/wiki/Some/Page"), html
