"""Client-side preconditions shared by the irreversible-write tools.

Ticket #104 gave ``ticket_comment_edit`` a ``base_ts`` guard; ticket #291
extends the same guard to ``ticket_comment_delete`` and ``ticket_delete``,
whose RPCs are just as precondition-free and whose effect cannot be undone.
"""

import mcp.types as types

from ...core.async_utils import run_sync
from ...core.client import TracClient
from .errors import build_error_response


async def check_base_ts(
    client: TracClient,
    ticket_id: int,
    base_ts: str,
    *,
    not_done: str,
) -> types.CallToolResult | None:
    """Refuse unless ``base_ts`` matches ticket #``ticket_id``'s CURRENT
    ``_ts``, read fresh right now (tickets #104 and #291).

    ``not_done`` is the clause that finishes the sentence "... -- <clause>."
    in the refusal, naming the write that did not happen (for example
    ``"comment 4 was NOT edited"`` or ``"ticket #12 was NOT deleted"``).

    ``editComment``, ``deleteComment`` and ``ticket.delete`` take no
    precondition of their own -- unlike ``ticket.update``, which rejects a
    stale ``_ts`` server-side (see ``TracClient.update_ticket``). This
    reads the ticket again and compares by hand instead, which leaves a
    narrow window between this check and the write call where a genuine
    concurrent change could still slip through uncaught. Accepted for
    the same reason ``update_ticket``'s own legacy fallback documents a
    similar gap: the incident this exists for (an omitted ``instance``
    argument resolving to the wrong Trac instance's same-numbered
    ticket) produces a ``_ts`` that differs by the whole history of a
    DIFFERENT ticket, not by a race measured in milliseconds, so this
    catches it every time it actually matters.

    The ``get_ticket`` call is the caller's existence check too: a
    ticket that does not exist raises the server's Fault from here, left
    to propagate to the registry's translation.

    Returns ``None`` when the ticket matches, or a refusal to return.
    """
    current = await run_sync(client.get_ticket, ticket_id)
    if not isinstance(current, list) or len(current) < 4:
        return build_error_response(
            "server_error",
            "Invalid ticket data format",
            "Contact Trac administrator.",
        )
    current_attrs = current[3]
    current_ts = (
        current_attrs.get("_ts")
        if isinstance(current_attrs, dict)
        else None
    )
    if current_ts is None or current_ts == "":
        # ticket_get prints "Change token (base_ts): None" for a read
        # with no _ts, so str() on both sides would call that a match.
        return build_error_response(
            "version_conflict",
            f"Ticket #{ticket_id} returned no change token (_ts), so "
            f"this call cannot be verified against base_ts -- "
            f"{not_done}.",
            f"Re-read with ticket_get(ticket_id={ticket_id}) on the "
            f"instance you meant to target and retry only once it "
            f"reports a real _ts. If it never does, the Trac server's "
            f"RPC plugin is not supplying _ts.",
        )
    if str(current_ts) == str(base_ts):
        return None
    return build_error_response(
        "version_conflict",
        f"Ticket #{ticket_id}'s current base_ts is {current_ts}, not "
        f"the {base_ts} this call supplied -- {not_done}. Either the "
        f"ticket changed since you read it, or this "
        f"instance/ticket_id pair resolved to a different ticket than "
        f"the one you intended.",
        f"Re-read with ticket_get(ticket_id={ticket_id}) on the "
        f"instance you meant to target, confirm it is the right "
        f"ticket, and retry with the fresh base_ts from that response.",
    )
