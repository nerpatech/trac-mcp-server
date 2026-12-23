"""
Web scraping utilities for Trac hosts.

Scrapes a multi-project host's root page for its project index
(``list_instances``).
"""

import logging
from typing import Any
from urllib.parse import urljoin

import requests
from lxml import html

logger = logging.getLogger(__name__)


def scrape_project_index(
    host_url: str,
    session: requests.Session,
    timeout: float | tuple[float, float] = 10,
) -> list[dict[str, Any]]:
    """
    Scrape a multi-project Trac host's root "Available Projects" page.

    Args:
        host_url: Trac host root URL (e.g. "http://host:8000/")
        session: The session to fetch with -- a ``TracClient``'s own, so the
            caller's credentials, the instance's TLS settings (``verify`` /
            ``TRAC_INSECURE``) and the scope check apply. The root page is
            typically unauthenticated, but the session's auth goes along in
            case a deployment restricts it.
        timeout: ``requests`` timeout, a number or a (connect, read) pair.

    Returns:
        List of dicts with keys: path, title, description, url -- one per
        project link found in the page's ``<ul><li><a>`` listing.
        Returns an empty list on any failure (never raises).
    """
    try:
        response = session.get(host_url, timeout=timeout)
        response.raise_for_status()

        tree = html.fromstring(response.content)

        results = []
        for link in tree.xpath("//ul/li/a"):
            href = link.get("href")
            if not href:
                continue
            results.append(
                {
                    "path": href,
                    "title": link.text_content().strip(),
                    "description": link.get("title", ""),
                    "url": urljoin(host_url, href),
                }
            )

        logger.debug(
            "Discovered %d projects at %s", len(results), host_url
        )
        return results

    except requests.HTTPError as e:
        logger.warning(
            "Project index scrape failed: HTTP %s",
            e.response.status_code
            if e.response is not None
            else "unknown",
        )
        return []

    except requests.RequestException as e:
        logger.warning(
            "Project index scrape failed: connection error - %s", e
        )
        return []

    except Exception as e:
        logger.warning(
            "Project index scrape failed: unexpected error - %s", e
        )
        return []
