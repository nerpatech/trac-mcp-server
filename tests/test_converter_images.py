"""Images, image links and link titles (ticket #300, CG10).

`image()` wrote `[[Image(url)]]` and dropped the alt text and title; a link
whose only child is an image became a text link showing the macro source
(`[http://x/p "[[Image(http://x/i.png)]]"]`); a link title vanished.
Trac's Image macro takes `alt=`, `title=` and `link=`. Measured on Trac
1.6: values are split on commas; a value is quoted with `"` (or `'` when it
holds a `"`) and there is no escape; a quoted `link=` value drops the link,
so `link=` is never quoted and a comma in an http target is `%2C`.
"""

import itertools
import random
import re
import string

import mistune
import pytest
from mistune.helpers import parse_link
from mistune.util import escape_url

from trac_mcp_server.converters import common
from trac_mcp_server.converters import markdown_to_tracwiki as mod
from trac_mcp_server.converters.common import Stash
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
# placeholder is `\x01WK<tag>n\x01` now, and a tail that holds one is
# parsed again from the text as typed: the link stands only if that parse
# takes the same whole tail.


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
        assert result.text == "[[Image(a.png, alt=a, title=( x ))]]"
    else:
        assert result.text == "[https://e.com l]"
        assert result.warnings == [_link_note("( x )")]


def test_a_lone_control_character_passes_through():
    assert markdown_to_tracwiki("a \x01 b") == "a \x01 b"
    assert (
        markdown_to_tracwiki("a `\x01` [[\x01]] b")
        == "a `\x01` [[\x01]] b"
    )


def test_a_surviving_placeholder_is_refused(monkeypatch):
    # As a stash/restore bug would leave it.
    stash = Stash("a")
    monkeypatch.setattr(
        mod,
        "_stash_for_flavor",
        lambda text, flavor: (f"a \x01WK{stash.tag} b", stash),
    )
    with pytest.raises(ValueError, match="unrestored placeholder"):
        markdown_to_tracwiki("a")


def test_the_tag_is_derived_from_the_document():
    assert re.fullmatch(r"\d{12}", Stash("a").tag)
    assert Stash("a").tag == Stash("a").tag != Stash("b").tag


def test_a_tag_that_occurs_in_the_document_is_replaced(monkeypatch):
    attempts = []

    def fake(document, attempt):
        attempts.append(attempt)
        assert len(attempts) < 10, "the tag is not re-derived"
        return f"{attempt:012d}"

    monkeypatch.setattr(common, "_stash_tag", fake)
    taken = "a \x01WK000000000000 \x01WK000000000001 `b`"
    assert Stash(taken).tag == "000000000002"
    assert attempts == [0, 1, 2]
    assert markdown_to_tracwiki(taken) == taken


# -- A label that is no reference label (#336) ------------------------------
#
# `^` opens a footnote, so such a line is not read as a definition and the
# text stays.
@pytest.mark.parametrize(
    "markdown, expected",
    [
        ('[^1]: see "a `b`"\n\nx', '[!^1]: see "a `b`"\n\nx'),
        ("[^1]: <`cmd`>\n\nx", "[!^1]: <`cmd`>\n\nx"),
        ('[^1]: see "a b"\n\nx', '[!^1]: see "a b"\n\nx'),
        ("[^`a`]: /y\n\nx", "[!^`a`]: /y\n\nx"),
    ],
)
def test_a_line_with_such_a_label_stays_as_text(markdown, expected):
    assert markdown_to_tracwiki(markdown) == expected


# These stayed as text until #342: a label is compared as typed now.
@pytest.mark.parametrize(
    "markdown, expected",
    [
        (
            '[`a`]: https://e.com/doc "The `a` function"\n\n'
            "See [`a`] and [text][`a`].",
            "See [https://e.com/doc `a`] and [https://e.com/doc text].",
        ),
        (
            "[`cfg`]: <https://e.com/`cfg`>\n\nSee [`cfg`].",
            "See [https://e.com/%60cfg%60 `cfg`].",
        ),
        (
            '[`a`]: https://e.com/doc "a y"\n\nSee [`a`].',
            "See [https://e.com/doc `a`].",
        ),
    ],
)
def test_a_code_span_label_with_a_stashed_tail_resolves(
    markdown, expected
):
    assert markdown_to_tracwiki(markdown) == expected


# -- Only this document's placeholders are placeholders (#336) --------------
#
# Literal output of the converter before #336.
_TYPED = [
    ("`q` \x01<!--x-->WK9\x01", "`q` \x01WK9\x01"),
    ("`q` \x01<!--x-->WK0\x01", "`q` \x01WK0\x01"),
    ("![\x01*WK9*\x01](a.png)", "[[Image(a.png, alt=\x01WK9\x01)]]"),
    ("![\x01`WK9\x01`](a.png)", "[[Image(a.png, alt=\x01WK9\x01)]]"),
    (
        "`q` ![\x01*WK0*\x01](a.png)",
        "`q` [[Image(a.png, alt=\x01WK0\x01)]]",
    ),
    (
        "`q` [l](https://e.com/%01WK0%01)",
        "`q` [https://e.com/%01WK0%01 l]",
    ),
    (
        "[l](%01WK0%01) [[PageOutline]]",
        "[wiki:%01WK0%01 l] [[PageOutline]]",
    ),
    ("a \x01WK0\x01 b", "a \x01WK0\x01 b"),
    ("`\x01WK0\x01`", "`\x01WK0\x01`"),
    ('[l](u "\x01WK0\x01")', "[wiki:u l]"),
    ("a \x01WK9\x01 b", "a \x01WK9\x01 b"),
    ("a \x01WK b", "a \x01WK b"),
    ("`q` \x01&#87;K9\x01", "`q` \x01WK9\x01"),
    (
        "`q` ![\x01&#87;K9\x01](a.png)",
        "`q` [[Image(a.png, alt=\x01WK9\x01)]]",
    ),
    ("`q` [a](<\x01&#1;WK0\x01>)", "`q` [wiki:%01WK0%01 a]"),
    ("```\x01&#1;WK9\x01\nx\n```", "{{{#!text\nx\n}}}"),
    ("a &#1;WK0&#1; b", "a &#1;WK0&#1; b"),
    ("a \x01 WK b", "a \x01 WK b"),
    ("a \x01MT0\x01 b", "a \x01MT0\x01 b"),
]


@pytest.fixture
def bounded_restore(monkeypatch):
    # A restore that stops terminating fails here instead of hanging.
    reads = []

    def read(self, index):
        reads.append(index)
        assert len(reads) < 1000, "the restore loop does not end"
        return list.__getitem__(self, index)

    monkeypatch.setattr(Stash, "__getitem__", read)


@pytest.mark.parametrize("flavor", ["commonmark", "chatgpt"])
@pytest.mark.parametrize("markdown, expected", _TYPED)
def test_a_typed_sentinel_is_ordinary_text(
    bounded_restore, markdown, expected, flavor
):
    assert markdown_to_tracwiki(markdown, flavor=flavor) == expected
    assert (
        convert_with_warnings(markdown, flavor=flavor).text == expected
    )
    find_list_item_splits(markdown, flavor=flavor)


@pytest.fixture
def no_stash(monkeypatch):
    def fail(*args):
        raise AssertionError("a NUL reached the stash")

    monkeypatch.setattr(mod, "_stash_bracket_syntax", fail)


@pytest.mark.parametrize("flavor", ["commonmark", "chatgpt"])
@pytest.mark.parametrize(
    "markdown",
    [
        "a \x00 b",
        "`\x00WK0\x00`",
        "a \x00MT0\x00 b",
        "`\x00MT0\x00`",
        '[l](u "\x00")',
    ],
)
@pytest.mark.parametrize(
    "convert",
    [
        markdown_to_tracwiki,
        convert_with_warnings,
        find_list_item_splits,
    ],
)
def test_a_nul_is_refused(no_stash, convert, markdown, flavor):
    with pytest.raises(ValueError, match="NUL") as exc:
        convert(markdown, flavor=flavor)
    assert "\x00" not in str(exc.value)


def test_the_nul_refusal_names_the_line():
    with pytest.raises(ValueError, match="line 3"):
        markdown_to_tracwiki("a &#10;\r\n\r\nb \x00 c")


# -- A tail the stash would stretch or cut (#336) ---------------------------
#
# Literal output of the converter before #336: the text stays.
_AS_BEFORE = [
    *(
        (md, md)
        for md in [
            'See [a](u "the ` key") and [b](v "the ` key") end',
            '![a](a.png "5` x") text ![b](b.png "6` y")',
            "[a](<u`v>) text [b](<w`x>) end",
            '![a](a.png "5` x") text [b](v "6` y") end',
            '[a](u "the ` key") text ![b](b.png "the ` key") end',
            'See [a](u "x [[ y") z]] end',
            'See [a](u "x [wiki:y") z] end',
            '[a](u "t `"` z")',
            "[a](<https://e.com/`a>b`/y>)",
            '[a](u "x [[a "b]]")',
        ]
    ),
    (
        '[a](u "` 1") b [c](v "2 `") d [e](w "3 ` 4") f',
        '[a](u "` 1") b [c](v "2 `") d [wiki:w e] f',
    ),
    (
        'See [a](u "the [[ key") and [b](v "the ]] key") end',
        "See [wiki:u a] and [wiki:v b] end",
    ),
    (
        'See [a](u "the [wiki: key") and [b](v "the ] key") end',
        "See [wiki:u a] and [wiki:v b] end",
    ),
    (
        "[a](<u[[v>) text [b](<w]]x>) end",
        "[wiki:u%5B%5Bv a] text [wiki:w%5D%5Dx b] end",
    ),
    (
        "[a](<u[wiki:v>) text [b](<w]x>) end",
        "[a](u%5Bwiki:v) text [wiki:w%5Dx b] end",
    ),
    (
        '[r]: u\n"has `x`" junk\n\n[a][r]',
        '"has `x`" junk\n\n[wiki:u a]',
    ),
]


@pytest.mark.parametrize("markdown, expected", _AS_BEFORE)
def test_a_tail_that_is_no_link_as_typed_stays(markdown, expected):
    assert markdown_to_tracwiki(markdown) == expected


# Links as typed: the `)` is inside the quotes, and the quote is escaped.
@pytest.mark.parametrize("title", ["t `)` z", '[[x\\"]]'])
def test_a_title_that_only_the_stash_made_unreadable(title):
    result = convert_with_warnings(f'[a](u "{title}")')
    assert result.text == "[wiki:u a]"
    assert result.warnings == [_link_note(title.replace("\\", ""))]


@pytest.mark.parametrize(
    "markdown",
    ['["a"](u "t `"` z")', '["a"](u "the ` x") [b](v "` y")'],
)
def test_the_bracket_rules_agree_about_a_rejected_tail(markdown):
    assert markdown_to_tracwiki(markdown) == "!" + markdown


# -- The url and title are mistune's own for the typed text (#336) ----------

_DEST = "https://e.com/"
_RAW_DESTINATIONS = [
    "`x`",
    "`a\\_b`",
    "`x\\`",
    "`x\\\\`",
    "`x\\\\\\`",
    "`` x\\ ``",
    "\\[[BR]]",
    "\\\\[[BR]]",
    "\\[wiki:Foo]",
    "%5C[[BR]]",
    "%5C`x`",
    "%01WK0%01`x`",
    "&amp;`x`",
    "`&amp;`",
    "`\\[[BR]]`",
    "[[a `b\\_c` d]]",
    "\\`x`",
]
_RAW_TITLES = [
    "x `a\\_b` y",
    "x `a\\` y",
    "x `a\\\\` y",
    "x \\[[BR]] y",
    "x \\\\[[BR]] y",
    "x \\[wiki:Foo]",
    "[[a `b\\_c`]]",
    "100\\% `x`",
    "%5C`x`",
    "\\`x` y",
    "`` a\\ ``",
]
_RAW_TAILS = [f'<{_DEST}{d}> "t"' for d in _RAW_DESTINATIONS] + [
    f'{_DEST} "{t}"' for t in _RAW_TITLES
]


@pytest.mark.parametrize(
    "markdown", ["[l]({})", "[l][r]\n\n[r]: {}"], ids=["inline", "ref"]
)
@pytest.mark.parametrize("tail", _RAW_TAILS)
def test_url_and_title_equal_mistunes_on_the_typed_text(markdown, tail):
    attrs, end = parse_link(tail + ")", 0)
    assert end == len(tail) + 1
    result = convert_with_warnings(markdown.format(tail))
    assert result.text == f"[{attrs['url']} l]"
    # `<https://...` also reads as an HTML tag to that check.
    assert [
        w for w in result.warnings if not w.startswith("HTML tags")
    ] == [_link_note(attrs["title"])]


@pytest.mark.parametrize(
    "markdown, expected",
    [
        (
            '![a](a.png "x `a\\_b` y")',
            "[[Image(a.png, alt=a, title=x `a_b` y)]]",
        ),
        ("[l](<`x\\`>)", "[wiki:%60x%60 l]"),
        (
            "[l](<https://e.com/\\[[BR]]/y>)",
            "[https://e.com/%5B%5BBR%5D%5D/y l]",
        ),
    ],
)
def test_escapes_at_the_edge_of_a_stashed_span(markdown, expected):
    assert markdown_to_tracwiki(markdown) == expected


@pytest.mark.parametrize(
    "markdown, expected",
    [
        (
            "[l](<https://en.wikipedia.org/wiki/Foo_\\(bar\\)>)",
            "[https://en.wikipedia.org/wiki/Foo_(bar) l]",
        ),
        (
            "[l][r]\n\n[r]: <https://e.com/Foo_\\(bar\\)>",
            "[https://e.com/Foo_(bar) l]",
        ),
        (
            "![a](<Foo_\\(bar\\).png>)",
            "[[Image(Foo_(bar).png, alt=a)]]",
        ),
        (
            "[l](<https://e.com/[[x \\(y\\)>) \\(z\\)",
            "[https://e.com/%5B%5Bx%20(y) l] `z`",
        ),
    ],
)
def test_a_formula_in_a_destination_is_the_typed_text(
    markdown, expected
):
    assert markdown_to_tracwiki(markdown, flavor="chatgpt") == expected


# -- No text is lost, over generated input (#336) ---------------------------

_NOISE = [
    "`",
    "`",
    "`",
    "[[",
    "]]",
    "[wiki:",
    "]",
    '"',
    '"',
    "'",
    "\\",
    "<",
    ">",
    "(",
    ")",
    " ",
    " ",
    " ",
]
# (template, number of leading slots that are not written inside a title)
_FRAGMENTS = [
    ('[{}]({} "{}{}{}")', 2),
    ('![{}]({} "{}{}{}")', 2),
    ("[{}](<{}{}{}{}>)", 5),
    ("[{}]({}{}{}{})", 5),
    ("[{}][r{{use}}] {}{}{}{}", 5),
    ('\n\n[r{{own}}]: {} "{}{}{}{}"\n\n', 1),
    ("{}{}{}{}{}", 5),
]


def _generated_documents(count=3000, seed=336):
    """`(markdown, words written inside a title)`, seeded."""
    rng = random.Random(seed)
    for _ in range(count):
        supply = (f"zq{letter}j" for letter in string.ascii_lowercase)
        parts = []
        # One label per definition: of two with one label, mistune drops
        # the second, words and all.
        definitions = itertools.count()
        titled = set()
        for _ in range(rng.randint(2, 4)):
            fragment, plain = rng.choice(_FRAGMENTS)
            words = [next(supply) for _ in range(fragment.count("{}"))]
            titled.update(words[plain:])
            slots = [
                w + (rng.choice(_NOISE) if rng.random() < 0.6 else "")
                for w in words
            ]
            if "{{own}}" in fragment:
                fragment = fragment.replace(
                    "{{own}}", str(next(definitions))
                )
            fragment = fragment.replace(
                "{{use}}", str(rng.randrange(2))
            )
            parts.append(fragment.format(*slots))
        yield rng.choice([" ", " x ", "\n"]).join(parts), titled


def _words_mistune_may_drop(markdown):
    """Words that mistune, reading the typed text, puts where nothing
    shows them as text: a title, a reference definition or label, the url
    of a link inside an image's alt."""
    env_tokens, state = mistune.create_markdown(renderer=None).parse(
        markdown
    )
    hidden = []

    def walk(tokens, in_alt=False):
        for token in tokens:
            attrs = token.get("attrs") or {}
            hidden.append(attrs.get("title") or "")
            hidden.append(token.get("label") or "")
            if in_alt:
                hidden.append(attrs.get("url") or "")
            walk(
                token.get("children") or [],
                in_alt or token.get("type") == "image",
            )

    walk(env_tokens)
    for ref in state.env["ref_links"].values():
        hidden += [ref["url"], ref["label"], ref.get("title") or ""]
    return set(re.findall(r"zq[a-z]j", " ".join(hidden)))


def test_no_word_is_lost():
    lost = []
    for markdown, titled in _generated_documents():
        result = convert_with_warnings(markdown)
        kept = " ".join(
            [result.text]
            + [w for w in result.warnings if w.startswith("Image")]
        )
        if "[[Image(" in result.text:
            # An image's alt is plain text: a link in it drops its url.
            for opened in re.finditer(r"\]\(", markdown):
                attrs = parse_link(markdown, opened.end())[0] or {}
                titled |= set(
                    re.findall(r"zq[a-z]j", attrs.get("url", ""))
                )
        missing = (
            set(re.findall(r"zq[a-z]j", markdown))
            - set(re.findall(r"zq[a-z]j", kept))
            - _words_mistune_may_drop(markdown)
            - titled
        )
        if missing:
            lost.append((markdown, result.text, sorted(missing)))
    assert not lost, (len(lost), lost[:5])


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
