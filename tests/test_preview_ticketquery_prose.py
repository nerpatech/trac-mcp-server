"""Render checks must not read TicketQuery output (Trac /trac_mcp_server #260).

A ``[[TicketQuery(...)]]`` macro puts other tickets' summaries on the
page. The page's author did not write them and cannot fix them in the
source, so ``PreviewFacts.prose_text`` excludes the two result wrappers
(``<table class="listing tickets">`` and ``<dl class="wiki compact">``).
Element shapes are copied from tests/fixtures/trac_html/stock_TicketQuery.html.
"""

from trac_mcp_server.preview.checks import build_warnings
from trac_mcp_server.preview.facts import extract_facts
from trac_mcp_server.preview.gate import is_blocking

TRACWIKI = "Intro text.\n\n[[TicketQuery(status=new, format=table)]]\n"

TABLE = (
    '<div><table class="listing tickets">'
    '<caption class="trac-group"></caption>'
    '<thead class="trac-query-heading"><tr class="trac-columns">'
    '<th class="id asc"><a href="/q">Ticket</a></th>'
    '<th class="summary"><a href="/q2">Summary</a></th></tr></thead>'
    '<tbody><tr class="prio3">'
    '<td class="id"><a class="new" href="/trac_mcp_server/ticket/250">#250</a></td>'
    '<td class="summary"><a href="/trac_mcp_server/ticket/250">'
    "{SUMMARY}</a></td></tr></tbody></table></div>"
)
DL = (
    '<div><dl class="wiki compact"><dt><a class="new" '
    'href="/trac_mcp_server/ticket/123">#123</a></dt>'
    "<dd>{SUMMARY}</dd></dl></div>"
)
MD_LINK = "[x](http://e.com)"


def _warn(html):
    return build_warnings(
        markdown_source=None,
        tracwiki=TRACWIKI,
        facts=extract_facts(html),
        probes={},
        check_targets=False,
        source_format="tracwiki",
    )


def _codes(html):
    return [w["code"] for w in _warn(html)]


def test_table_summary_with_markdown_shape_does_not_fire():
    html = "<p>Clean prose.</p>" + TABLE.replace(
        "{SUMMARY}", "handlers[&#39;get&#39;](req, resp): neutral"
    )
    warnings = _warn(html)
    assert "literal_markup_in_render" not in [
        w["code"] for w in warnings
    ]
    assert not any(is_blocking(w) for w in warnings)


def test_list_format_summary_with_bare_close_braces_does_not_fire():
    html = "<p>Clean prose.</p>" + DL.replace(
        "{SUMMARY}", "first line }}} last line"
    )
    warnings = _warn(html)
    assert "literal_markup_in_render" not in [
        w["code"] for w in warnings
    ]
    assert not any(is_blocking(w) for w in warnings)


def test_same_text_in_authored_prose_still_fires_blocking():
    html = f"<p>See {MD_LINK} here.</p>" + TABLE.replace(
        "{SUMMARY}", "neutral"
    )
    warnings = _warn(html)
    found = [
        w for w in warnings if w["code"] == "literal_markup_in_render"
    ]
    assert found and is_blocking(found[0])


def test_tail_after_the_stripped_table_stays_prose_and_fires():
    # The text sits inside the wrapping <div>, directly after </table>,
    # so it is the stripped element's own tail (not the div's).
    html = TABLE.replace("{SUMMARY}", "neutral").replace(
        "</table></div>", f"</table>after {MD_LINK} text</div>"
    )
    facts = extract_facts(html)
    assert MD_LINK in facts.prose_text
    assert "literal_markup_in_render" in _codes(html)


def test_tail_after_the_stripped_dl_stays_prose():
    facts = extract_facts(
        DL.replace("{SUMMARY}", "neutral").replace(
            "</dl></div>", "</dl>tail words</div>"
        )
    )
    assert "tail words" in facts.prose_text


def test_authored_wiki_table_and_dl_are_not_stripped():
    html = (
        '<table class="wiki"><tr><td>cell words</td></tr></table>'
        '<dl class="wiki"><dt>term words</dt><dd>def words</dd></dl>'
    )
    prose = extract_facts(html).prose_text
    for word in ("cell words", "term words", "def words"):
        assert word in prose


def test_class_match_is_on_whole_tokens():
    html = (
        '<table class="listing ticketsX"><tr><td>aaa</td></tr></table>'
        '<dl class="notcompact"><dd>bbb</dd></dl>'
    )
    prose = extract_facts(html).prose_text
    assert "aaa" in prose and "bbb" in prose


def test_anchors_and_plain_text_still_see_the_stripped_table():
    facts = extract_facts(TABLE.replace("{SUMMARY}", "summary words"))
    assert any(
        a.href == "/trac_mcp_server/ticket/250" for a in facts.anchors
    )
    assert "summary words" in facts.plain_text
    assert "summary words" not in facts.prose_text
