"""Review round 2 of ticket #300: HTML to Markdown cells and headings."""

from trac_mcp_server.converters.html_to_markdown import (
    trac_html_to_markdown,
)


def _md(html):
    return trac_html_to_markdown(html, None).text


class TestBrInCode:
    """Finding 8."""

    def test_br_in_code_in_a_cell_is_a_space(self):
        out = _md(
            "<table><tr><th>h</th></tr>"
            "<tr><td><code>a<br>b</code></td></tr></table>"
        )
        assert out.endswith("| `a b` |")

    def test_br_in_a_cell_is_still_br(self):
        out = _md(
            "<table><tr><th>h</th></tr><tr><td>a<br>b</td></tr></table>"
        )
        assert "a<br>b" in out


class TestClosingHashes:
    """Finding 9."""

    def test_hash_already_escaped_is_not_escaped_twice(self):
        assert _md("<h2>a\n#</h2>") == "## a \\#"

    def test_plain_trailing_hash(self):
        assert _md("<h2>C#</h2>") == "## C\\#"

    def test_two_trailing_hashes_after_a_break(self):
        assert _md("<h2>a\n##</h2>") == "## a \\#\\#"

    def test_backslash_before_the_hash_is_text(self):
        assert _md("<h2>a\\#</h2>") == "## a\\\\\\#"
