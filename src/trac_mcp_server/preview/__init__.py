"""Dry-run preview of a Markdown write: convert, render, and warn.

Built for ticket #56 (``convert_preview``). ``facts`` extracts structured
data from Trac-rendered HTML and knows nothing about where the HTML came
from -- ticket #55 (post-write verification) reuses it against live page
HTML the same way this package's own tool reuses it against a dry-run
render.
"""

from .checks import build_warnings
from .facts import Anchor, CodeBlock, PreviewFacts, extract_facts
from .gate import (
    ADVISORY_CODES,
    BLOCKING_CODES,
    classify,
    corrective_action,
    format_refusal,
    is_blocking,
    suggestion_for,
)
from .live import (
    RenderCheckError,
    RenderedSection,
    TicketNotFoundError,
    TicketPage,
    WikiPageRender,
    read_ticket_page,
    read_wiki_page,
    ticket_sections,
    wiki_section,
)
from .verify import build_verify_warnings

__all__ = [
    "Anchor",
    "CodeBlock",
    "PreviewFacts",
    "extract_facts",
    "build_warnings",
    "ADVISORY_CODES",
    "BLOCKING_CODES",
    "classify",
    "corrective_action",
    "format_refusal",
    "is_blocking",
    "suggestion_for",
    "build_verify_warnings",
    "RenderedSection",
    "RenderCheckError",
    "TicketNotFoundError",
    "TicketPage",
    "WikiPageRender",
    "read_ticket_page",
    "read_wiki_page",
    "ticket_sections",
    "wiki_section",
]
