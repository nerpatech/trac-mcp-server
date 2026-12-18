"""`_attributes` reads a start tag as the running html.parser does.

It uses html.parser's private ``attrfind_tolerant`` / ``tagfind_tolerant``
so it cannot drift from the interpreter it runs on; a CPython patch
release rewrote both (3.13.15) keeping their names. The module carries
copies of the 3.13.15 patterns for a future rename; these tests hold the
imported regexes and the copies to the interpreter's own reading
(Trac #300). Inputs carry no entities: ``_attributes`` returns raw values.
"""

from html.parser import HTMLParser

import pytest

from trac_mcp_server.converters import link_targets

#: Start tags on which html.parser 3.12.8 and 3.13.15 report the same.
AGREED_TAGS = [
    '<a href="x" id=y>',
    "<a href='x' class='a b'>",
    "<a href=x title=t>",
    "<a HREF=x ID=Y>",
    "<a disabled href=x>",
    "<a href=x disabled>",
    "<a href=x/>",
    '<a href="x"/>',
    '<a href="x" / id="y">',
    '<a href="x"/id="y">',
    "<a  href = x   id =  'y' >",
    "<a =x href=y>",
    "<a href=''>",
    '<a href="it\'s" title=\'say "hi"\'>',
    '<a data-href="x" href="y">',
    '<a title="href=x" href="y">',
    "<br/>",
    "<A HREF=X>",
]

#: Start tags whose reading differs between CPython patch levels.
PATCH_DEPENDENT_TAGS = [
    "<a href==x>",
    '<a href=="x">',
]


def _reported(raw):
    seen = []

    class _P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            seen.append(attrs)

    parser = _P(convert_charrefs=False)
    parser.feed(raw)
    parser.close()
    assert len(seen) == 1, raw
    return seen[0]


def _read(raw):
    return [(a.name, a.value) for a in link_targets._attributes(raw)]


@pytest.mark.parametrize("raw", AGREED_TAGS + PATCH_DEPENDENT_TAGS)
def test_attributes_agree_with_htmlparser(raw):
    assert _read(raw) == _reported(raw)


@pytest.fixture
def fallback(monkeypatch):
    monkeypatch.setattr(
        link_targets, "tagfind_tolerant", link_targets._FALLBACK_TAGFIND
    )
    monkeypatch.setattr(
        link_targets,
        "attrfind_tolerant",
        link_targets._FALLBACK_ATTRFIND,
    )


@pytest.mark.parametrize("raw", AGREED_TAGS)
def test_fallback_patterns_agree_with_htmlparser(fallback, raw):
    assert _read(raw) == _reported(raw)


def test_fallback_patterns_are_the_ones_html_parser_ships_when_it_has_them():
    import html.parser as hp

    tag = getattr(hp, "tagfind_tolerant", None)
    attr = getattr(hp, "attrfind_tolerant", None)
    if tag is None or attr is None:
        pytest.skip("html.parser no longer has the private regexes")
    if "=+" in attr.pattern:
        pytest.skip("html.parser predates the 3.13.15 patterns")
    assert link_targets._FALLBACK_TAGFIND.pattern == tag.pattern
    assert link_targets._FALLBACK_ATTRFIND.pattern == attr.pattern
    assert link_targets._FALLBACK_ATTRFIND.flags == attr.flags
