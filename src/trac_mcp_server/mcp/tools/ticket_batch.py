"""Batch ticket tool handlers for MCP server.

This module implements batch ticket operations: batch create, batch update,
and batch delete. All operations use best-effort processing -- every item
is attempted, and per-item success/failure is reported in the response.
Parallelism is bounded by the existing gather_limited/run_sync_limited
infrastructure.
"""

import logging
from typing import Any

import mcp.types as types

from ...core.async_utils import gather_limited, run_sync_limited
from ...core.client import TracClient, WriteOutcomeUnknown
from .constants import DEFAULT_TICKET_TYPE
from .errors import build_error_response
from .preconditions import check_base_ts
from .registry import ToolSpec
from .source_format import reject_removed_conversion_args
from .ticket_write import apply_workflow_fields, workflow_field_refusal
from .write_gate import TARGET_CAP_SCHEMA, gate_item, gate_off_lines

logger = logging.getLogger(__name__)


# Tool definitions for list_tools()
TICKET_BATCH_TOOLS = [
    types.Tool(
        name="ticket_batch_create",
        description="Create multiple tickets in a single batch operation. Best-effort: all items attempted, per-item results reported. Concurrent calls to Trac are bounded by TRAC_MAX_PARALLEL_REQUESTS. Descriptions are TracWiki and are stored byte-for-byte.",
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "tickets": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "summary": {"type": "string"},
                            "description": {"type": "string"},
                            "ticket_type": {"type": "string"},
                            "priority": {"type": "string"},
                            "component": {"type": "string"},
                            "milestone": {"type": "string"},
                            "owner": {"type": "string"},
                            "keywords": {"type": "string"},
                            "cc": {"type": "string"},
                        },
                        "required": ["summary", "description"],
                    },
                    "description": "List of ticket objects to create",
                },
                "target_cap": TARGET_CAP_SCHEMA,
            },
            "required": ["tickets"],
        },
    ),
    types.Tool(
        name="ticket_batch_delete",
        description="Delete multiple tickets in a single batch operation. Each item carries the ticket_id and its base_ts: ticket_get's _ts for that ticket_id on this instance. An item whose base_ts does not match the ticket's current _ts, or which lacks base_ts, is refused and NOT deleted, while the other items are still attempted. Best-effort: all items attempted, per-item results reported. Requires TICKET_ADMIN permission.",
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "tickets": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "ticket_id": {
                                "type": "integer",
                                "minimum": 1,
                                "description": "Ticket number to delete",
                            },
                            "base_ts": {
                                "type": "string",
                                "description": "ticket_get's _ts for this ticket_id on this instance",
                            },
                        },
                        "required": ["ticket_id", "base_ts"],
                        "additionalProperties": False,
                    },
                    "description": "Tickets to delete, each with the base_ts read for it",
                }
            },
            "required": ["tickets"],
        },
    ),
    types.Tool(
        name="ticket_batch_update",
        description="Update multiple tickets in a single batch operation. Best-effort: all items attempted, per-item results reported. Items for the same ticket are applied one after another in the order given. Comments are TracWiki and are stored byte-for-byte. A status change needs `action` per item, like ticket_update (e.g. action='resolve' with resolution='fixed', or action='reopen'): an item with a status, a non-empty resolution or action_* keys but no action is refused, and nothing is written for it (resolution=\"\" alone is allowed and clears a stale resolution).",
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "updates": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "ticket_id": {
                                "type": "integer",
                                "minimum": 1,
                            },
                            "comment": {"type": "string"},
                            "status": {
                                "type": "string",
                                "description": "New status. Refused without `action`: Trac's workflow drops a direct status write, so transition with `action` instead (e.g. action='accept').",
                            },
                            "action": {
                                "type": "string",
                                "description": "Trac workflow action to perform (e.g. 'accept', 'resolve', 'reopen', 'reassign'), as in ticket_update. Action-specific input fields are passed via 'action_<action>_<action>_<field>' keys; an empty action counts as none.",
                            },
                            "resolution": {
                                "type": "string",
                                "description": "Resolution; a non-empty value requires an action that takes one (e.g. action='resolve') and is remapped onto the action's resolution field; refused for an action that takes none (e.g. 'accept'). resolution=\"\" alone clears a stale resolution.",
                            },
                            "priority": {"type": "string"},
                            "component": {"type": "string"},
                            "milestone": {"type": "string"},
                            "owner": {"type": "string"},
                            "keywords": {"type": "string"},
                            "cc": {"type": "string"},
                        },
                        # Same dynamic action-input keys ticket_update
                        # declares (ticket #99): the field name depends on
                        # the chosen action, so it cannot be a static
                        # property.
                        "patternProperties": {
                            r"^action_[A-Za-z0-9_]+$": {
                                "type": "string",
                                "description": "Action-specific input field, named action_<action>_<action>_<field> per the `action` property's own description.",
                            },
                        },
                        "required": ["ticket_id"],
                    },
                    "description": "List of update objects with ticket_id and fields to change",
                },
                "target_cap": TARGET_CAP_SCHEMA,
            },
            "required": ["updates"],
        },
    ),
]


async def _handle_batch_create(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ticket_batch_create."""
    tickets = args.get("tickets")
    if not tickets:
        return build_error_response(
            "validation_error",
            "tickets list is required and cannot be empty",
            "Provide a non-empty tickets array.",
        )

    max_size = client.config.max_batch_size
    if len(tickets) > max_size:
        return build_error_response(
            "validation_error",
            f"Batch size {len(tickets)} exceeds maximum {max_size}. Split into smaller batches.",
            "Reduce the number of tickets per request.",
        )

    format_error = reject_removed_conversion_args(args)
    if format_error is not None:
        return format_error

    async def _create_one(
        index: int, ticket_data: dict
    ) -> dict[str, Any]:
        summary = ticket_data.get("summary")
        description = ticket_data.get("description")

        if not summary:
            return {
                "index": index,
                "summary": "",
                "error": "summary is required",
            }
        if not description:
            return {
                "index": index,
                "summary": summary,
                "error": "description is required",
            }

        # The link gate (ticket #64), PER ITEM rather than per call.
        # A refused item is reported as that item's error and the rest
        # are still written -- these tools already report per-item
        # failures, and a batch is not all-or-nothing today. Making one
        # broken link refuse nineteen good tickets would be a new
        # behaviour smuggled in under a link check.
        #
        # Through gate_item, as the single tools go through
        # gate_or_refuse (ticket #271), so a written item keeps the
        # UNCHECKED note and advisory findings the gate produced.
        gated = await gate_item(
            client,
            {"description": description},
            args,
            recheck_with="ticket_render_check",
            new_ticket=True,
            runner=run_sync_limited,
        )
        if gated.refused:
            return {
                "index": index,
                "summary": summary,
                "error": gated.refusal_text,
            }

        try:
            # Stored as written -- no conversion step (#69).
            description_tracwiki = description
            ticket_type = ticket_data.get(
                "ticket_type", DEFAULT_TICKET_TYPE
            )
            attributes: dict[str, Any] = {}

            for field in (
                "priority",
                "component",
                "milestone",
                "owner",
                "cc",
                "keywords",
            ):
                if field in ticket_data:
                    attributes[field] = ticket_data[field]

            ticket_id = await run_sync_limited(
                client.create_ticket,
                summary,
                description_tracwiki,
                ticket_type,
                attributes,
            )
            return {
                "id": ticket_id,
                "summary": summary,
                "notes": gated.lines,
            }
        except WriteOutcomeUnknown as e:
            return {
                "index": index,
                "summary": ticket_data.get("summary", ""),
                "error": _outcome_unknown_text(e),
            }
        except Exception as e:
            return {
                "index": index,
                "summary": ticket_data.get("summary", ""),
                "error": str(e),
            }

    results = await gather_limited(
        [_create_one(i, t) for i, t in enumerate(tickets)]
    )

    written = [r for r in results if "id" in r]
    failed = [r for r in results if "error" in r]
    total = len(tickets)

    # `notes` is internal: it becomes `item_notes`, and `created` keeps
    # the shape it always had.
    created = [
        {k: v for k, v in r.items() if k != "notes"} for r in written
    ]
    item_notes = [
        {"id": r["id"], "notes": r["notes"]}
        for r in written
        if r["notes"]
    ]

    # Build text response
    lines = [
        f"Batch create: {len(created)}/{total} succeeded, {len(failed)} failed."
    ]
    if created:
        lines.append("")
        lines.append("Created:")
        for item, entry in zip(created, written, strict=True):
            lines.append(f"  - #{item['id']}: {item['summary']}")
            for note in entry["notes"]:
                lines.append(f"    {note}")
    if failed:
        lines.append("")
        lines.append("Failed:")
        for item in failed:
            lines.append(
                f"  - [index {item.get('index', '?')}] {item.get('summary', '')}: {item['error']}"
            )
    # Ticket #153: once per call, not per item -- it is the daemon's
    # state, and the per-item checks never reach gate_or_refuse.
    off = gate_off_lines(client)
    if off:
        lines.extend(["", *off])

    return types.CallToolResult(
        content=[types.TextContent(type="text", text="\n".join(lines))],
        structured_content={
            "created": created,
            "failed": failed,
            "total": total,
            "succeeded": len(created),
            "failed_count": len(failed),
            # Claude Code shows structuredContent in preference to the
            # text block, so the note rides here too.
            "gate_notes": off,
            # Ticket #271: per written item, the gate's UNCHECKED note
            # and advisory findings. Always present.
            "item_notes": item_notes,
        },
    )


def _outcome_unknown_text(err: WriteOutcomeUnknown) -> str:
    """An item's error for a write that got no answer (Trac
    /trac_mcp_server #360)."""
    return f"write_outcome_unknown: {err} {err.check}"


def _refusal_text(result: types.CallToolResult) -> str:
    """One-line message from a refusal built by build_error_response."""
    text = "".join(
        c.text
        for c in result.content
        if isinstance(c, types.TextContent)
    )
    if text.startswith("Error ("):
        text = text.split("): ", 1)[-1]
    return text.replace("\n\nAction: ", " Action: ")


async def _handle_batch_delete(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ticket_batch_delete."""
    tickets = args.get("tickets")
    if not tickets:
        return build_error_response(
            "validation_error",
            "tickets list is required and cannot be empty",
            "Provide a non-empty tickets array of "
            "{ticket_id, base_ts} objects.",
        )

    max_size = client.config.max_batch_size
    if len(tickets) > max_size:
        return build_error_response(
            "validation_error",
            f"Batch size {len(tickets)} exceeds maximum {max_size}. Split into smaller batches.",
            "Reduce the number of tickets per request.",
        )

    async def _delete_one(item: Any) -> dict[str, Any]:
        tid = item.get("ticket_id") if isinstance(item, dict) else None
        base_ts = (
            item.get("base_ts") if isinstance(item, dict) else None
        )
        if tid is None:
            return {
                "id": None,
                "error": "each item must be an object with ticket_id "
                "and base_ts",
            }
        if base_ts is None:
            return {
                "id": tid,
                "error": f"base_ts is required (ticket_get's _ts for "
                f"ticket #{tid} on this instance) -- ticket #{tid} was "
                f"NOT deleted",
            }
        try:
            # Ticket #315: same precondition as ticket_delete (#291).
            conflict = await check_base_ts(
                client,
                tid,
                base_ts,
                not_done=f"ticket #{tid} was NOT deleted",
            )
            if conflict is not None:
                return {"id": tid, "error": _refusal_text(conflict)}
            await run_sync_limited(client.delete_ticket, tid)
            return {"id": tid}
        except WriteOutcomeUnknown as e:
            return {"id": tid, "error": _outcome_unknown_text(e)}
        except Exception as e:
            return {"id": tid, "error": str(e)}

    results = await gather_limited([_delete_one(t) for t in tickets])

    deleted = [r for r in results if "error" not in r]
    failed = [r for r in results if "error" in r]
    total = len(tickets)

    # Build text response
    lines = [
        f"Batch delete: {len(deleted)}/{total} succeeded, {len(failed)} failed."
    ]
    if deleted:
        lines.append("")
        lines.append("Deleted:")
        for item in deleted:
            lines.append(f"  - #{item['id']}")
    if failed:
        lines.append("")
        lines.append("Failed:")
        for item in failed:
            lines.append(f"  - #{item['id']}: {item['error']}")

    return types.CallToolResult(
        content=[types.TextContent(type="text", text="\n".join(lines))],
        structured_content={
            "deleted": [r["id"] for r in deleted],
            "failed": failed,
            "total": total,
            "succeeded": len(deleted),
            "failed_count": len(failed),
        },
    )


async def _handle_batch_update(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ticket_batch_update."""
    updates = args.get("updates")
    if not updates:
        return build_error_response(
            "validation_error",
            "updates list is required and cannot be empty",
            "Provide a non-empty updates array.",
        )

    max_size = client.config.max_batch_size
    if len(updates) > max_size:
        return build_error_response(
            "validation_error",
            f"Batch size {len(updates)} exceeds maximum {max_size}. Split into smaller batches.",
            "Reduce the number of updates per request.",
        )

    format_error = reject_removed_conversion_args(args)
    if format_error is not None:
        return format_error

    async def _update_one(update_data: dict) -> dict[str, Any]:
        ticket_id = update_data.get("ticket_id")
        if not ticket_id:
            return {
                "id": update_data.get("ticket_id", 0),
                "error": "ticket_id is required",
            }

        # A status or resolution without an action is refused for this
        # item alone, before the gate's network work and before any
        # write (#261) -- the same text ticket_update returns.
        refusal_text = workflow_field_refusal(update_data)
        if refusal_text is not None:
            return {"id": ticket_id, "error": refusal_text}

        # Per item, for the reason spelled out in _create_one.
        # The comment numbers (#105) and this ticket's attachments
        # (#113) are fetched by gate_item, only when the comment
        # mentions one (ticket #271).
        gated = await gate_item(
            client,
            {"comment": update_data.get("comment", "")},
            args,
            recheck_with="ticket_render_check",
            ticket_id=ticket_id,
            runner=run_sync_limited,
        )
        if gated.refused:
            return {"id": ticket_id, "error": gated.refusal_text}

        try:
            # Stored as written -- no conversion step (#69).
            comment = update_data.get("comment", "")

            attributes: dict[str, Any] = {}
            for field in (
                "status",
                "resolution",
                "priority",
                "component",
                "milestone",
                "owner",
                "cc",
                "keywords",
            ):
                if field in update_data:
                    attributes[field] = update_data[field]

            # `action` and action_* keys, plus the bare-resolution
            # remap -- the helper ticket_update uses.
            workflow_outcome = await apply_workflow_fields(
                client,
                ticket_id,
                update_data,
                attributes,
                runner=run_sync_limited,
            )
            if workflow_outcome.refusal is not None:
                return {
                    "id": ticket_id,
                    "error": workflow_outcome.refusal,
                }
            warning = workflow_outcome.warning

            await run_sync_limited(
                client.update_ticket, ticket_id, comment, attributes
            )
            if warning:
                return {
                    "id": ticket_id,
                    "warning": warning,
                    "notes": gated.lines,
                }
            return {"id": ticket_id, "notes": gated.lines}
        except WriteOutcomeUnknown as e:
            return {"id": ticket_id, "error": _outcome_unknown_text(e)}
        except Exception as e:
            return {
                "id": update_data.get("ticket_id", 0),
                "error": str(e),
            }

    # Items for one ticket run one after another in the order given;
    # different tickets run in parallel. Two concurrent writes to a
    # ticket read the same `_ts`, and Trac refuses the second as a
    # mid-air collision (Trac #308). An item without a ticket_id writes
    # nothing and is its own group.
    groups: dict[Any, list[int]] = {}
    for index, update in enumerate(updates):
        key = update.get("ticket_id") or ("no id", index)
        groups.setdefault(key, []).append(index)

    results: list[dict[str, Any]] = [{}] * len(updates)

    async def _update_group(indices: list[int]) -> None:
        # Every item is attempted: _update_one can raise out of the
        # gate, so the first such error waits until the group is done.
        first_error: Exception | None = None
        for index in indices:
            try:
                results[index] = await _update_one(updates[index])
            except Exception as e:
                if first_error is None:
                    first_error = e
        if first_error is not None:
            raise first_error

    await gather_limited([_update_group(g) for g in groups.values()])

    updated = [r for r in results if "error" not in r]
    failed = [r for r in results if "error" in r]
    total = len(updates)

    # Build text response
    lines = [
        f"Batch update: {len(updated)}/{total} succeeded, {len(failed)} failed."
    ]
    if updated:
        lines.append("")
        lines.append("Updated:")
        for item in updated:
            lines.append(f"  - #{item['id']}")
            if "warning" in item:
                lines.append(f"    {item['warning']}")
            for note in item["notes"]:
                lines.append(f"    {note}")
    if failed:
        lines.append("")
        lines.append("Failed:")
        for item in failed:
            lines.append(f"  - #{item['id']}: {item['error']}")
    # Ticket #153, as in _handle_batch_create.
    off = gate_off_lines(client)
    if off:
        lines.extend(["", *off])

    return types.CallToolResult(
        content=[types.TextContent(type="text", text="\n".join(lines))],
        structured_content={
            "updated": [r["id"] for r in updated],
            # Items that succeeded but carry a remap warning (#261).
            "warnings": [
                {"id": r["id"], "warning": r["warning"]}
                for r in updated
                if "warning" in r
            ],
            "failed": failed,
            "total": total,
            "succeeded": len(updated),
            "failed_count": len(failed),
            # Claude Code shows structuredContent in preference to the
            # text block, so the note rides here too.
            "gate_notes": off,
            # Ticket #271, as in _handle_batch_create.
            "item_notes": [
                {"id": r["id"], "notes": r["notes"]}
                for r in updated
                if r["notes"]
            ],
        },
    )


# ToolSpec list for registry-based dispatch
TICKET_BATCH_SPECS: list[ToolSpec] = [
    ToolSpec(
        tool=TICKET_BATCH_TOOLS[0],
        permissions=frozenset({"TICKET_CREATE", "TICKET_BATCH_MODIFY"}),
        handler=_handle_batch_create,
    ),
    ToolSpec(
        tool=TICKET_BATCH_TOOLS[1],
        permissions=frozenset({"TICKET_ADMIN", "TICKET_BATCH_MODIFY"}),
        handler=_handle_batch_delete,
    ),
    ToolSpec(
        tool=TICKET_BATCH_TOOLS[2],
        permissions=frozenset({"TICKET_MODIFY", "TICKET_BATCH_MODIFY"}),
        handler=_handle_batch_update,
    ),
]
