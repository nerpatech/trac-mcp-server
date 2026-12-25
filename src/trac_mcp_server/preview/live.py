"""Fetching and scoping live-rendered ticket/wiki pages (ticket #55).

No MCP knowledge -- these functions turn a live Trac page into
:class:`RenderedSection` objects that ``extract_facts``/``build_verify_
warnings`` can consume unchanged, the same way ``convert_preview`` feeds
them a dry-run render (ticket #56).

Each kind of page has a ``read_*`` function, which makes the requests,
and a parse function, which does the lxml work with no client, so a
caller holds a request slot only for the former (ticket #311).
"""

import re
from dataclasses import dataclass

from lxml import html as lxml_html

from ..core.client import TracClient

# Trac's own template ids/classes for the parts of a ticket page this
# module scopes to. Confirmed live against tickets #55 and #57
# (2026-09-01): the description's outer wrapper is `<div class=
# "description">`, its actual text is the nested `.searchable` div; each
# changelog entry (field change OR comment) is a `<div class="change"
# id="trac-change-<N>-<ts>">`, and only entries that carry a comment also
# have a nested `.comment` div -- a field-only change (e.g. "status
# changed") has none, and is skipped rather than reported as an empty
# section.
_DESCRIPTION_XPATH = (
    '//div[@class="description"]//div[contains(@class,"searchable")]'
)
_CHANGE_DIV_XPATH = '//div[contains(@class,"change")][@id]'
_COMMENT_IN_CHANGE_XPATH = './/div[contains(@class,"comment")]'
_CHANGE_ID_RE = re.compile(r"^trac-change-(\d+)-")


class RenderCheckError(Exception):
    """Raised when a live page can't be scoped the way this module
    expects -- e.g. the description selector matches nothing, which
    means Trac's ticket template changed, not that the ticket is
    unusually empty. Callers must surface this as an error, never as a
    quiet zero-findings result."""


class TicketNotFoundError(RenderCheckError):
    """The ticket page itself returned HTTP 404 -- distinct from
    :class:`RenderCheckError`'s general "the template doesn't look like
    what we expect" case, so a caller can map it to a friendlier
    not-found response instead of a generic server error."""


@dataclass(frozen=True, slots=True)
class RenderedSection:
    """One scoped, absolutized piece of a live-rendered page.

    Attributes:
        kind: ``"description"``, ``"comment"``, or ``"page"``.
        ref: The comment number (as a string) for a ``"comment"``
            section, else None.
        html: The section's HTML, with every ``<a href>`` rewritten to an
            absolute URL (root-relative hrefs come back from Trac as-is,
            e.g. ``/trac_mcp_server/ticket/27``, which ``probe_targets``
            and any caller resolving the URL can't use directly).
        tracwiki: The stored TracWiki source paired with this render, or
            None if no source could be paired (see ``source_paired``).
        source_paired: Whether ``tracwiki`` is real paired source. False
            means the source-driven checks (the InterTrac-prefix rule)
            were skipped for this section -- the caller must report that
            skip explicitly rather than let an unrun check read as a
            pass (``Rules/testing/InstrumentDontInfer``).
    """

    kind: str
    ref: str | None
    html: str
    tracwiki: str | None
    source_paired: bool


def _absolutize(element, base_url: str) -> str:
    """Rewrite every ``<a href>`` under ``element`` to an absolute URL
    (in place) and return its serialized HTML."""
    element.make_links_absolute(base_url)
    return str(lxml_html.tostring(element, encoding="unicode"))


@dataclass(frozen=True, slots=True)
class WikiPageRender:
    """What :func:`read_wiki_page` read: a wiki page's rendered HTML and
    stored source, and the URL its links are resolved against."""

    base_url: str
    html: str
    tracwiki: str


@dataclass(frozen=True, slots=True)
class TicketPage:
    """What :func:`read_ticket_page` read. ``changelog`` is None when
    comments were not asked for. ``title`` is the ticket's own title as
    :func:`_ticket_title` builds it."""

    ticket_id: int
    base_url: str
    html: str
    description_source: str
    changelog: list | None
    title: str | None


def _ticket_title(attributes: dict) -> str | None:
    """A ticket's title in the shape of Trac's link title, without the
    ``#N: `` prefix: ``<type>: <summary> (<status>)``, the status being
    ``closed: <resolution>`` for a closed ticket with a resolution. An
    empty type or status is left out, and the summary is not shortened.

    Args:
        attributes: The attributes ``ticket.get`` returns.

    Returns:
        None when there is no summary.
    """
    summary = " ".join((attributes.get("summary") or "").split())
    if not summary:
        return None
    ticket_type = attributes.get("type")
    status = attributes.get("status")
    resolution = attributes.get("resolution")
    if status == "closed" and resolution:
        status = f"{status}: {resolution}"
    title = f"{ticket_type}: {summary}" if ticket_type else summary
    return f"{title} ({status})" if status else title


def read_wiki_page(
    client: TracClient, page_name: str, version: int | None = None
) -> WikiPageRender:
    """Read a wiki page's live render and its stored source.

    Args:
        client: TracClient for the instance to fetch from.
        page_name: Wiki page name.
        version: Optional specific version (default: latest).
    """
    html = client.get_wiki_page_html(page_name, version)
    tracwiki = client.get_wiki_page(page_name, version)
    return WikiPageRender(
        base_url=client.config.trac_url, html=html, tracwiki=tracwiki
    )


def wiki_section(render: WikiPageRender) -> RenderedSection:
    """A wiki page's render, paired with its stored source.

    Returns:
        A single ``"page"`` :class:`RenderedSection`. ``wiki.getPageHTML``
        returns a clean ``<html><body>...</body></html>`` fragment with no
        chrome and already-absolute external hrefs, so no scoping is
        needed here -- unlike a ticket page.
    """
    tree = lxml_html.fromstring(render.html)
    return RenderedSection(
        kind="page",
        ref=None,
        html=_absolutize(tree, render.base_url),
        tracwiki=render.tracwiki,
        source_paired=True,
    )


def read_ticket_page(
    client: TracClient, ticket_id: int, include_comments: bool = True
) -> TicketPage:
    """Read a ticket's live page and the sources it is paired with.

    Args:
        client: TracClient for the instance to fetch from.
        ticket_id: Ticket number.
        include_comments: Whether to also read the changelog, the comment
            sources.

    Raises:
        TicketNotFoundError: If the page answers HTTP 404.
        requests.HTTPError: Any other error status.
    """
    base_url = client.config.trac_url.rstrip("/")
    response = client.session.get(
        f"{base_url}/ticket/{ticket_id}",
        timeout=(10, client.config.rpc_timeout),
    )
    if response.status_code == 404:
        raise TicketNotFoundError(f"Ticket #{ticket_id} not found.")
    response.raise_for_status()
    ticket_data = client.get_ticket(ticket_id)
    return TicketPage(
        ticket_id=ticket_id,
        base_url=base_url,
        html=response.text,
        description_source=ticket_data[3].get("description", ""),
        changelog=(
            client.get_ticket_changelog(ticket_id)
            if include_comments
            else None
        ),
        title=_ticket_title(ticket_data[3]),
    )


def ticket_sections(page: TicketPage) -> list[RenderedSection]:
    """A ticket page's render, scoped and paired section by section.

    Returns:
        One ``"description"`` section, followed by one ``"comment"``
        section per changelog entry that actually carries comment text
        (a field-only change, e.g. "status changed", has no comment div
        and is skipped) -- only when the page was read with comments.

    Raises:
        RenderCheckError: If the description selector matches nothing --
            a Trac template change, not a legitimately empty ticket
            (Trac always renders a description div, even for one that's
            blank).
    """
    base_url = page.base_url
    tree = lxml_html.fromstring(page.html)

    desc_nodes = tree.xpath(_DESCRIPTION_XPATH)
    if not desc_nodes:
        raise RenderCheckError(
            "Could not locate the description in ticket "
            f"#{page.ticket_id}'s rendered page (selector matched "
            "nothing) -- Trac's ticket template may have changed."
        )

    sections = [
        RenderedSection(
            kind="description",
            ref=None,
            html=_absolutize(desc_nodes[0], base_url),
            tracwiki=page.description_source,
            source_paired=True,
        )
    ]

    if page.changelog is None:
        return sections

    comment_source_by_number: dict[str, str] = {}
    for entry in page.changelog:
        field, oldvalue, newvalue = entry[2], entry[3], entry[4]
        if field == "comment" and newvalue:
            # The HTML's trac-change-N- id carries the comment's own
            # number, so a threaded row ("2.5") keys on "5" (Trac #131).
            parsed = TracClient.parse_comment_number(oldvalue)
            if parsed is not None:
                comment_source_by_number[str(parsed.cnum)] = newvalue

    for change_div in tree.xpath(_CHANGE_DIV_XPATH):
        match = _CHANGE_ID_RE.match(change_div.get("id") or "")
        if not match:
            continue
        comment_number = match.group(1)

        comment_nodes = change_div.xpath(_COMMENT_IN_CHANGE_XPATH)
        if not comment_nodes:
            # A field-only change (status/owner/etc) -- no comment text
            # was authored here, nothing to render-check.
            continue

        source = comment_source_by_number.get(comment_number)
        sections.append(
            RenderedSection(
                kind="comment",
                ref=comment_number,
                html=_absolutize(comment_nodes[0], base_url),
                tracwiki=source,
                source_paired=source is not None,
            )
        )

    return sections
