"""
Tests for Trac project-index scraping (``detection.web_scraper``).

Used by ``list_instances``. Uses mocking to avoid live Trac dependency.
"""

import os
from unittest.mock import Mock
from urllib.parse import urlparse

import pytest
import requests


class TestProjectIndexScraping:
    """Tests for scrape_project_index -- multi-project host root page."""

    # Shape verified live against a real multi-project Trac host root.
    MOCK_INDEX_HTML = (
        b"<html><body>"
        b"<h1>Available Projects</h1>"
        b"<ul>"
        b'<li><a href="/bcs" title="BCS project">BCS</a></li>'
        b'<li><a href="/trac_mcp_server" title="Trac MCP Server">'
        b"Trac MCP Server</a></li>"
        b"</ul>"
        b"</body></html>"
    )

    def test_scrape_success(self):
        from trac_mcp_server.detection.web_scraper import (
            scrape_project_index,
        )

        mock_response = Mock()
        mock_response.content = self.MOCK_INDEX_HTML
        mock_response.raise_for_status = Mock()
        session = Mock()
        session.get.return_value = mock_response

        result = scrape_project_index(
            "https://trac.example.org", session, timeout=(10, 60)
        )

        assert len(result) == 2
        bcs = next(e for e in result if e["path"] == "/bcs")
        assert bcs["title"] == "BCS"
        assert bcs["description"] == "BCS project"
        assert bcs["url"] == "https://trac.example.org/bcs"
        session.get.assert_called_once_with(
            "https://trac.example.org", timeout=(10, 60)
        )

    def test_scrape_default_timeout(self):
        """A caller that passes no timeout still gets a bounded fetch."""
        from trac_mcp_server.detection.web_scraper import (
            scrape_project_index,
        )

        mock_response = Mock()
        mock_response.content = self.MOCK_INDEX_HTML
        mock_response.raise_for_status = Mock()
        session = Mock()
        session.get.return_value = mock_response

        result = scrape_project_index(
            "https://trac.example.org", session
        )

        assert len(result) == 2
        session.get.assert_called_once_with(
            "https://trac.example.org", timeout=10
        )

    def test_scrape_connection_failure_returns_empty_list(self):
        import requests as req

        from trac_mcp_server.detection.web_scraper import (
            scrape_project_index,
        )

        session = Mock()
        session.get.side_effect = req.RequestException(
            "Connection refused"
        )

        result = scrape_project_index(
            "https://trac.example.org", session
        )

        assert result == []

    def test_scrape_http_error_returns_empty_list(self):
        import requests as req

        from trac_mcp_server.detection.web_scraper import (
            scrape_project_index,
        )

        mock_response = Mock()
        mock_response.status_code = 403
        mock_response.raise_for_status.side_effect = req.HTTPError(
            response=mock_response
        )
        session = Mock()
        session.get.return_value = mock_response

        result = scrape_project_index(
            "https://trac.example.org", session
        )

        assert result == []

    def test_scrape_out_of_scope_returns_empty_list(self):
        from trac_mcp_server.core.scope import DestinationOutOfScope
        from trac_mcp_server.detection.web_scraper import (
            scrape_project_index,
        )

        session = Mock()
        session.get.side_effect = DestinationOutOfScope(
            "https://trac.example.org"
        )

        assert (
            scrape_project_index("https://trac.example.org", session)
            == []
        )

    def test_scrape_ignores_links_without_href(self):
        from trac_mcp_server.detection.web_scraper import (
            scrape_project_index,
        )

        mock_response = Mock()
        mock_response.content = (
            b"<html><body><ul><li><a>No href</a></li>"
            b'<li><a href="/bcs">BCS</a></li></ul></body></html>'
        )
        mock_response.raise_for_status = Mock()
        session = Mock()
        session.get.return_value = mock_response

        result = scrape_project_index(
            "https://trac.example.org", session
        )

        assert len(result) == 1
        assert result[0]["path"] == "/bcs"


@pytest.mark.live
def test_live_scrape_project_index():
    """Live: scrape the real multi-project Trac host's project index.

    Requires --run-live and TRAC_URL/USERNAME/PASSWORD env vars. Derives
    the host root from TRAC_URL (e.g. http://host:8000/trac_mcp_server ->
    http://host:8000) and expects the configured project to appear among
    the discovered projects.
    """
    from trac_mcp_server.detection.web_scraper import (
        scrape_project_index,
    )

    trac_url = os.environ["TRAC_URL"]
    parsed = urlparse(trac_url)
    host_root = f"{parsed.scheme}://{parsed.netloc}"
    session = requests.Session()
    session.auth = (
        os.environ["TRAC_USERNAME"],
        os.environ["TRAC_PASSWORD"],
    )

    results = scrape_project_index(host_root, session)

    assert len(results) > 0
    assert any(
        parsed.path.rstrip("/") == entry["path"] for entry in results
    )
