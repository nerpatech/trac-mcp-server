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

from trac_mcp_server.converters.markdown_to_tracwiki import (
    convert_with_warnings,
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
