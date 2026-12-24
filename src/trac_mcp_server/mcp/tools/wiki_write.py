"""Write wiki tool handlers for MCP server.

This module implements wiki write operations: create, update, and delete.
All tools use async handlers with run_sync() to bridge synchronous TracClient calls,
and structured error responses. Content is TracWiki and is stored
byte-for-byte -- no converter sits in this path (ticket #69).
"""

import logging
import xmlrpc.client

import mcp.types as types

from ...core.async_utils import run_sync
from ...core.client import (
    TracClient,
    WikiPageConflict,
    WikiPageExists,
    WikiPageNotModified,
    WikiPageStoredReadbackFailed,
)
from ...validators import validate_content, validate_page_name
from .errors import build_error_response, classify_fault
from .registry import ToolSpec
from .source_format import reject_removed_conversion_args
from .wiki_read import _info_version
from .write_gate import (
    DRY_RUN_SCHEMA,
    TARGET_CAP_SCHEMA,
    dry_run_result,
    gate_or_refuse,
    gate_write,
)

logger = logging.getLogger(__name__)


def _stored_readback_failed_lines(
    verb: str,
    page_name: str,
    err: WikiPageStoredReadbackFailed,
    tool: str,
) -> list[str]:
    """The result text for a write that was stored but whose read-back
    failed (Trac /trac_mcp_server #140). Not an error result: an error
    other than write_outcome_unknown means nothing was stored, and a
    caller retrying on one would write the page a second time."""
    return [
        f"{verb} wiki page '{page_name}' (version unknown): the page WAS "
        "stored, but reading back its new version failed. Do not call "
        f"{tool} again for this change; check the page with "
        f"wiki_get(page_name='{page_name}').",
        f"Read-back error: {err}",
    ]


def _possible_create_overwrite_warning(
    page_name: str, result: dict
) -> str:
    """The warning line for a create-only write that read back above
    version 1 (Trac /trac_mcp_server #272): a page appeared after the
    existence check and this write replaced it."""
    new_version = result.get("version")
    head = (
        f"Warning: possible overwrite on '{page_name}'. This create "
        "expected the page to be absent, so it should have stored "
        f"version 1, but the page reads back as version {new_version}."
    )
    intervening = result.get("intervening_versions") or []
    if not intervening:
        return (
            f"{head} The page was stored; check its history with "
            f"wiki_get_history(page_name='{page_name}')."
        )
    if len(intervening) == 1:
        others = f"version {intervening[0]}"
        verb = "was"
    else:
        others = f"versions {intervening[0]}-{intervening[-1]}"
        verb = "were"
    return (
        f"{head} {others[0].upper()}{others[1:]} {verb} most likely "
        "written by someone else after the existence check, and this "
        "write replaced it without merging. The page was stored; "
        f"inspect what was replaced with wiki_diff(page_name="
        f"'{page_name}', from_version={intervening[-1]}, "
        f"to_version={new_version}) and re-apply anything this write "
        "dropped."
    )


def possible_overwrite_warning(
    page_name: str, sent_version: int | None, result: dict
) -> str | None:
    """The warning line for an update whose read-back version is not
    ``sent_version + 1`` (Trac /trac_mcp_server #130), or ``None`` when
    ``put_wiki_page`` did not flag one. A warning, never an error: the
    page was stored, and an error result would say it may not be.

    ``sent_version`` ``None`` is a create-only write (ticket #272), which
    should have stored version 1."""
    if not result.get("possible_overwrite"):
        return None
    if sent_version is None:
        return _possible_create_overwrite_warning(page_name, result)
    # 3.0 is a JSON-schema "integer"; the flag only fires when it equalled
    # an int precheck, so int() is lossless and keeps "3.0" out of the text.
    sent_version = int(sent_version)
    new_version = result.get("version")
    expected = sent_version + 1
    head = (
        f"Warning: possible overwrite on '{page_name}'. This update was "
        f"based on version {sent_version}, so it should have stored "
        f"version {expected}, but the page reads back as version "
        f"{new_version}."
    )
    intervening = result.get("intervening_versions") or []
    if not intervening:
        return (
            f"{head} The page was stored; check its history with "
            f"wiki_get_history(page_name='{page_name}')."
        )
    if len(intervening) == 1:
        others = f"version {intervening[0]}"
        verb = "was"
    else:
        others = f"versions {intervening[0]}-{intervening[-1]}"
        verb = "were"
    return (
        f"{head} {others[0].upper()}{others[1:]} {verb} most likely "
        "written by someone else between the version check and this "
        "write, which replaced it without merging. The page was stored; "
        f"inspect what {others} changed with wiki_diff(page_name="
        f"'{page_name}', from_version={sent_version}, "
        f"to_version={intervening[-1]}) and re-apply anything this write "
        "dropped. If that diff is exactly this write's own change, the "
        "other write landed just after this one instead, and nothing was "
        "dropped."
    )


def invalid_write_refusal(
    page_name: str, content: str
) -> types.CallToolResult | None:
    """The page-name and content validation ``put_wiki_page`` runs before
    any RPC, answered as the registry answers its ``ValueError``.

    For a dry run (ticket #256), which returns before ``put_wiki_page``
    and must not call a text a write would refuse "passed"."""
    for ok, reason, what in (
        (*validate_page_name(page_name), "page name"),
        (*validate_content(content), "content"),
    ):
        if not ok:
            return build_error_response(
                "validation_error",
                f"Invalid {what}: {reason}",
                "Check parameter values and retry.",
            )
    return None


async def stale_version_refusal(
    client: TracClient, page_name: str, version: int
) -> types.CallToolResult | None:
    """``wiki_update``'s ``version_conflict`` for a ``version`` that is
    not the page's current one, from a read of the page, for a dry run
    (ticket #256). Same error text as the write's own refusal. The write
    checks again in the same transaction as the save; a change landing
    between this read and a later real write is the race a dry run
    cannot rule out."""
    info = await run_sync(client.get_wiki_page_info, page_name)
    current = _info_version(info)
    if current is None:
        return build_error_response(
            "version_conflict",
            f"Page '{page_name}' does not exist, so version {version} cannot be updated.",
            f"Create it with wiki_create(page_name='{page_name}', content=...).",
        )
    if current != version:
        return build_error_response(
            "version_conflict",
            f"Page has been modified. Current version is {current}, you tried to update version {version}.",
            f"Fetch current content with wiki_get(page_name='{page_name}'), then retry update with version={current}.",
        )
    return None


# Tool definitions for list_tools()
WIKI_WRITE_TOOLS = [
    types.Tool(
        name="wiki_create",
        description="Create a new wiki page. Content is TracWiki and is stored byte-for-byte -- nothing is converted, so hand-authored markup survives exactly as written. Fails if the page exists (use wiki_update instead). If the result says the page WAS stored but its version could not be read back, do not create it again. Pass dry_run=true to run this tool's preconditions and link check and stop before writing (nothing is stored; a pass is not a promise the write would succeed).",
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "page_name": {
                    "type": "string",
                    "description": "Wiki page name to create (required)",
                },
                "content": {
                    "type": "string",
                    "description": "Page content (required). TracWiki, stored verbatim.",
                },
                "target_cap": TARGET_CAP_SCHEMA,
                "dry_run": DRY_RUN_SCHEMA,
                "comment": {
                    "type": "string",
                    "description": "Change comment (optional)",
                },
            },
            "required": ["page_name", "content"],
        },
    ),
    types.Tool(
        name="wiki_update",
        description="Update an existing wiki page. Requires the version you read: it is checked against the page's current version immediately before the write, and a stale one is refused with version_conflict. Content is TracWiki and is stored byte-for-byte -- nothing is converted, so hand-authored markup survives exactly as written. If the result says the page WAS stored but its new version could not be read back, do not update it again. A 'possible overwrite' warning means the stored version is not version + 1: another write most likely landed just before this one and was replaced; inspect it with wiki_diff. Content identical to the stored page stores nothing and returns an \"unchanged\" result, not an error. Pass dry_run=true to run this tool's preconditions and link check and stop before writing (nothing is stored; a pass is not a promise the write would succeed).",
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "page_name": {
                    "type": "string",
                    "description": "Wiki page name to update (required)",
                },
                "content": {
                    "type": "string",
                    "description": "Page content (required). TracWiki, stored verbatim.",
                },
                "version": {
                    "type": "integer",
                    "description": "Current page version for optimistic locking (required)",
                    "minimum": 1,
                },
                "target_cap": TARGET_CAP_SCHEMA,
                "dry_run": DRY_RUN_SCHEMA,
                "comment": {
                    "type": "string",
                    "description": "Change comment (optional)",
                },
            },
            "required": ["page_name", "content", "version"],
        },
    ),
    types.Tool(
        name="wiki_delete",
        description="Delete a wiki page. Warning: This cannot be undone. Requires WIKI_DELETE permission.",
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "page_name": {
                    "type": "string",
                    "description": "Wiki page name to delete (required)",
                }
            },
            "required": ["page_name"],
        },
    ),
]


async def _handle_create(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle wiki_create."""
    page_name = args.get("page_name")
    content = args.get("content")

    if not page_name:
        return build_error_response(
            "validation_error",
            "page_name is required",
            "Provide page_name parameter.",
        )
    if not content:
        return build_error_response(
            "validation_error",
            "content is required",
            "Provide content parameter.",
        )

    comment = args.get("comment", "")

    format_error = reject_removed_conversion_args(args)
    if format_error is not None:
        return format_error

    # The author's bytes are the bytes that land. No converter, so no
    # detection either -- ticket #47's misclassification of marker-poor
    # Markdown cannot arise on this path any more (ticket #69).
    wiki_content = content

    # Check if page already exists
    # Note: get_wiki_page raises exceptions for non-existent pages,
    # while get_wiki_page_info does not (Trac XML-RPC quirk)
    try:
        await run_sync(client.get_wiki_page, page_name)
        # Page exists - return error
        return build_error_response(
            "already_exists",
            f"Page '{page_name}' already exists",
            "Use wiki_update to modify existing page, or choose a different name.",
        )
    except xmlrpc.client.Fault as e:
        # Page doesn't exist - this is expected, continue. Only a
        # not_found classification counts (codes first, then the text
        # with quoted names removed): TracXMLRPC sends code 1 for any
        # TracError, and a page name in a fault is no evidence (Trac
        # #188, #189).
        if classify_fault(e) != "not_found":
            # Different error - re-raise
            raise

    # The link gate (ticket #64) AFTER the existence check: that check
    # is one call the handler makes anyway, while the gate costs a
    # render plus probes. A create aimed at a page that already exists
    # was never going to land, and "already_exists" is the error its
    # caller can act on.
    if args.get("dry_run"):
        gate = await gate_write(
            client,
            {"content": wiki_content},
            args,
            recheck_with="wiki_render_check",
            wiki_page=page_name,
        )
        if gate.refusal is None:
            invalid = invalid_write_refusal(page_name, wiki_content)
            if invalid is not None:
                return invalid
        return dry_run_result(gate)
    refusal, gate_lines = await gate_or_refuse(
        client,
        {"content": wiki_content},
        args,
        recheck_with="wiki_render_check",
        wiki_page=page_name,
    )
    if refusal is not None:
        return refusal

    # Create the page (version=None creates new page). create_only: the
    # existence check above, and the gate's render and probes since,
    # leave a window in which another writer can create the page, and a
    # plain putPage would replace theirs (ticket #272).
    try:
        result = await run_sync(
            client.put_wiki_page,
            page_name,
            wiki_content,
            comment,
            None,
            create_only=True,
        )
    except WikiPageStoredReadbackFailed as e:
        response_lines = _stored_readback_failed_lines(
            "Created", page_name, e, "wiki_create"
        )
    except WikiPageExists as e:
        # Absent at the existence check, present by the put (ticket
        # #272): the plugin refused version 0, or the re-check before
        # putPage found the page. Nothing was stored.
        shown = (
            "unknown"
            if e.current_version is None
            else e.current_version
        )
        return build_error_response(
            "already_exists",
            f"Page '{page_name}' was created by another writer after "
            f"this call's existence check (version {shown}). Trac "
            "stored nothing.",
            f"Read it with wiki_get(page_name='{page_name}'); to change "
            "it use wiki_update with the version you read, or choose a "
            "different name.",
        )
    except WikiPageNotModified as e:
        # The page was absent at the existence check above and someone
        # created it with byte-identical content before putPage (ticket
        # #174): the same answer as a page that exists at the check.
        shown = (
            "unknown"
            if e.current_version is None
            else e.current_version
        )
        return build_error_response(
            "already_exists",
            f"Page '{page_name}' was created by another writer with "
            "identical content after this call's existence check "
            f"(version {shown}). Trac stored nothing.",
            "Nothing needs doing: the page already holds this content.",
        )
    else:
        # Extract version from result
        new_version = result.get("version", 1)
        response_lines = [
            f"Created wiki page '{page_name}' (version {new_version})"
        ]
        overwrite = possible_overwrite_warning(page_name, None, result)
        if overwrite is not None:
            response_lines.append(overwrite)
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
    """Handle wiki_update."""
    page_name = args.get("page_name")
    content = args.get("content")
    version = args.get("version")

    if not page_name:
        return build_error_response(
            "validation_error",
            "page_name is required",
            "Provide page_name parameter.",
        )
    if not content:
        return build_error_response(
            "validation_error",
            "content is required",
            "Provide content parameter.",
        )
    if not version:
        return build_error_response(
            "validation_error",
            "version is required",
            "Provide version parameter for optimistic locking.",
        )

    comment = args.get("comment", "")

    format_error = reject_removed_conversion_args(args)
    if format_error is not None:
        return format_error

    # Stored as written -- see the matching comment in _handle_create.
    wiki_content = content

    if args.get("dry_run"):
        gate = await gate_write(
            client,
            {"content": wiki_content},
            args,
            recheck_with="wiki_render_check",
            wiki_page=page_name,
        )
        if gate.refusal is None:
            invalid = invalid_write_refusal(page_name, wiki_content)
            if invalid is not None:
                return invalid
            stale = await stale_version_refusal(
                client, page_name, version
            )
            if stale is not None:
                return stale
        return dry_run_result(gate)
    refusal, gate_lines = await gate_or_refuse(
        client,
        {"content": wiki_content},
        args,
        recheck_with="wiki_render_check",
        wiki_page=page_name,
    )
    if refusal is not None:
        return refusal

    # Update the page with version check
    try:
        result = await run_sync(
            client.put_wiki_page,
            page_name,
            wiki_content,
            comment,
            version,
        )
    except WikiPageStoredReadbackFailed as e:
        response_lines = _stored_readback_failed_lines(
            "Updated", page_name, e, "wiki_update"
        )
        response_lines.extend(gate_lines)
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text", text="\n".join(response_lines)
                )
            ]
        )
    except WikiPageConflict as e:
        # Stale version: caught by the client's precheck before putPage
        # was posted (#120), refused by the plugin's conditional put
        # (#129), or found by a re-read after a putPage fault (a save
        # collision, #185). Nothing was stored in any case.
        if e.current_version is None:
            return build_error_response(
                "version_conflict",
                f"Page '{page_name}' does not exist, so version {version} cannot be updated.",
                f"Create it with wiki_create(page_name='{page_name}', content=...).",
            )
        return build_error_response(
            "version_conflict",
            f"Page has been modified. Current version is {e.current_version}, you tried to update version {version}.",
            f"Fetch current content with wiki_get(page_name='{page_name}'), then retry update with version={e.current_version}.",
        )
    except WikiPageNotModified as e:
        # Byte-identical to the stored page (ticket #174): Trac stored
        # nothing, which is a no-op, not a failure. The version is the
        # re-read current one, which differs from the caller's when
        # someone else stored the same content meanwhile.
        shown = (
            e.current_version
            if e.current_version is not None
            else e.version
        )
        if shown is None:
            identical_to = "the stored page (version unknown)"
        else:
            identical_to = f"version {shown}"
        response_lines = [
            f"Wiki page '{page_name}' unchanged: content identical to "
            f"{identical_to}. Trac stored nothing."
        ]
        response_lines.extend(gate_lines)
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text", text="\n".join(response_lines)
                )
            ]
        )

    # Extract new version from result
    new_version = result.get("version", version + 1)

    # Build response
    response_lines = [
        f"Updated wiki page '{page_name}' to version {new_version}"
    ]
    overwrite = possible_overwrite_warning(page_name, version, result)
    if overwrite is not None:
        response_lines.append(overwrite)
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
    """Handle wiki_delete."""
    page_name = args.get("page_name")
    if not page_name:
        return build_error_response(
            "validation_error",
            "page_name is required",
            "Provide page_name parameter.",
        )

    # Check if page exists before attempting deletion
    # Note: get_wiki_page raises exceptions for non-existent pages,
    # while get_wiki_page_info does not (Trac XML-RPC quirk)
    try:
        await run_sync(client.get_wiki_page, page_name)
    except xmlrpc.client.Fault as e:
        if classify_fault(e) == "not_found":
            return build_error_response(
                "not_found",
                f"Wiki page '{page_name}' does not exist",
                "Use wiki_search to find available pages.",
            )
        raise

    # Delete the page
    await run_sync(client.delete_wiki_page, page_name)

    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text", text=f"Deleted wiki page '{page_name}'."
            )
        ]
    )


# ToolSpec list for registry-based dispatch
WIKI_WRITE_SPECS: list[ToolSpec] = [
    ToolSpec(
        tool=WIKI_WRITE_TOOLS[0],
        permissions=frozenset({"WIKI_CREATE"}),
        handler=_handle_create,
    ),
    ToolSpec(
        tool=WIKI_WRITE_TOOLS[1],
        permissions=frozenset({"WIKI_MODIFY"}),
        handler=_handle_update,
    ),
    ToolSpec(
        tool=WIKI_WRITE_TOOLS[2],
        permissions=frozenset({"WIKI_DELETE"}),
        handler=_handle_delete,
    ),
]
