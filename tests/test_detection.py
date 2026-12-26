"""
Tests for Trac project-index scraping (``detection.web_scraper``).

Used by ``list_instances``. Uses mocking to avoid live Trac dependency.
"""

import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock
from urllib.parse import urljoin, urlparse

import pytest
import requests

from tests.live_helpers import (
    cleanup,
    strip_userinfo,
    trac_test_client,
    trac_test_url,
)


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

    def test_scrape_missing_ca_bundle_returns_empty_list(
        self, tmp_path
    ):
        """``requests`` raises a plain ``OSError`` for this, before it
        connects."""
        from trac_mcp_server.detection.web_scraper import (
            scrape_project_index,
        )

        with requests.Session() as session:
            session.trust_env = False
            session.verify = str(tmp_path / "missing.pem")
            result = scrape_project_index(
                "https://127.0.0.1:1/", session, 5
            )

        assert result == []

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

    @pytest.mark.parametrize(
        "not_a_session", [("user", "password"), None]
    )
    def test_scrape_raises_on_a_caller_error(self, not_a_session):
        """An empty index must not be what a wrong argument looks like
        (Trac /trac_mcp_server #326)."""
        from trac_mcp_server.detection.web_scraper import (
            scrape_project_index,
        )

        with pytest.raises(AttributeError):
            scrape_project_index(
                "https://trac.example.org", not_a_session
            )

    @pytest.mark.parametrize("body", [b"", b"  ", b"<!-- only -->"])
    def test_scrape_empty_document_returns_empty_list(self, body):
        from trac_mcp_server.detection.web_scraper import (
            scrape_project_index,
        )

        session = Mock()
        session.get.return_value = Mock(content=body)

        assert (
            scrape_project_index("https://trac.example.org", session)
            == []
        )

    @pytest.mark.parametrize(
        "location", ["http://[bad/", "http://.x/", "http://a:b/"]
    )
    def test_scrape_malformed_redirect_returns_empty_list(
        self, location
    ):
        """``requests`` lets a bare ``ValueError`` out for some of these,
        so a real session and server are used."""
        from trac_mcp_server.detection.web_scraper import (
            scrape_project_index,
        )

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with requests.Session() as session:
                session.trust_env = False
                result = scrape_project_index(
                    f"http://127.0.0.1:{server.server_port}/",
                    session,
                    5,
                )
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

        assert result == []

    def test_scrape_skips_only_the_malformed_link(self):
        from trac_mcp_server.detection.web_scraper import (
            scrape_project_index,
        )

        session = Mock()
        session.get.return_value = Mock(
            content=b'<ul><li><a href="http://[bad/">Bad</a></li>'
            b'<li><a href="/bcs">BCS</a></li></ul>'
        )

        result = scrape_project_index(
            "https://trac.example.org", session
        )

        assert [entry["path"] for entry in result] == ["/bcs"]


@pytest.mark.live
def test_live_scrape_project_index():
    """Live: scrape a project index that real Trac renders.

    The stage has no project index at its host root, so a throwaway
    /trac_test page carries the index's markup in an ``#!html`` block.
    This covers fetching with the session's login and parsing Trac's
    real output. It does not cover the host root's real template;
    ``MOCK_INDEX_HTML`` pins that shape offline.
    """
    from trac_mcp_server.detection.web_scraper import (
        scrape_project_index,
    )

    client = trac_test_client()
    path = urlparse(trac_test_url()).path
    page = f"Scratch/Ticket365ProjectIndex{uuid.uuid4().hex[:8]}"
    client.put_wiki_page(
        page,
        "{{{\n#!html\n<h1>Available Projects</h1><ul>"
        f'<li><a href="{path}" title="Testing Trac desc">'
        "Testing Trac</a></li>"
        '<li><a href="/other365" title="Other desc">Other</a></li>'
        "</ul>\n}}}\n",
        "test",
    )
    try:
        # No userinfo: requests would take the login from the URL.
        url = f"{strip_userinfo(trac_test_url())}/wiki/{page}"
        results = scrape_project_index(url, client.session)
        with requests.Session() as anonymous:
            anonymous.trust_env = False  # no netrc credentials
            anonymous.verify = client.session.verify
            status = anonymous.get(url, timeout=30).status_code
    finally:
        cleanup(client.delete_wiki_page, page, what=f"page {page}")

    # Trac's own navigation adds other list links.
    for href, title, description in (
        (path, "Testing Trac", "Testing Trac desc"),
        ("/other365", "Other", "Other desc"),
    ):
        assert [e for e in results if e["path"] == href] == [
            {
                "path": href,
                "title": title,
                "description": description,
                "url": urljoin(url, href),
            }
        ], results
    assert status in (401, 403), (
        f"an anonymous GET answered {status}: the test instance must "
        "require a login for this row to show that the session's "
        "credentials were used"
    )
