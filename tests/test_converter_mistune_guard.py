"""The converter refuses a mistune older than 3.4 at import (Trac #310)."""

import mistune
import pytest

from trac_mcp_server.converters import markdown_to_tracwiki as m


def test_a_specification_without_link_close_raises_naming_the_version():
    with pytest.raises(ImportError, match=r"found 3\.3\.0"):
        m._require_mistune_34({"link": "x"}, "3.3.0")


def test_a_specification_with_link_close_passes():
    assert m._require_mistune_34({"link_close": "x"}, "3.4.0") is None


def test_the_installed_specification_passes():
    spec = mistune.inline_parser.InlineParser.SPECIFICATION
    assert m._require_mistune_34(spec, "installed") is None
