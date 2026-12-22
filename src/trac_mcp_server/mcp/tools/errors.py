"""Error response builders and shared utilities for MCP tool handlers.

This module provides structured error responses with corrective actions
to help AI agents recover from errors without human intervention, plus
shared formatting utilities used across tool modules.
"""

import xmlrpc.client
from datetime import datetime, timezone
from typing import Any

import mcp.types as types

from ...core.faults import classify_fault

# Corrective action for an ``instances.IdentityRequiredError`` (Trac
# /trac_mcp_server #268): the request got past transport auth without
# ever being marked as authenticated. Shared by every site that catches it.
IDENTITY_REQUIRED_ACTION = (
    "Send 'Authorization: Bearer <token>' with a token this server "
    "accepts; the request is not served without one."
)


def build_error_response(
    error_type: str, message: str, corrective_action: str
) -> types.CallToolResult:
    """Build a structured error response with corrective action.

    Args:
        error_type: Error category (not_found, permission_denied, version_conflict, validation_error, server_error)
        message: Human-readable error description
        corrective_action: Specific action the agent can take to resolve the error

    Returns:
        CallToolResult with isError=True

    Examples:
        >>> build_error_response("not_found", "Ticket #123 not found", "Use ticket_search to verify ticket exists.")
        CallToolResult(content=[TextContent(...)], isError=True)
    """
    error_text = f"Error ({error_type}): {message}\n\nAction: {corrective_action}"

    return types.CallToolResult(
        content=[types.TextContent(type="text", text=error_text)],
        is_error=True,
    )


# ---------------------------------------------------------------------------
# Shared formatting utilities
# ---------------------------------------------------------------------------


def compact_time(value: Any) -> str:
    """A date value as the compact ``YYYYMMDDTHH:MM:SS`` text XML-RPC
    carries, which is what a decoded ``dateTime.iso8601`` read as before
    the client decoded it to a ``datetime`` (Trac /trac_mcp_server #270).

    For tools that show a raw wire time: a ``datetime`` (naive, holding
    UTC) gives the same text as the string it replaced; anything else is
    ``str(value)``, as it always was.
    """
    if isinstance(value, datetime):
        return xmlrpc.client.DateTime(value).value
    return str(value)


def format_timestamp(timestamp: Any) -> str:
    """Format timestamp for display.

    Handles datetime objects, Unix timestamps (int/float), and
    xmlrpc.client.DateTime objects. A naive ``datetime`` or ``DateTime``
    holds UTC (that is what the client's decoder returns for a
    ``dateTime.iso8601``) and is shown as it is, never shifted by the
    host's zone; an int or float is converted from a UTC epoch.

    Args:
        timestamp: datetime, int/float Unix timestamp, or other value

    Returns:
        Formatted date string (YYYY-MM-DD HH:MM)
    """
    match timestamp:
        case datetime() as dt:
            return dt.strftime("%Y-%m-%d %H:%M")
        case xmlrpc.client.DateTime() as dt_val:
            # Wraps an iso-like string with no attached tz, in UTC; fall
            # back to string form if it does not parse.
            try:
                dt = datetime(*dt_val.timetuple()[:6])
                return dt.strftime("%Y-%m-%d %H:%M")
            except (ValueError, OverflowError):
                return str(timestamp)
        case int() | float() as ts:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M")
        case str() as s if s:
            # Trac's XmlRpcPlugin returns iso8601 strings like
            # "20260406T00:03:15" (compact form, no separators, no tz).
            # Parse what we recognize; fall back to passthrough for
            # anything else so we never raise on display formatting.
            for fmt in (
                "%Y%m%dT%H:%M:%S",
                "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M",
            ):
                try:
                    dt = datetime.strptime(s, fmt)
                    return dt.strftime("%Y-%m-%d %H:%M")
                except ValueError:
                    continue
            return s
        case _:
            return str(timestamp)


# ---------------------------------------------------------------------------
# Domain-specific corrective action messages
# ---------------------------------------------------------------------------

_DOMAIN_MESSAGES: dict[str, dict[str, str]] = {
    "ticket": {
        "not_found": "Use ticket_search to verify ticket exists.",
        "permission": "Try adding a comment instead, or contact ticket owner.",
        "version": "Fetch current version with ticket_get(ticket_id=N), then retry update.",
        "server": "Contact Trac administrator or retry later.",
    },
    "wiki": {
        "not_found": "Use wiki_search to find available pages.",
        "not_found_named": "Use wiki_search to find pages similar to '{entity_name}'.",
        "permission": "Contact Trac administrator for write access to wiki pages.",
        "version": "Fetch current version with wiki_get(page_name='{entity_name}'), then retry update.",
        "server": "Contact Trac administrator or retry later.",
    },
    "milestone": {
        "not_found": "Use milestone_list to verify milestone exists.",
        "permission": "Contact Trac administrator for TICKET_ADMIN permission.",
        "already_exists": "Use milestone_update to modify existing milestone, or choose different name.",
        "server": "Contact Trac administrator or retry later.",
    },
}


def translate_xmlrpc_error(
    error: xmlrpc.client.Fault,
    domain: str,
    entity_name: str | None = None,
) -> types.CallToolResult:
    """Translate XML-RPC fault to structured error response.

    Provides domain-specific corrective action messages for ticket,
    wiki, and milestone operations. The fault is classified by
    :func:`classify_fault`: codes first (409 version conflict from
    wiki.putPageIfVersion, 404 not found, 403 permission), so a fault's
    text, which may carry a page or milestone name, never overrides its
    code; then its text with quoted names removed, because a quoted name
    is not evidence (Trac #188). Text is matched for not found,
    permission and milestone already-exists, never for version
    conflicts.

    Args:
        error: XML-RPC fault exception
        domain: Operation domain ("ticket", "wiki", "milestone")
        entity_name: Optional entity name for contextual suggestions
            (e.g., page name for wiki, milestone name)

    Returns:
        CallToolResult with isError=True and corrective action
    """
    msgs = _DOMAIN_MESSAGES.get(domain, _DOMAIN_MESSAGES["ticket"])

    def version_conflict() -> types.CallToolResult:
        action = msgs.get("version", msgs["server"])
        if entity_name:
            action = action.format(entity_name=entity_name)
        return build_error_response(
            "version_conflict", error.faultString, action
        )

    def not_found() -> types.CallToolResult:
        if entity_name and "not_found_named" in msgs:
            action = msgs["not_found_named"].format(
                entity_name=entity_name
            )
        elif entity_name and domain == "wiki":
            action = msgs.get(
                "not_found_named", msgs["not_found"]
            ).format(entity_name=entity_name)
        else:
            action = msgs["not_found"]
        return build_error_response(
            "not_found", error.faultString, action
        )

    def permission_denied() -> types.CallToolResult:
        perm_msg = error.faultString
        if domain == "milestone":
            perm_msg = f"{error.faultString} (requires TICKET_ADMIN for create/update/delete)"
        return build_error_response(
            "permission_denied", perm_msg, msgs["permission"]
        )

    match classify_fault(error, domain):
        case "version_conflict":
            return version_conflict()
        case "not_found":
            return not_found()
        case "permission_denied":
            return permission_denied()
        case "already_exists":
            return build_error_response(
                "already_exists",
                error.faultString,
                msgs["already_exists"],
            )
        case _:
            return build_error_response(
                "server_error", error.faultString, msgs["server"]
            )
