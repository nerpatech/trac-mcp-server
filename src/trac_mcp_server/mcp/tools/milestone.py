"""Milestone tool handlers for MCP server.

This module implements all milestone-related MCP tools: list, get, create, update, and delete.
All tools use async handlers with run_sync() to bridge synchronous TracClient calls, handle
date conversions, and provide structured error responses.
"""

import time
import xmlrpc.client
from datetime import datetime, timezone
from typing import Any

import mcp.types as types

from ...core.async_utils import run_sync
from ...core.client import TracClient
from .errors import build_error_response
from .registry import ToolSpec
from .source_format import reject_removed_conversion_args
from .write_gate import TARGET_CAP_SCHEMA, gate_or_refuse

#: No render-check tool covers a milestone: `wiki_render_check` and
#: `ticket_render_check` each fetch their own realm's page, and there is
#: no `milestone_render_check`. Saying so beats naming a tool that
#: cannot see this content -- ticket #87.
_NO_RECHECK_TOOL = None

# Tool definitions for list_tools()
MILESTONE_TOOLS = [
    types.Tool(
        name="milestone_list",
        description=(
            "List milestone names (e.g., ['v1.0', 'v2.0', 'Future']). "
            "Optionally only names starting with a prefix, and with "
            "details=true or status=open/completed also the due and "
            "completion date of each listed milestone, read in one "
            "batch instead of one milestone_get per milestone. "
            "Requires MILESTONE_VIEW permission."
        ),
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "prefix": {
                    "type": "string",
                    "description": "Only milestones whose name starts with this text (case-sensitive), e.g. 'v2.' or 'Release_7'",
                },
                "details": {
                    "type": "boolean",
                    "description": "Also return the due and completion date of each listed milestone (default: false)",
                    "default": False,
                },
                "status": {
                    "type": "string",
                    "enum": ["all", "open", "completed"],
                    "description": "Only milestones without a completion date (open) or with one (completed). Implies details=true. Default: all",
                    "default": "all",
                },
            },
            "required": [],
        },
    ),
    types.Tool(
        name="milestone_get",
        description="Get milestone details by name. Returns name, due date, completion date, and description as stored: TracWiki, byte-for-byte. Requires MILESTONE_VIEW permission.",
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Milestone name (required)",
                },
            },
            "required": ["name"],
        },
    ),
    types.Tool(
        name="milestone_create",
        description="Create a new milestone. Requires TICKET_ADMIN permission. Attributes: due (ISO 8601 date), completed (ISO 8601 date or 0), description (string).",
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Milestone name (required)",
                },
                "attributes": {
                    "type": "object",
                    "description": "Milestone attributes",
                    "properties": {
                        "due": {
                            "type": "string",
                            "description": "Due date in ISO 8601 format (e.g., '2026-12-31T23:59:59')",
                        },
                        "completed": {
                            "description": "Completion date in ISO 8601 format or 0 for not completed"
                        },
                        "description": {
                            "type": "string",
                            "description": "Milestone description",
                        },
                    },
                },
                "target_cap": TARGET_CAP_SCHEMA,
            },
            "required": ["name"],
        },
    ),
    types.Tool(
        name="milestone_update",
        description="Update an existing milestone. Requires TICKET_ADMIN permission. Attributes: due (ISO 8601 date), completed (ISO 8601 date or 0), description (string).",
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Milestone name (required)",
                },
                "attributes": {
                    "type": "object",
                    "description": "Milestone attributes to update",
                    "properties": {
                        "due": {
                            "type": "string",
                            "description": "Due date in ISO 8601 format (e.g., '2026-12-31T23:59:59')",
                        },
                        "completed": {
                            "description": "Completion date in ISO 8601 format or 0 for not completed"
                        },
                        "description": {
                            "type": "string",
                            "description": "Milestone description",
                        },
                    },
                },
                "target_cap": TARGET_CAP_SCHEMA,
            },
            "required": ["name", "attributes"],
        },
    ),
    types.Tool(
        name="milestone_delete",
        description="Delete a milestone by name. Requires TICKET_ADMIN permission. Warning: This cannot be undone.",
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Milestone name (required)",
                }
            },
            "required": ["name"],
        },
    ),
]


async def _handle_list(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle milestone_list."""
    prefix = args.get("prefix") or ""
    status = args.get("status") or "all"
    if status not in ("all", "open", "completed"):
        return build_error_response(
            "validation_error",
            f"status must be all, open or completed, not {status!r}",
            "Use status=all, status=open or status=completed.",
        )
    details = bool(args.get("details")) or status != "all"

    milestones = await run_sync(client.get_all_milestones)
    if prefix:
        milestones = [m for m in milestones if m.startswith(prefix)]

    if not milestones and not details:
        text = (
            f"No milestones found starting with {prefix!r}."
            if prefix
            else "No milestones found."
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structured_content={"milestones": []},
        )

    if not details:
        # Return newline-separated milestone names
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text", text="\n".join(milestones)
                )
            ],
            structured_content={"milestones": milestones},
        )

    loaded = (
        await run_sync(client.get_milestones, milestones)
        if milestones
        else {}
    )
    rows: list[dict[str, Any]] = []
    failed: list[str] = []
    # (name, line) in name order; a failed milestone keeps its place
    # only under status=all, where nothing needs its dates to classify it.
    listed: list[tuple[str, str]] = []
    for name in milestones:
        data = loaded.get(name)
        if not isinstance(data, dict):
            failed.append(name)
            if status == "all":
                listed.append((name, f"{name} | (failed to load)"))
            continue
        # Open vs completed is decided on the raw value: a formatted
        # empty string is not "(Not set)" but is not a date either.
        is_open = data.get("completed") in _UNSET_RAW
        if status == "open" and not is_open:
            continue
        if status == "completed" and is_open:
            continue
        due = (
            None
            if data.get("due") in _UNSET_RAW
            else _format_date(data.get("due"))
        )
        completed = (
            None if is_open else _format_date(data.get("completed"))
        )
        row = {"name": name, "due": due, "completed": completed}
        rows.append(row)
        listed.append(
            (
                name,
                f"{name} | due: {due or _NOT_SET}"
                f" | completed: {completed or _NOT_SET}",
            )
        )

    lines = [line for _, line in listed]
    header = f"{len(listed)} milestone(s)"
    if status != "all":
        header += f" ({status})"
    if prefix:
        header += f" starting with {prefix!r}"
    text = (
        header + ":" + ("\n" + "\n".join(lines) if lines else " none")
    )
    if failed:
        if status == "all":
            consequence = (
                "They are listed above without dates; use "
                "milestone_get for them."
            )
        else:
            consequence = "They are not counted above; use milestone_get for them."
        text += (
            f"\n\nWarning: failed to load {len(failed)} milestone(s): "
            f"{', '.join(failed)}. {consequence}"
        )

    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content={
            "milestones": [name for name, _ in listed],
            "details": rows,
            "failed": failed,
        },
    )


async def _handle_get(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle milestone_get."""
    name = args.get("name")
    if not name:
        return build_error_response(
            "validation_error",
            "name is required",
            "Provide name parameter.",
        )

    format_error = reject_removed_conversion_args(args)
    if format_error is not None:
        return format_error

    # Get milestone data
    milestone_data = await run_sync(client.get_milestone, name)

    # Extract fields
    milestone_name = milestone_data.get("name", name)
    due = milestone_data.get("due", 0)
    completed = milestone_data.get("completed", 0)
    description = milestone_data.get("description") or ""

    # Returned as stored, matching milestone_create/update, which have
    # always written verbatim -- that asymmetry was ticket #66.
    description_output = (
        description if description else "(No description)"
    )

    # Format dates
    due_str = _format_date(due)
    completed_str = _format_date(completed)

    # Build response
    response_lines = [
        f"Milestone: {milestone_name}",
        f"Due: {due_str}",
        f"Completed: {completed_str}",
        "",
        "## Description",
        description_output,
    ]

    # Build structured JSON
    milestone_json = {
        "name": milestone_name,
        "due": None if due in _UNSET_RAW else due_str,
        "completed": None if completed in _UNSET_RAW else completed_str,
        "description": description_output,
    }

    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text", text="\n".join(response_lines)
            )
        ],
        structured_content=milestone_json,
    )


async def _handle_create(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle milestone_create."""
    name = args.get("name")
    if not name:
        return build_error_response(
            "validation_error",
            "name is required",
            "Provide name parameter.",
        )

    raw_attributes = args.get("attributes", {})

    # Gated on the description as SUBMITTED, before date conversion:
    # only `due` and `completed` are rewritten there, and the gate wants
    # the bytes Trac will store (ticket #87).
    refusal, gate_lines = await gate_or_refuse(
        client,
        {"description": raw_attributes.get("description")},
        args,
        recheck_with=_NO_RECHECK_TOOL,
    )
    if refusal is not None:
        return refusal

    # Build attributes with date conversion
    attributes = _convert_milestone_attributes(raw_attributes)

    # Create milestone
    await run_sync(client.create_milestone, name, attributes)

    response_lines = [f"Created milestone: {name}"]
    response_lines.extend(gate_lines)

    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text", text="\n".join(response_lines)
            )
        ]
    )


async def _handle_update(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle milestone_update."""
    name = args.get("name")
    if not name:
        return build_error_response(
            "validation_error",
            "name is required",
            "Provide name parameter.",
        )

    attributes = args.get("attributes")
    if not attributes:
        return build_error_response(
            "validation_error",
            "attributes is required",
            "Provide attributes parameter with fields to update.",
        )

    # As submitted, for the reason given in _handle_create.
    refusal, gate_lines = await gate_or_refuse(
        client,
        {"description": attributes.get("description")},
        args,
        recheck_with=_NO_RECHECK_TOOL,
    )
    if refusal is not None:
        return refusal

    # Convert date strings to DateTime
    attributes = _convert_milestone_attributes(attributes)

    # Update milestone
    await run_sync(client.update_milestone, name, attributes)

    # Build summary of changes
    changes = list(attributes.keys())
    change_summary = (
        f"updated {len(changes)} field(s): {', '.join(changes)}"
    )

    response_lines = [f"Updated milestone '{name}' ({change_summary})"]
    response_lines.extend(gate_lines)

    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text", text="\n".join(response_lines)
            )
        ]
    )


async def _handle_delete(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle milestone_delete."""
    name = args.get("name")
    if not name:
        return build_error_response(
            "validation_error",
            "name is required",
            "Provide name parameter.",
        )

    # Delete milestone
    await run_sync(client.delete_milestone, name)

    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text", text=f"Deleted milestone: {name}"
            )
        ]
    )


def _convert_milestone_attributes(attributes: dict) -> dict:
    """Convert milestone attributes with ISO 8601 date strings to xmlrpc.client.DateTime.

    Args:
        attributes: Dict with optional keys: due, completed, description

    Returns:
        Dict with DateTime objects for due/completed dates
    """
    converted = attributes.copy()

    # Convert due date if present
    if "due" in converted:
        if converted["due"] == 0 or converted["due"] == "0":
            converted["due"] = 0  # No due date
        elif converted["due"]:
            converted["due"] = _parse_date(converted["due"])

    # Convert completed date if present
    if "completed" in converted:
        if converted["completed"] == 0 or converted["completed"] == "0":
            converted["completed"] = 0  # Not completed
        elif converted["completed"]:
            converted["completed"] = _parse_date(converted["completed"])

    return converted


def _parse_date(date_str: str) -> xmlrpc.client.DateTime:
    """Parse ISO 8601 date string to xmlrpc.client.DateTime.

    Args:
        date_str: Date string in ISO 8601 format. Accepts:
            - "YYYY-MM-DDTHH:MM:SS" (full datetime)
            - "YYYY-MM-DD" (date only, defaults to 00:00:00)

    Returns:
        xmlrpc.client.DateTime object

    Raises:
        ValueError: If date string format is invalid
    """
    # Try supported formats in order of specificity
    for fmt in ["%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"]:
        try:
            parsed = time.strptime(date_str, fmt)
            return xmlrpc.client.DateTime(parsed)
        except ValueError:
            continue

    raise ValueError(
        f"Invalid date format '{date_str}'. Expected YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS"
    )


# What _format_date returns for a date that is not set.
_NOT_SET = "(Not set)"


def _iso(dt: datetime) -> str:
    """``YYYY-MM-DDTHH:MM:SS``, the form milestone_create/update take.
    Spelled out: ``strftime("%Y")`` does not zero-pad a year below 1000
    on glibc."""
    return (
        f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
        f"T{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}"
    )


# Raw `due` / `completed` values Trac uses for "no date".
_UNSET_RAW = (0, None, "")


def _format_date(date_value: Any) -> str:
    """Format date value for display.

    A set date is ``YYYY-MM-DDTHH:MM:SS``, the form ``milestone_create``
    and ``milestone_update`` accept, so a value read here can be written
    back. Every input is read as UTC: a decoded ``dateTime.iso8601`` is
    a naive ``datetime`` holding UTC, and an int or float is a UTC epoch
    (not the host's local time, Trac /trac_mcp_server #270).

    Args:
        date_value: datetime, DateTime object, timestamp, compact wire
            string, or 0 for not set

    Returns:
        Formatted date string or "(Not set)"
    """
    match date_value:
        case 0 | None | "":
            return _NOT_SET
        case xmlrpc.client.DateTime() as dt_val:
            try:
                dt = datetime(*dt_val.timetuple()[:6])
            except ValueError:
                return dt_val.value
            return _iso(dt)
        case int() | float() as ts:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            return _iso(dt)
        case datetime() as dt:
            return _iso(dt)
        case str() as s:
            try:
                return _iso(datetime.strptime(s, "%Y%m%dT%H:%M:%S"))
            except ValueError:
                return s
        case _:
            return str(date_value)


# ToolSpec list for registry-based dispatch
MILESTONE_SPECS: list[ToolSpec] = [
    ToolSpec(
        tool=MILESTONE_TOOLS[0],
        permissions=frozenset({"MILESTONE_VIEW"}),
        handler=_handle_list,
    ),
    ToolSpec(
        tool=MILESTONE_TOOLS[1],
        permissions=frozenset({"MILESTONE_VIEW"}),
        handler=_handle_get,
    ),
    ToolSpec(
        tool=MILESTONE_TOOLS[2],
        permissions=frozenset({"MILESTONE_CREATE"}),
        handler=_handle_create,
    ),
    ToolSpec(
        tool=MILESTONE_TOOLS[3],
        permissions=frozenset({"MILESTONE_MODIFY"}),
        handler=_handle_update,
    ),
    ToolSpec(
        tool=MILESTONE_TOOLS[4],
        permissions=frozenset({"MILESTONE_DELETE"}),
        handler=_handle_delete,
    ),
]
