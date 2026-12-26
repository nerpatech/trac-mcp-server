"""Tools that ask a deploy to wait before it restarts this server (Trac
/trac_mcp_server #367).

Served only with ``restart_holds_dir`` set, so not part of ``ALL_SPECS``.
They make no Trac call and ignore ``client``.
"""

from typing import Any

import mcp.types as types

from ...core.client import TracClient
from .. import restart
from .errors import build_error_response
from .registry import ToolSpec


def _result(
    text: str, structured: dict[str, Any]
) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=structured,
    )


def _invalid(message: str) -> types.CallToolResult:
    return build_error_response(
        "validation_error", message, "Check parameter values and retry."
    )


def _directory_error(error: OSError) -> types.CallToolResult:
    return build_error_response(
        "server_error",
        "Cannot use the holds directory: "
        f"{error.strerror or type(error).__name__}",
        "Tell the server's operator; no hold can be relied on until "
        "this is fixed.",
    )


def _text_problem(name: str, value: object, limit: int) -> str | None:
    if (
        isinstance(value, str)
        and value.strip()
        and value.isprintable()
        and len(value) <= limit
    ):
        return None
    return (
        f"{name} must be 1 to {limit} printable characters on one line, "
        "not all blank"
    )


async def _handle_take(
    client: TracClient, args: dict
) -> types.CallToolResult:
    minutes = args.get("minutes")
    reason = args.get("reason")
    holder = args.get("holder")
    if (
        type(minutes) is not int
        or not 1 <= minutes <= restart.MAX_MINUTES
    ):
        return _invalid(
            f"minutes must be an integer from 1 to {restart.MAX_MINUTES}"
        )
    problem = _text_problem(
        "reason", reason, restart.MAX_REASON
    ) or _text_problem("holder", holder, restart.MAX_HOLDER)
    if problem:
        return _invalid(problem)
    try:
        hold, granted = restart.take_hold(
            minutes, str(reason), str(holder)
        )
    except restart.RestartImminent as e:
        return build_error_response(
            "restart_imminent",
            "A restart is announced and too close for a new hold; the "
            f"notice is valid until {restart.iso(e.ends)}.",
            "Wait for the restart, then take a hold if you still need one.",
        )
    except restart.TooManyHolds:
        return build_error_response(
            "too_many_holds",
            f"{restart.MAX_HOLDS} holds are active already.",
            "Call restart_hold_list; release one that is no longer "
            "needed, or wait for one to expire.",
        )
    except OSError as e:
        return _directory_error(e)
    limited = granted < minutes
    text = (
        f"Hold {hold.id} taken for {hold.holder} until "
        f"{restart.iso(hold.expires)} ({granted} minutes): {hold.reason}\n"
        "Release it with restart_hold_release when the work is done."
    )
    if limited:
        text += (
            f"\nIt was limited to {granted} minutes because a restart is "
            "announced."
        )
    return _result(
        text,
        {
            # A client may show only this dict, so it says why the hold
            # was limited too.
            "message": text,
            "id": hold.id,
            "holder": hold.holder,
            "reason": hold.reason,
            "taken": hold.taken,
            "expires": hold.expires,
            "taken_iso": restart.iso(hold.taken),
            "expires_iso": restart.iso(hold.expires),
            "limited": limited,
            "minutes": granted,
        },
    )


async def _handle_release(
    client: TracClient, args: dict
) -> types.CallToolResult:
    hold_id = args.get("id")
    if not restart.is_hold_id(hold_id):
        return _invalid("id must be 8 lowercase hex digits")
    hold_id = str(hold_id)
    try:
        released = restart.release_hold(hold_id)
    except OSError as e:
        return _directory_error(e)
    if not released:
        return build_error_response(
            "not_found",
            f"No active hold has the id {hold_id}.",
            "Call restart_hold_list to see the active holds.",
        )
    return _result(
        f"Hold {hold_id} released.", {"id": hold_id, "released": True}
    )


async def _handle_list(
    client: TracClient, args: dict
) -> types.CallToolResult:
    try:
        holds = restart.list_holds()
    except OSError as e:
        return _directory_error(e)
    notice = restart.current_notice()
    lines = [f"{len(holds)} active hold(s)"]
    lines += [
        f"{hold.id} until {restart.iso(hold.expires)} by {hold.holder}: "
        f"{hold.reason}"
        for hold in holds
    ]
    announced = None
    if notice is not None:
        before = notice.hold_before
        announced = {
            "text": notice.text,
            "ends": notice.ends,
            "ends_iso": restart.iso(notice.ends),
            "hold_before": before,
            "hold_before_iso": None
            if before is None
            else restart.iso(before),
        }
        lines.append(
            f"Notice until {announced['ends_iso']}: {notice.text}"
        )
        if before is not None:
            lines.append(
                f"No new hold from {announced['hold_before_iso']}."
            )
    return _result(
        "\n".join(lines),
        {
            "holds": [
                {
                    "id": hold.id,
                    "holder": hold.holder,
                    "reason": hold.reason,
                    "taken": hold.taken,
                    "expires": hold.expires,
                    "expires_iso": restart.iso(hold.expires),
                }
                for hold in holds
            ],
            "notice": announced,
        },
    )


RESTART_HOLD_SPECS: list[ToolSpec] = [
    ToolSpec(
        tool=types.Tool(
            name="restart_hold_take",
            description=(
                "Ask a deploy of this server to wait before it restarts "
                "it. Use it before work a restart would spoil and that "
                "cannot be repeated (a batch of writes, a test against "
                "this server); release it with restart_hold_release when "
                "done. It asks a deploy to wait, it does not guarantee "
                "it."
            ),
            annotations=types.ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "minutes": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": restart.MAX_MINUTES,
                        "description": "How long the hold lasts.",
                    },
                    "reason": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": restart.MAX_REASON,
                        "description": "What a restart would spoil.",
                    },
                    "holder": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": restart.MAX_HOLDER,
                        "description": (
                            "Who holds it: ticket, session and machine."
                        ),
                    },
                },
                "required": ["minutes", "reason", "holder"],
            },
        ),
        permissions=frozenset(),
        handler=_handle_take,
    ),
    ToolSpec(
        tool=types.Tool(
            name="restart_hold_release",
            description=(
                "Release a hold taken with restart_hold_take, so a "
                "deploy need not wait for it to expire."
            ),
            annotations=types.ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": (
                            "The id restart_hold_take returned."
                        ),
                    }
                },
                "required": ["id"],
            },
        ),
        permissions=frozenset(),
        handler=_handle_release,
    ),
    ToolSpec(
        tool=types.Tool(
            name="restart_hold_list",
            description=(
                "List the active holds against a restart of this "
                "server, and the announced restart if there is one."
            ),
            annotations=types.ToolAnnotations(
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            ),
            input_schema={
                "type": "object",
                "properties": {},
                "required": [],
            },
        ),
        permissions=frozenset(),
        handler=_handle_list,
    ),
]
