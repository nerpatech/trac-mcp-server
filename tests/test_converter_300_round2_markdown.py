"""Review round 2 of ticket #300: Image values and emphasis hazards."""

import pytest

from trac_mcp_server.converters.markdown_to_tracwiki import (
    convert_with_warnings,
    markdown_to_tracwiki,
)


class TestImageMultilineValues:
    """Finding 4."""

    def test_title_newline_becomes_a_space(self):
        out = markdown_to_tracwiki('![a](x.png "line1\nline2")')
        assert out == "[[Image(x.png, alt=a, title=line1 line2)]]"

    def test_alt_newline_becomes_a_space(self):
        out = markdown_to_tracwiki("![a\nb](x.png)")
        assert "\n" not in out
        assert "alt=a b" in out

    def test_whitespace_runs_collapse_and_ends_strip(self):
        out = markdown_to_tracwiki('![a](x.png "p   \n   q")')
        assert "\n" not in out
        assert "title=p q" in out


class TestEmphasisHazards:
    """Findings 5-7: the creole form is wrong here; keep quotes, warn."""

    @pytest.mark.parametrize(
        "markdown, expected",
        [
            ("'*Note:*", "'''Note:''"),
        ],
    )
    def test_quote_form_and_warning(self, markdown, expected):
        result = convert_with_warnings(markdown)
        warned = [
            w for w in result.warnings if w.startswith("Emphasis")
        ]
        assert len(warned) == 1, result.warnings
        assert result.text == expected

    # Ticket #335: the `!` is written [[span(!)]], so the creole form is safe.
    @pytest.mark.parametrize(
        "markdown, expected",
        [
            ("*'wow!*", "//'wow[[span(!)]]//"),
            ("**'wow!**", "**'wow[[span(!)]]**"),
            ("!*'a'*", "[[span(!)]]//'a'//"),
        ],
    )
    def test_a_bang_no_longer_blocks_the_creole_form(
        self, markdown, expected
    ):
        result = convert_with_warnings(markdown)
        assert not [
            w for w in result.warnings if w.startswith("Emphasis")
        ]
        assert result.text == expected

    def test_safe_italic_colon_without_quote_is_unchanged(self):
        assert markdown_to_tracwiki("*Note:*") == "''Note:''"

    def test_bold_ending_colon_is_not_unsafe(self):
        assert markdown_to_tracwiki("'**Note:**") == "'**Note:**"
