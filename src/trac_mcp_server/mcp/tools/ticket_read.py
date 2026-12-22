"""Read-only ticket tool handlers for MCP server.

This module implements ticket read operations: search, get, and changelog.
All tools use async handlers with run_sync() to bridge synchronous TracClient calls,
automatic Markdown conversion, and structured error responses.
"""

import json
import re
import xmlrpc.client
from datetime import datetime
from typing import Any

import mcp.types as types

from ...core.async_utils import run_sync
from ...core.client import TracClient
from ...core.faults import is_missing_method_fault
from .errors import build_error_response, format_timestamp
from .registry import ToolSpec
from .source_format import reject_removed_conversion_args

# Default cap on comment bodies returned by ticket_get. A thread longer
# than this keeps its head and tail and reports the omitted middle loudly --
# a silent truncation would recreate the bug ticket #60 is about.
DEFAULT_MAX_COMMENTS = 50

# Tool definitions for list_tools()
TICKET_READ_TOOLS = [
    types.Tool(
        name="ticket_search",
        description="Search tickets with filtering by status, owner, and keywords. Returns ticket IDs with summaries, status, owner, milestone and their web URLs. The total is the full number of matches unless the query sets its own max or page (then Trac's paging applies); max_results (max 100) limits how many are listed.",
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Trac query string (e.g., 'status=new', 'owner=alice', 'status!=closed&keywords~=urgent'). Default: 'status!=closed' (open tickets)",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum results to list (default: 10, max: 100); the reported total is still the full match count, unless the query sets its own max or page (then Trac's paging applies)",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 100,
                },
            },
            "required": [],
        },
    ),
    types.Tool(
        name="ticket_get",
        description="Get full ticket details: summary, description, field values, web URL, and -- by default -- every comment with its number, author and timestamp, so one call covers the whole ticket. Set include_comments=false when you only need field values or the _ts change token before a write. Attributes beyond the named fields (severity, version, custom fields) come back in other_fields. Response includes a change token (_ts) -- pass it to ticket_update's base_ts to detect if the ticket changes before your write lands. Use ticket_changelog for full field-change history. The description and comment bodies are returned as stored: TracWiki, byte-for-byte.",
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "ticket_id": {
                    "type": "integer",
                    "description": "Ticket number to retrieve",
                    "minimum": 1,
                },
                "include_comments": {
                    "type": "boolean",
                    "description": "If true (the default), also return the ticket's comments -- number, author, timestamp and body. Set false only when you do not need them, e.g. fetching _ts before a write.",
                    "default": True,
                },
                "max_comments": {
                    "type": "integer",
                    "description": "Maximum comment bodies to return (default: 50). A longer thread keeps its oldest and newest comments, drops the middle, and says so explicitly, naming the omitted comment numbers; the reported total is always exact. Ignored when include_comments is false.",
                    "default": DEFAULT_MAX_COMMENTS,
                    "minimum": 1,
                },
            },
            "required": ["ticket_id"],
        },
    ),
    types.Tool(
        name="ticket_changelog",
        description="Get ticket change history. Use this to investigate who changed what and when. Comment content is returned as stored: TracWiki, byte-for-byte.",
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "ticket_id": {
                    "type": "integer",
                    "description": "Ticket number to get history for",
                    "minimum": 1,
                },
            },
            "required": ["ticket_id"],
        },
    ),
    types.Tool(
        name="ticket_fields",
        description="Get all ticket field definitions (standard + custom fields). Returns field metadata including name, type, label, options (for select fields), and custom flag. Use to discover instance-specific ticket schema.",
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {},
            "required": [],
        },
    ),
    types.Tool(
        name="ticket_actions",
        description="Get valid workflow actions for a ticket's current state. Returns available state transitions (e.g., accept, resolve, reassign). Essential for agents to know which actions are possible before updating ticket status.",
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "ticket_id": {
                    "type": "integer",
                    "description": "Ticket number to retrieve actions for",
                    "minimum": 1,
                }
            },
            "required": ["ticket_id"],
        },
    ),
]


def _ticket_url(client: TracClient, ticket_id: int) -> str:
    """Build the web-facing URL for a ticket.

    Without this, an agent asked to "include links" has no way to know --
    ticket_search/ticket_get results carried no URL at all, so it either
    guesses (often wrong: the MCP client's own host, not Trac's) or omits
    links entirely.
    """
    return f"{client.config.trac_url.rstrip('/')}/ticket/{ticket_id}"


# Trac's own clause splitter: ``&`` not preceded by a backslash.
_CLAUSE_SPLITTER = re.compile(r"(?<!\\)&")


def _unpaged(query: str) -> str:
    """Return ``query`` with paging switched off, unless the caller paged.

    Trac pages ``ticket.query`` at ``items_per_page`` (100 by default), so
    a query that says nothing about paging returns at most 100 ids and the
    count of matches can never exceed 100. The TracXMLRPC docstring of
    ``ticket.query`` says "Using max=0 will turn off paging", so ``&max=0``
    is appended (``max=0`` alone for an empty query) -- the same thing
    ``ticket_list`` does (Trac /trac_mcp_server #290).

    A query that already has a ``max`` or ``page`` parameter is returned
    unchanged: the caller asked for that page. Only a parameter NAME (the
    text before its first ``=``) counts, so ``keywords~=maxim`` is not one.
    The query is split on ``&`` the way Trac splits it
    (``Query._clause_splitter`` in ``trac/ticket/query.py``): a backslash
    escapes the ``&``, so ``summary~=a\\&max=1`` is one clause with no
    ``max`` parameter and still gets ``&max=0``.
    """
    names = {
        part.split("=", 1)[0] for part in _CLAUSE_SPLITTER.split(query)
    }
    if names & {"max", "page"}:
        return query
    return f"{query}&max=0" if query else "max=0"


async def _handle_search(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ticket_search."""
    query = args.get("query", "status!=closed")
    max_results = args.get("max_results", 10)

    # Ensure max_results is within bounds
    max_results = min(max(1, max_results), 100)

    # Search for tickets
    ticket_ids = await run_sync(client.search_tickets, _unpaged(query))

    if not ticket_ids:
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text", text="No tickets found matching query."
                )
            ],
            structured_content={
                "tickets": [],
                "total": 0,
                "showing": 0,
                "failed_ids": [],
            },
        )

    # total is the full match count; max_results limits only what is
    # fetched and listed.
    total = len(ticket_ids)
    ticket_ids = ticket_ids[:max_results]

    # One multicall for the shown tickets. An id that failed to load is
    # absent from the dict; a transport error raises.
    loaded = await run_sync(client.get_tickets, ticket_ids)

    failed_ids: list[int] = []
    results = []
    tickets_json = []
    for tid in ticket_ids:
        if tid not in loaded:
            failed_ids.append(tid)
            continue
        try:
            attrs = loaded[tid][
                3
            ]  # [id, created, modified, attributes]
            item = {
                "id": tid,
                "summary": attrs.get("summary") or "",
                "status": attrs.get("status") or "",
                "owner": attrs.get("owner") or "",
                "milestone": attrs.get("milestone") or "",
                "url": _ticket_url(client, tid),
            }
        except (IndexError, TypeError, KeyError, AttributeError):
            # A malformed ticket.get value fails that one ticket only.
            failed_ids.append(tid)
            continue
        results.append(
            f"- #{item['id']}: {item['summary']} (status: {item['status']}, owner: {item['owner']}, milestone: {item['milestone']}) - {item['url']}"
        )
        tickets_json.append(item)

    # Format response
    header = f"Found {total} tickets"
    if total > len(tickets_json):
        header += f" (showing {len(tickets_json)})"
    header += ":"

    response_text = header + "\n" + "\n".join(results)
    if total > max_results:
        if total <= 100:
            response_text += "\n\nUse max_results to see more."
        else:
            response_text += (
                "\n\nmax_results stops at 100; narrow the query (by "
                "milestone, component, owner, or with order=id and an id "
                "range such as id=101..300) to see the rest."
            )
    if failed_ids:
        failed_list = ", ".join(f"#{tid}" for tid in failed_ids)
        response_text += (
            f"\n\nWarning: failed to load {len(failed_ids)} "
            f"ticket(s) that matched the search: {failed_list}. "
            "They are counted in the total but not listed; retry the "
            "search to try loading them again."
        )

    return types.CallToolResult(
        content=[types.TextContent(type="text", text=response_text)],
        structured_content={
            "tickets": tickets_json,
            "total": total,
            "showing": len(tickets_json),
            "failed_ids": failed_ids,
        },
    )


def _extract_comments(changelog: list) -> list[dict[str, Any]]:
    """Pull just the comments out of a raw changelog.

    Field-only changelog entries (a status change, a description edit)
    are dropped here, before anything is formatted -- so a description
    edit's two full copies of the description never reach the response.

    Args:
        changelog: Raw changelog rows, [timestamp, author, field,
            oldvalue, newvalue, permanent].

    Returns:
        One dict per comment carrying number, author, timestamp and body,
        in changelog order. Trac stores a comment's number in the entry's
        ``oldvalue``: ``"5"``, or ``"2.5"`` for comment 5 threaded as a
        reply to comment 2. ``number`` is the comment's own number (the
        last dotted part, ``"5"`` for both), the key
        ``ticket_render_check``'s ``comment`` parameter is keyed on, so
        the number reported here is the one that tool accepts. A
        threaded comment also carries ``in_reply_to`` (``"2"``, or
        ``"description"`` for a reply to the ticket description, whose
        oldvalue is ``"description.5"``, Trac #207); a flat one has no
        such key. An entry without a parseable number yields
        ``number: None`` rather than a fabricated ordinal.
    """
    comments: list[dict[str, Any]] = []
    for entry in changelog:
        if not isinstance(entry, (list, tuple)) or len(entry) < 5:
            continue
        timestamp, author, field, oldvalue, newvalue = entry[:5]
        if field != "comment" or not newvalue:
            continue

        body = newvalue
        parsed = TracClient.parse_comment_number(oldvalue)
        comment: dict[str, Any] = {
            "number": str(parsed.cnum) if parsed else None,
            "author": author,
            "timestamp": format_timestamp(timestamp),
            "body": body,
        }
        if parsed is not None and parsed.reply_to is not None:
            comment["in_reply_to"] = str(parsed.reply_to)
        comments.append(comment)
    return comments


def _cap_comments(
    comments: list[dict[str, Any]], max_comments: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split comments into the ones kept and the ones dropped.

    Keeps the head and the tail, drops the middle: a long thread usually
    has its scope set in the earliest comments and corrected in the
    latest, and both ends matter to a reader deciding what to do next.

    Args:
        comments: All comments, in order.
        max_comments: Maximum number to keep (at least 1).

    Returns:
        ``(kept, omitted)``. ``omitted`` is empty when the thread fits.
    """
    max_comments = max(1, max_comments)
    if len(comments) <= max_comments:
        return comments, []

    head = (max_comments + 1) // 2
    tail = max_comments - head
    tail_start = len(comments) - tail if tail else len(comments)
    return (
        comments[:head] + comments[tail_start:],
        comments[head:tail_start],
    )


def _comment_ref(comment: dict[str, Any]) -> str:
    """Render a comment's number as a reference, or flag its absence."""
    number = comment.get("number")
    return (
        f"comment:{number}"
        if number
        else "comment (number unavailable)"
    )


def _omitted_notice(omitted: list[dict[str, Any]]) -> str:
    """Build the loud notice naming the comments that were dropped."""
    first = _comment_ref(omitted[0])
    last = _comment_ref(omitted[-1])
    return (
        f"*** {len(omitted)} comment(s) omitted from the middle of this "
        f"thread ({first} through {last}). This response is NOT the full "
        "comment history -- read the omitted comments with "
        "ticket_changelog, or raise max_comments. ***"
    )


def _format_comment_section(
    comments: list[dict[str, Any]],
    omitted: list[dict[str, Any]],
    total: int,
) -> list[str]:
    """Format the comments block of ticket_get's text response.

    The omitted-middle notice is deliberately loud: a caller who believes
    they read the ticket, having read half of it, is the failure this
    whole feature exists to prevent.

    Args:
        comments: The comments actually being shown, in order.
        omitted: The dropped middle, empty when nothing was dropped.
        total: Exact number of comments on the ticket, dropped included.

    Returns:
        Response lines, starting with a blank separator line.
    """
    if not total:
        return ["", "## Comments", "(none)"]

    heading = f"## Comments ({total} total"
    if omitted:
        heading += f", {len(comments)} shown, {len(omitted)} omitted"
    heading += ")"
    lines = ["", heading]

    # _cap_comments keeps ceil(max/2) at the head, so the notice belongs
    # at that index -- or after everything, when the tail half is empty.
    head_count = (len(comments) + 1) // 2 if omitted else len(comments)
    for index, comment in enumerate(comments):
        if omitted and index == head_count:
            lines.extend(["", _omitted_notice(omitted)])
        # Only the heading carries "(reply to M)"; the omitted notice
        # names its range by the plain ref.
        in_reply_to = comment.get("in_reply_to")
        if in_reply_to == "description":
            reply_note = " (reply to the description)"
        elif in_reply_to:
            reply_note = f" (reply to {in_reply_to})"
        else:
            reply_note = ""
        lines.extend(
            [
                "",
                f"### {_comment_ref(comment)}{reply_note} -- "
                f"{comment['author']}, {comment['timestamp']}",
                comment["body"],
            ]
        )
    if omitted and head_count >= len(comments):
        lines.extend(["", _omitted_notice(omitted)])
    return lines


# Attributes ticket_get reports under their own names, plus the ones
# it must not repeat under other_fields.
_NAMED_ATTRS = frozenset(
    {
        "summary",
        "description",
        "status",
        "owner",
        "reporter",
        "type",
        "priority",
        "component",
        "milestone",
        "keywords",
        "cc",
        "resolution",
        "_ts",
        "time",
        "changetime",
    }
)


def _other_field_value(value: Any) -> Any:
    """An unset value reads as ""; a datetime goes through
    format_timestamp, like created/modified."""
    if value is None:
        return ""
    if isinstance(value, (datetime, xmlrpc.client.DateTime)):
        return format_timestamp(value)
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


# A text value holding any of these is JSON-quoted on the Other fields
# line: a custom textarea field can hold newlines, and a bare ' | ' or a
# leading quote would read as the line's own syntax.
_QUOTE_TRIGGERS = ("\n", "\r", "|", '"')


def _other_field_text(value: Any) -> str:
    """How one other_fields value appears on the text line: bare, unless
    it would break the line or its separators, then JSON-quoted."""
    if isinstance(value, str) and any(
        c in value for c in _QUOTE_TRIGGERS
    ):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


async def _handle_get(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ticket_get."""
    ticket_id = args.get("ticket_id")
    if not ticket_id:
        return build_error_response(
            "validation_error",
            "ticket_id is required",
            "Provide ticket_id parameter.",
        )

    format_error = reject_removed_conversion_args(args)
    if format_error is not None:
        return format_error

    include_comments = args.get("include_comments", True)
    max_comments = args.get("max_comments", DEFAULT_MAX_COMMENTS)

    # Get ticket data
    ticket_data = await run_sync(client.get_ticket, ticket_id)

    # Parse response: [id, created, modified, attributes]
    if not isinstance(ticket_data, list) or len(ticket_data) < 4:
        return build_error_response(
            "server_error",
            "Invalid ticket data format",
            "Contact Trac administrator.",
        )

    ticket_id_resp = ticket_data[0]
    created = ticket_data[1]
    modified = ticket_data[2]
    attrs = ticket_data[3]

    # Extract fields
    # Trac returns the key with value None for a field that was never set
    # (`attrs.get(name, "")` only defaults an absent key). The response
    # lines are joined as strings and structuredContent is typed, so every
    # string field reads as "" when unset (Trac #141).
    summary = attrs.get("summary") or ""
    description = attrs.get("description") or ""
    status = attrs.get("status") or ""
    owner = attrs.get("owner") or ""
    reporter = attrs.get("reporter") or ""
    ticket_type = attrs.get("type") or ""
    priority = attrs.get("priority") or ""
    component = attrs.get("component") or ""
    milestone = attrs.get("milestone") or ""
    keywords = attrs.get("keywords") or ""
    cc = attrs.get("cc") or ""
    resolution = attrs.get("resolution") or ""
    change_token = attrs.get("_ts")

    # Every other attribute (severity, version, custom fields). `time` and
    # `changetime` are already reported as created/modified.
    other_fields = {
        name: _other_field_value(value)
        for name, value in sorted(attrs.items())
        if name not in _NAMED_ATTRS
    }

    # Returned as stored. Nothing converts on this leg any more, so a
    # read-edit-write round trip is byte-exact (ticket #69).
    description_output = description

    # Format timestamps
    created_str = format_timestamp(created)
    modified_str = format_timestamp(modified)
    url = _ticket_url(client, ticket_id_resp)

    # Comments live in the changelog, not in the ticket attributes.
    # Fetching them by default is what makes one ticket_get the whole
    # ticket; a failure here degrades loudly rather than silently
    # dropping them (ticket #60).
    comments: list[dict[str, Any]] = []
    omitted: list[dict[str, Any]] = []
    comments_error: str | None = None
    if include_comments:
        try:
            changelog = await run_sync(
                client.get_ticket_changelog, ticket_id
            )
        except Exception as exc:  # noqa: BLE001 -- reported, not swallowed
            comments_error = str(exc)
        else:
            comments, omitted = _cap_comments(
                _extract_comments(changelog or []), max_comments
            )
    comment_total = len(comments) + len(omitted)

    # Build response
    response_lines = [
        f"Ticket #{ticket_id_resp}: {summary}",
        f"Status: {status} | Owner: {owner} | Reporter: {reporter} | Type: {ticket_type}",
        f"Priority: {priority} | Component: {component} | Milestone: {milestone}",
        f"Keywords: {keywords} | Cc: {cc}"
        + (f" | Resolution: {resolution}" if resolution else ""),
        *(
            [
                "Other fields: "
                + " | ".join(
                    f"{k}={_other_field_text(v)}"
                    for k, v in other_fields.items()
                )
            ]
            if other_fields
            else []
        ),
        f"Created: {created_str} | Modified: {modified_str}",
        f"URL: {url}",
        f"Change token (base_ts): {change_token}"
        " -- pass this to ticket_update's base_ts to detect if the "
        "ticket changes before your write lands.",
        "",
        "## Description",
        description_output,
    ]

    if comments_error is not None:
        response_lines.extend(
            [
                "",
                "## Comments",
                "*** Comments could not be fetched, so this is NOT the "
                f"whole ticket: {comments_error}. Retry, or read them "
                "with ticket_changelog. ***",
            ]
        )
    elif include_comments:
        response_lines.extend(
            _format_comment_section(comments, omitted, comment_total)
        )
    else:
        response_lines.extend(
            [
                "",
                "## Comments",
                "(not fetched: include_comments=false -- this response "
                "is field values only, not the whole ticket)",
            ]
        )

    # Build structured JSON (use json.dumps with default=str for datetime serialization)
    ticket_json = {
        "id": ticket_id_resp,
        "summary": summary,
        "description": description_output,
        "status": status,
        "owner": owner,
        "reporter": reporter,
        "type": ticket_type,
        "priority": priority,
        "component": component,
        "milestone": milestone,
        "keywords": keywords,
        "cc": cc,
        "resolution": resolution,
        "created": created_str,
        "modified": modified_str,
        "url": url,
        "other_fields": other_fields,
        "_ts": change_token,
        "comments_included": include_comments
        and comments_error is None,
    }

    if comments_error is not None:
        ticket_json["comments_error"] = comments_error
    elif include_comments:
        ticket_json["comments"] = comments
        ticket_json["comment_count"] = comment_total
        ticket_json["comments_shown"] = len(comments)
        ticket_json["comments_truncated"] = bool(omitted)
        if omitted:
            ticket_json["omitted_comment_numbers"] = [
                c["number"] for c in omitted
            ]

    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text", text="\n".join(response_lines)
            )
        ],
        structured_content=ticket_json,
    )


async def _handle_changelog(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ticket_changelog."""
    ticket_id = args.get("ticket_id")
    if not ticket_id:
        return build_error_response(
            "validation_error",
            "ticket_id is required",
            "Provide ticket_id parameter.",
        )

    format_error = reject_removed_conversion_args(args)
    if format_error is not None:
        return format_error

    # Get changelog
    changelog = await run_sync(client.get_ticket_changelog, ticket_id)

    if not changelog:
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=f"No changelog entries for ticket #{ticket_id}",
                )
            ],
            structured_content={
                "changelog": [],
                "ticket_id": ticket_id,
            },
        )

    # Format entries
    # Changelog format: [[timestamp, author, field, oldvalue, newvalue, permanent], ...]
    entries = []
    changelog_json = []
    for entry in changelog:
        timestamp = entry[0]
        author = entry[1]
        field = entry[2]
        oldvalue = entry[3]
        newvalue = entry[4]

        timestamp_str = format_timestamp(timestamp)

        if field == "comment":
            # Comment content is in newvalue, returned as stored (#69)
            # A whitespace-only comment has nothing to show: print it like
            # an empty one, not as a bare "comment: " line (#155).
            if newvalue and not newvalue.isspace():
                comment_text = newvalue
                # Indent multiline comments for readability. Only trailing
                # whitespace goes (rstrip, so a "\n \n" tail too): leading
                # whitespace is TracWiki markup (` * item` is a list item),
                # so stripping it would print something other than what is
                # stored (#69, #155). Lines split on LF or CRLF so a CRLF
                # comment leaves no stray "\r"; not splitlines(), which
                # also splits on \x0b, \x0c, U+2028 and so changes the
                # text. A comment that starts with whitespace takes the
                # block form too, where its own indent stays visible under
                # the 4-space one.
                comment_lines = re.split(
                    r"\r?\n", comment_text.rstrip()
                )
                if len(comment_lines) > 1 or comment_text[0].isspace():
                    indented_comment = "\n    ".join(comment_lines)
                    entries.append(
                        f"- {timestamp_str} by {author}: comment:\n    {indented_comment}"
                    )
                else:
                    entries.append(
                        f"- {timestamp_str} by {author}: comment: {comment_lines[0]}"
                    )
                newvalue_text = comment_text
            else:
                # Trac numbers every change as a comment, also one made
                # without text or edited down to empty; "comment added"
                # made agents look for a comment that ticket_get (rightly)
                # never returns. A reply's "2.5" is comment 5.
                parsed = TracClient.parse_comment_number(oldvalue)
                label = (
                    f"comment {parsed.cnum}" if parsed else "comment"
                )
                entries.append(
                    f"- {timestamp_str} by {author}: {label} has no text"
                )
                # The structured row keeps the stored bytes (#69), so a
                # whitespace-only comment stays "\n" there.
                newvalue_text = newvalue or ""
        else:
            newvalue_text = newvalue
            if oldvalue and newvalue:
                entries.append(
                    f"- {timestamp_str} by {author}: {field} changed from '{oldvalue}' to '{newvalue}'"
                )
            elif newvalue:
                entries.append(
                    f"- {timestamp_str} by {author}: {field} set to '{newvalue}'"
                )
            elif oldvalue:
                entries.append(
                    f"- {timestamp_str} by {author}: {field} removed (was '{oldvalue}')"
                )
            else:
                entries.append(
                    f"- {timestamp_str} by {author}: {field} modified"
                )

        changelog_json.append(
            {
                "timestamp": timestamp_str,
                "author": author,
                "field": field,
                "oldvalue": oldvalue,
                "newvalue": newvalue_text,
            }
        )

    response_text = f"Changelog for ticket #{ticket_id}:\n" + "\n".join(
        entries
    )

    return types.CallToolResult(
        content=[types.TextContent(type="text", text=response_text)],
        structured_content={
            "changelog": changelog_json,
            "ticket_id": ticket_id,
        },
    )


async def _handle_fields(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ticket_fields."""
    # Get field metadata
    fields = await run_sync(client.get_ticket_fields)

    if not fields:
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text", text="No ticket fields found."
                )
            ],
            structured_content={"fields": []},
        )

    # Separate standard and custom fields for text display
    standard_fields = []
    custom_fields = []
    fields_json = []

    for field in fields:
        name = field.get("name", "")
        field_type = field.get("type", "")
        label = field.get("label", "")
        options = field.get("options", [])
        custom = field.get("custom", False)

        # Build JSON object
        field_json = {
            "name": name,
            "type": field_type,
            "label": label,
            "custom": custom,
        }
        if options:
            field_json["options"] = options
        fields_json.append(field_json)

        # Format field entry for text
        if field_type == "select" and options:
            field_str = f"- {name} ({field_type}): {label} [{', '.join(options)}]"
        else:
            field_str = f"- {name} ({field_type}): {label}"

        if custom:
            custom_fields.append(field_str)
        else:
            standard_fields.append(field_str)

    # Build response
    response_lines = [f"Ticket Fields ({len(fields)} total):", ""]

    if standard_fields:
        response_lines.append("Standard Fields:")
        response_lines.extend(standard_fields)
        response_lines.append("")

    if custom_fields:
        response_lines.append("Custom Fields:")
        response_lines.extend(custom_fields)

    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text", text="\n".join(response_lines)
            )
        ],
        structured_content={"fields": fields_json},
    )


async def _handle_actions(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ticket_actions."""
    ticket_id = args.get("ticket_id")

    if not ticket_id:
        raise ValueError("ticket_id is required")

    # Get available actions for ticket
    try:
        actions = await run_sync(client.get_ticket_actions, ticket_id)
    except xmlrpc.client.Fault as e:
        # If getActions is not available, provide helpful error. Only a
        # missing-method fault counts: a resource fault whose text says
        # "not found" (a missing ticket) must propagate (Trac #191).
        if is_missing_method_fault(e, "getActions"):
            return build_error_response(
                "method_not_available",
                "ticket.getActions() not available on this Trac instance",
                "This Trac instance may not support workflow introspection via XML-RPC. Check Trac version and enabled components.",
            )
        raise

    if not actions:
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=f"No available actions for ticket #{ticket_id}.",
                )
            ],
            structured_content={"actions": []},
        )

    # Format actions list
    response_lines = [f"Available actions for ticket #{ticket_id}:", ""]
    actions_json = []

    for action in actions:
        # Action tuple format: [action_name, label, hints, input_fields]
        if isinstance(action, (list, tuple)) and len(action) >= 2:
            action_name = action[0]
            label = action[1]
            hints = action[2] if len(action) > 2 else []
            input_fields = action[3] if len(action) > 3 else []

            # Build JSON object
            action_json: dict[str, Any] = {
                "name": action_name,
                "label": label,
            }
            if hints:
                action_json["hints"] = (
                    hints if isinstance(hints, dict) else {}
                )
            if input_fields:
                action_json["input_fields"] = (
                    input_fields
                    if isinstance(input_fields, list)
                    else []
                )
            actions_json.append(action_json)

            # Format basic action line
            action_line = f"- {action_name}: {label}"

            # Add hints if available (status transitions, etc.)
            if hints and isinstance(hints, list):
                hint_text = ", ".join(str(h) for h in hints)
                action_line += f" ({hint_text})"

            # Add required input fields if any
            if input_fields and isinstance(input_fields, list):
                fields_text = ", ".join(str(f) for f in input_fields)
                action_line += f" [requires: {fields_text}]"

            response_lines.append(action_line)
        else:
            # Fallback for unexpected format
            response_lines.append(f"- {str(action)}")
            actions_json.append({"raw": str(action)})

    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text", text="\n".join(response_lines)
            )
        ],
        structured_content={"actions": actions_json},
    )


# ToolSpec list for registry-based dispatch
TICKET_READ_SPECS: list[ToolSpec] = [
    ToolSpec(
        tool=TICKET_READ_TOOLS[0],
        permissions=frozenset({"TICKET_VIEW"}),
        handler=_handle_search,
    ),
    ToolSpec(
        tool=TICKET_READ_TOOLS[1],
        permissions=frozenset({"TICKET_VIEW"}),
        handler=_handle_get,
    ),
    ToolSpec(
        tool=TICKET_READ_TOOLS[2],
        permissions=frozenset({"TICKET_VIEW"}),
        handler=_handle_changelog,
    ),
    ToolSpec(
        tool=TICKET_READ_TOOLS[3],
        permissions=frozenset({"TICKET_VIEW"}),
        handler=_handle_fields,
    ),
    ToolSpec(
        tool=TICKET_READ_TOOLS[4],
        permissions=frozenset({"TICKET_VIEW"}),
        handler=_handle_actions,
    ),
]
