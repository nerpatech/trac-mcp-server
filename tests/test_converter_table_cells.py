"""Table cells that start with `=`, and centred cells (ticket #300, CG11).

Trac 1.6 reads a cell's alignment from its whitespace: `||x ||` left,
`|| x||` right, `||  x  ||` centre (two spaces each side), `|| x ||` (one
each side) none, and `||=` opens a header cell. The converter wrote centre
as `|| x ||` (no alignment) and a body cell `=SUM(A1)` as `||=SUM(A1)||`, a
header cell that lost its `=`.
"""

import re

import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    markdown_to_tracwiki,
)

_HEADS = {
    "---": "||=h=||=k=||\n",
    ":--": "||=h =||=k=||\n",
    "--:": "||= h=||=k=||\n",
    ":-:": "||= h =||=k=||\n",
}


def _table(cell: str, align: str) -> str:
    return f"| h | k |\n|{align}|---|\n| {cell} | x |"


@pytest.mark.parametrize(
    "cell, align, expected_first_cell",
    [
        # a cell with no leading `=`
        ("a", "---", "a"),
        ("a", ":--", "a "),
        ("a", "--:", " a"),
        ("a", ":-:", "  a  "),
        # a cell starting with `=`
        ("=SUM(A1)", "---", " =SUM(A1) "),
        ("=SUM(A1)", ":--", " =SUM(A1) "),
        ("=SUM(A1)", "--:", " =SUM(A1)"),
        ("=SUM(A1)", ":-:", "  =SUM(A1)  "),
    ],
)
def test_body_cells(cell, align, expected_first_cell):
    out = markdown_to_tracwiki(_table(cell, align))
    assert out == _HEADS[align] + f"||{expected_first_cell}||x||"


def test_the_fixture_row():
    out = markdown_to_tracwiki("| h | k |\n|---|---|\n| =SUM(A1) | x |")
    assert out == "||=h=||=k=||\n|| =SUM(A1) ||x||"


def test_a_cell_with_an_equals_inside_is_unchanged():
    out = markdown_to_tracwiki(_table("a=b", "---"))
    assert out == _HEADS["---"] + "||a=b||x||"


def test_a_header_cell_starting_with_equals_is_unchanged():
    out = markdown_to_tracwiki("| =SUM(A1) | k |\n|---|---|\n| a | b |")
    assert out.splitlines()[0] == "||==SUM(A1)=||=k=||"


@pytest.mark.parametrize(
    "align, cell",
    [("---", " "), (":--", " "), ("--:", " "), (":-:", "  ")],
)
def test_an_empty_body_cell_keeps_its_spacing(align, cell):
    out = markdown_to_tracwiki(f"| h | k |\n|{align}|---|\n|  | x |")
    assert out == _HEADS[align] + f"||{cell}||x||"


# -- Live: the real renderer on /trac_test ---------------------------------


@pytest.mark.live
def test_live_cells_render_with_their_alignment_and_no_header():
    from tests.live_helpers import TEST_INSTANCE, trac_test_registry
    from trac_mcp_server.config_bootstrap import bootstrap_config
    from trac_mcp_server.core.client import TracClient

    config, _ = bootstrap_config()
    client = TracClient(
        trac_test_registry(config).resolve(TEST_INSTANCE)
    )
    md = (
        "| a | b | c | d |\n|---|:--|--:|:-:|\n"
        "| =SUM(A1) | =l | =r | =c |\n| p | q | r | s |"
    )
    html = client.wiki_to_html(markdown_to_tracwiki(md))
    rows = re.findall(r"<tr>(.*?)</tr>", html, re.S)
    assert len(rows) == 3, html
    assert re.findall(r"<th>", rows[0]) and "<td" not in rows[0]
    first = re.findall(r"<(td|th)([^>]*)>(.*?)</\1>", rows[1], re.S)
    assert [t for t, _, _ in first] == ["td"] * 4, html
    assert [c.strip() for _, _, c in first] == [
        "=SUM(A1)",
        "=l",
        "=r",
        "=c",
    ]
    styles = [a for _, a, _ in first]
    assert styles[0].strip() == ""
    assert "text-align: left" not in styles[0]
    assert "right" in styles[2] and "center" in styles[3]
    second = re.findall(r"<td([^>]*)>", rows[2])
    assert "left" in second[1] and "right" in second[2]
    assert "center" in second[3]
