"""Comment-level ticket tools: edit, delete, reply, history.

All four require the ``tracrpc_comment`` plugin on the Trac server (see
``plugins/`` in this repo). Stock XmlRpcPlugin exposes no comment-level
methods at all, so against a server without it these fail with a
``MethodNotFound`` fault, which is translated here into a message that says
so rather than leaving the caller to guess.

Comments are addressed by ``cnum`` exactly as ``ticket_changelog`` reports it.
Never infer one by counting rows: description edits consume comment numbers
without producing a comment, and deletes never renumber, so gaps are normal.

Ticket #104: ``ticket_comment_edit`` and ``ticket_comment_reply`` now go
through the same write-time link gate (ticket #64, ``write_gate.py``) that
every other write path uses -- ``editComment``/``replyToComment`` are plain
``tracrpc_comment`` RPCs with no check of their own, so without this a
comment could carry a dead link that ``ticket_update`` would have refused.
``ticket_comment_edit`` also now requires ``base_ts``, checked against a
fresh ``ticket.get`` before the edit: an omitted ``instance`` argument used
to resolve to the wrong Trac instance's ticket at the same number and
silently overwrite an unrelated comment there (auto_pm's own August write-up,
lost for thirty seconds before the operator noticed and restored it). See
``preconditions.check_base_ts`` for why this is a client-side check, not a
server-side lock. Ticket #291 gave ``ticket_comment_delete`` the same
required ``base_ts`` and the same check.
"""

import xmlrpc.client
from typing import Any

import mcp.types as types

from ...core.async_utils import run_sync
from ...core.client import TracClient
from ...core.faults import is_missing_method_fault
from .errors import build_error_response, compact_time
from .preconditions import check_base_ts
from .registry import ToolSpec
from .write_gate import (
    DRY_RUN_SCHEMA,
    TARGET_CAP_SCHEMA,
    dry_run_result,
    gate_or_refuse,
    gate_write,
)

# Raised by Trac's RPC dispatcher when the plugin is not installed/enabled.
_MISSING_METHOD_HINT = (
    "This tool needs the 'tracrpc_comment' plugin on the Trac server. "
    "Install it from the trac-mcp-server repo's plugins/ directory and "
    "enable it with: trac-admin <env> config set components "
    "'tracrpc_comment.*' enabled"
)

_CNUM_SCHEMA = {
    "type": "integer",
    "description": (
        "Comment number as ticket_changelog reports it. Do not count rows -- "
        "numbering has gaps."
    ),
    "minimum": 1,
}

_TICKET_ID_SCHEMA = {
    "type": "integer",
    "description": "Ticket number",
    "minimum": 1,
}


TICKET_COMMENT_TOOLS = [
    types.Tool(
        name="ticket_comment_edit",
        description=(
            "Correct the text of an existing ticket comment. The previous "
            "text is kept as a revision (readable with "
            "ticket_comment_history), so this is a correction, not an "
            "erasure. TracWiki, stored byte-for-byte, and checked by the "
            "same write-time link gate as ticket_update. Requires base_ts "
            "(ticket_get's _ts on THIS ticket_id/instance): the underlying "
            "RPC has no precondition of its own, so without it a call that "
            "resolves to the wrong instance or ticket overwrites an "
            "unrelated comment there with no warning (ticket #104)."
            " Pass dry_run=true to run this tool's preconditions and link check and stop before writing (nothing is stored; a pass is not a promise the write would succeed)."
        ),
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "ticket_id": _TICKET_ID_SCHEMA,
                "cnum": _CNUM_SCHEMA,
                "comment": {
                    "type": "string",
                    "description": "Replacement body. TracWiki, verbatim.",
                },
                "base_ts": {
                    "type": "string",
                    "description": (
                        "Change token from a ticket_get() call on THIS "
                        "ticket_id, made on THIS instance, immediately "
                        "before this edit (a numeric string -- pass it "
                        "through as-is). Rejected with a version_conflict "
                        "error if it does not match the ticket's current "
                        "_ts -- which is also what happens when the "
                        "instance/ticket_id resolved to a ticket other "
                        "than the one just read. Required: unlike "
                        "ticket_update, there is no server-side lock this "
                        "falls back to, so omitting it would leave every "
                        "call unprotected."
                    ),
                },
                "target_cap": TARGET_CAP_SCHEMA,
                "dry_run": DRY_RUN_SCHEMA,
            },
            "required": ["ticket_id", "cnum", "comment", "base_ts"],
        },
    ),
    types.Tool(
        name="ticket_comment_delete",
        description=(
            "Delete a ticket comment permanently. Cannot be undone. Refuses "
            "when the comment was posted together with field changes, "
            "because Trac would also REVERT those changes -- deleting the "
            "comment that accompanied a close reopens the ticket. Pass "
            "force=true only after reading what the refusal names. Requires "
            "TICKET_ADMIN. Requires base_ts (ticket_get's _ts on THIS "
            "ticket_id/instance): the underlying RPC has no precondition of "
            "its own, so without it a call that resolves to the wrong "
            "instance or ticket deletes an unrelated comment there, "
            "irreversibly (ticket #291)."
        ),
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "ticket_id": _TICKET_ID_SCHEMA,
                "cnum": _CNUM_SCHEMA,
                "force": {
                    "type": "boolean",
                    "description": (
                        "Delete even though bundled field changes will be "
                        "reverted. Default false."
                    ),
                    "default": False,
                },
                "base_ts": {
                    "type": "string",
                    "description": (
                        "Change token from a ticket_get() call on THIS "
                        "ticket_id, made on THIS instance, immediately "
                        "before this delete (a numeric string -- pass it "
                        "through as-is). Rejected with a version_conflict "
                        "error if it does not match the ticket's current "
                        "_ts -- which is also what happens when the "
                        "instance/ticket_id resolved to a ticket other "
                        "than the one just read. Required: the delete RPC "
                        "has no server-side precondition, so omitting it "
                        "would leave every irreversible call unprotected."
                    ),
                },
            },
            "required": ["ticket_id", "cnum", "base_ts"],
        },
    ),
    types.Tool(
        name="ticket_comment_reply",
        description=(
            "Post a threaded reply to a ticket comment. Unlike ticket_update, "
            "this records real threading, so the reply nests under its parent "
            "in the web UI. Set quote=true to also prepend the parent's text "
            "as a quote block. TracWiki, stored byte-for-byte, and checked "
            "by the same write-time link gate as ticket_update -- on the "
            "reply's own new text, not the quoted parent."
            " Pass dry_run=true to run this tool's preconditions and link check and stop before writing (nothing is stored; a pass is not a promise the write would succeed)."
        ),
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "ticket_id": _TICKET_ID_SCHEMA,
                "cnum": {
                    **_CNUM_SCHEMA,
                    "description": (
                        "Comment number being replied to, as "
                        "ticket_changelog reports it."
                    ),
                },
                "comment": {
                    "type": "string",
                    "description": "Reply body. TracWiki, verbatim.",
                },
                "quote": {
                    "type": "boolean",
                    "description": (
                        "Prepend the parent comment as a quote block. "
                        "Default false."
                    ),
                    "default": False,
                },
                "target_cap": TARGET_CAP_SCHEMA,
                "dry_run": DRY_RUN_SCHEMA,
            },
            "required": ["ticket_id", "cnum", "comment"],
        },
    ),
    types.Tool(
        name="ticket_comment_history",
        description=(
            "Read the edit revisions of a ticket comment, oldest first. A "
            "never-edited comment has exactly one revision, so an empty "
            "result means the comment does not exist."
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
                "ticket_id": _TICKET_ID_SCHEMA,
                "cnum": _CNUM_SCHEMA,
            },
            "required": ["ticket_id", "cnum"],
        },
    ),
]


def _require(
    args: dict, *names: str
) -> tuple[list[Any], types.CallToolResult | None]:
    """Return the named args, or an error result if any is missing.

    On an error the values list is empty and must not be used; callers
    return the error before unpacking.
    """
    missing = [n for n in names if args.get(n) is None]
    if missing:
        return [], build_error_response(
            "validation_error",
            "%s is required" % ", ".join(missing),
            "Provide %s." % ", ".join(missing),
        )
    return [args.get(n) for n in names], None


def _translate_missing_method(err: xmlrpc.client.Fault, method: str):
    """Turn 'no such method' into an actionable message, or re-raise.

    Without this the caller sees a bare MethodNotFound and has no way to know
    the server simply lacks the plugin -- which is the single most likely
    reason any of these tools fails. ``method`` is the bare name of the RPC
    method the caller invoked (``editComment``); see
    ``core.faults.is_missing_method_fault`` for what counts.
    """
    if is_missing_method_fault(err, method):
        return build_error_response(
            "method_not_available",
            err.faultString,
            _MISSING_METHOD_HINT,
        )
    return None


async def _handle_edit(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ticket_comment_edit."""
    values, error = _require(
        args, "ticket_id", "cnum", "comment", "base_ts"
    )
    if error:
        return error
    ticket_id, cnum, comment, base_ts = values

    conflict = await check_base_ts(
        client,
        ticket_id,
        base_ts,
        not_done=f"comment {cnum} was NOT edited",
    )
    if conflict is not None:
        return conflict

    if args.get("dry_run"):
        return dry_run_result(
            await gate_write(
                client,
                {"comment": comment},
                args,
                recheck_with="ticket_render_check",
                ticket_id=ticket_id,
            )
        )
    refusal, gate_lines = await gate_or_refuse(
        client,
        {"comment": comment},
        args,
        recheck_with="ticket_render_check",
        ticket_id=ticket_id,
    )
    if refusal is not None:
        return refusal

    # Best-effort: the previous text, so a wrong target is visible even
    # when everything above passed (ticket #104 item 3). A history read
    # that fails is not a reason to block a check that already passed.
    previous_snippet = None
    try:
        history = await run_sync(
            client.get_ticket_comment_history, ticket_id, cnum
        )
        if history:
            previous_body = str(history[-1][3])
            previous_snippet = previous_body[:80]
    except Exception:
        previous_snippet = None

    try:
        await run_sync(
            client.edit_ticket_comment, ticket_id, cnum, comment
        )
    except xmlrpc.client.Fault as e:
        translated = _translate_missing_method(e, "editComment")
        if translated:
            return translated
        raise

    lines = [
        f"Edited comment {cnum} on ticket #{ticket_id}. "
        f"The previous text is kept as a revision -- read it "
        f"with ticket_comment_history."
    ]
    if previous_snippet is not None:
        lines.append(f"Replaced (previous text): {previous_snippet!r}")
    lines.extend(gate_lines)

    return types.CallToolResult(
        content=[types.TextContent(type="text", text="\n".join(lines))]
    )


async def _handle_delete(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ticket_comment_delete."""
    values, error = _require(args, "ticket_id", "cnum", "base_ts")
    if error:
        return error
    ticket_id, cnum, base_ts = values
    force = bool(args.get("force", False))

    conflict = await check_base_ts(
        client,
        ticket_id,
        base_ts,
        not_done=f"comment {cnum} was NOT deleted",
    )
    if conflict is not None:
        return conflict

    try:
        await run_sync(
            client.delete_ticket_comment, ticket_id, cnum, force
        )
    except xmlrpc.client.Fault as e:
        translated = _translate_missing_method(e, "deleteComment")
        if translated:
            return translated
        # The server's guard refusal. Surface it as a structured error with
        # the server's own wording -- it names the fields that would be
        # reverted, which is the whole point of the refusal.
        if "refusing to delete" in e.faultString.lower():
            return build_error_response(
                "bundled_change_refused",
                e.faultString,
                (
                    "Re-read the ticket and confirm the field changes may be "
                    "reverted, then retry with force=true. Nothing changed, "
                    "so the same base_ts is still valid for that retry. "
                    "Prefer editing the comment instead if the record "
                    "should be kept."
                ),
            )
        raise

    suffix = " Bundled field changes were reverted." if force else ""
    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text",
                text=(
                    f"Deleted comment {cnum} on ticket #{ticket_id}."
                    f"{suffix}"
                ),
            )
        ]
    )


async def _handle_reply(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ticket_comment_reply."""
    values, error = _require(args, "ticket_id", "cnum", "comment")
    if error:
        return error
    ticket_id, cnum, comment = values
    quote = bool(args.get("quote", False))

    # Gate the author's OWN new text, not the parent quote=True may
    # prepend -- charging an author for a link in an EARLIER comment
    # they did not write and cannot edit would be the same mistake
    # ticket_update's reply_to already avoids (this host has no comment
    # edit at all short of this tool, see #38).
    if args.get("dry_run"):
        return dry_run_result(
            await gate_write(
                client,
                {"comment": comment},
                args,
                recheck_with="ticket_render_check",
                ticket_id=ticket_id,
            )
        )
    refusal, gate_lines = await gate_or_refuse(
        client,
        {"comment": comment},
        args,
        recheck_with="ticket_render_check",
        ticket_id=ticket_id,
    )
    if refusal is not None:
        return refusal

    try:
        new_cnum = await run_sync(
            client.reply_to_ticket_comment,
            ticket_id,
            cnum,
            comment,
            quote,
        )
    except xmlrpc.client.Fault as e:
        translated = _translate_missing_method(e, "replyToComment")
        if translated:
            return translated
        raise

    lines = [
        f"Posted comment {new_cnum} on ticket #{ticket_id} as a "
        f"threaded reply to comment {cnum}."
    ]
    lines.extend(gate_lines)

    return types.CallToolResult(
        content=[types.TextContent(type="text", text="\n".join(lines))]
    )


async def _handle_history(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ticket_comment_history."""
    values, error = _require(args, "ticket_id", "cnum")
    if error:
        return error
    ticket_id, cnum = values

    try:
        history = await run_sync(
            client.get_ticket_comment_history, ticket_id, cnum
        )
    except xmlrpc.client.Fault as e:
        translated = _translate_missing_method(e, "getCommentHistory")
        if translated:
            return translated
        raise

    if not history:
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=(
                        f"No comment {cnum} on ticket #{ticket_id}. Comment "
                        f"numbering has gaps -- check ticket_changelog."
                    ),
                )
            ]
        )

    lines = [
        f"Comment {cnum} on ticket #{ticket_id} -- {len(history)} "
        f"revision(s), oldest first:"
    ]
    for entry in history:
        rev, when, author, body = entry[0], entry[1], entry[2], entry[3]
        lines.append(
            f"\n--- revision {rev} by {author} at "
            f"{compact_time(when)} ---"
        )
        lines.append(str(body))

    return types.CallToolResult(
        content=[types.TextContent(type="text", text="\n".join(lines))]
    )


TICKET_COMMENT_SPECS: list[ToolSpec] = [
    ToolSpec(
        tool=TICKET_COMMENT_TOOLS[0],
        permissions=frozenset({"TICKET_EDIT_COMMENT"}),
        handler=_handle_edit,
    ),
    ToolSpec(
        tool=TICKET_COMMENT_TOOLS[1],
        permissions=frozenset({"TICKET_ADMIN"}),
        handler=_handle_delete,
    ),
    ToolSpec(
        tool=TICKET_COMMENT_TOOLS[2],
        permissions=frozenset({"TICKET_APPEND"}),
        handler=_handle_reply,
    ),
    ToolSpec(
        tool=TICKET_COMMENT_TOOLS[3],
        permissions=frozenset({"TICKET_VIEW"}),
        handler=_handle_history,
    ),
]
