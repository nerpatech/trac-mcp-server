"""User activity tool: user_activity.

What one account did in Trac in a period: tickets created, ticket changes,
comments and attachments, wiki page edits -- in one call, without the
timeline plugin.

A ticket query can only filter on a ticket's *last* change (changetime), so
"the tickets X changed on day D" cannot be a query: a ticket changed on D
and again later is not found. This tool asks for every ticket whose last
change is on or after D, reads their change logs in ``system.multicall``
batches and keeps the entries of the period made by the account. Wiki edits
come from ``wiki.getRecentChanges`` since D and each page's versions back to
D.
"""

import base64
import json
import os
import re
import xmlrpc.client
import zoneinfo
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

import mcp.types as types
import requests

from ...core.async_utils import run_sync
from ...core.client import TracClient
from .errors import build_error_response
from .registry import ToolSpec

# Longest period one call covers, in days: it bounds the timeline requests,
# the wiki versions and the created-tickets query of a call on a shared
# daemon. A longer period is refused, not cut.
MAX_PERIOD_DAYS = 92
# Tickets whose change logs one call reads (the oldest changetimes first,
# closest to the period); more makes the result incomplete rather than the
# call endless.
MAX_TICKETS = 3000
# Change logs per system.multicall.
CHANGELOG_BATCH = 25
# Wiki pages, and versions per page, one call reads; the versions of all
# pages go one step back per round, batched through system.multicall. The
# pages modified earliest are read first, closest to the period: a cut drops
# the pages modified latest.
MAX_WIKI_PAGES = 300
MAX_WIKI_VERSIONS = 50
WIKI_BATCH = 25
# Activities in the answer, and characters of a comment.
MAX_ACTIVITIES = 1000
COMMENT_CHARS = 200

# The JWT claim that names the Trac user of a bearer token: the claim the
# Trac-side proxy maps to REMOTE_USER (mod_auth_openidc
# OIDCOAuthRemoteUserClaim).
USER_CLAIM_ENV = "TRAC_MCP_OIDC_USER_CLAIM"
DEFAULT_USER_CLAIM = "preferred_username"

# Set when the Trac instance shows ticket updates in its timeline
# ([timeline] ticket_show_details = enabled): the tickets an account changed
# then come from the timeline, filtered by author, instead of a scan of every
# ticket changed since the first day.
TIMELINE_ENV = "TRAC_MCP_ACTIVITY_TIMELINE"
# Days one timeline request covers; Trac caps daysback at
# [timeline] max_daysback (default 90).
TIMELINE_WINDOW_DAYS = 30
_TICKET_LINK = re.compile(r"<link>[^<]*/ticket/(\d+)[^<]*</link>")

_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
# Characters with a meaning in a TracQuery value ("|" or, "&" and, "="
# assignment, "\\" escape) or, leading, an operator ("!", "~", "^", "$").
_QUERY_CHARS = re.compile(r"[|&=\\!~^$]")


USER_ACTIVITY_TOOLS = [
    types.Tool(
        name="user_activity",
        description=(
            "What one account did in Trac in a period, in one call: tickets it "
            "created, every ticket change and comment it made (also on tickets "
            "changed again later, which a changetime query misses), and wiki "
            "page edits. Use it for 'what did I / X do in Trac on <day>' and "
            "'who changed what'. The signed-in account is used when username is "
            "empty; the result names it. Returns totals, complete, and the "
            "activities oldest first with ticket or page, fields changed, "
            "attachments added to a ticket (file names), comment text "
            "(shortened) and URL. ticket_source says where the changed "
            "tickets came from: timeline (Trac's timeline filtered by the "
            "account, every ticket it touched) or changetime (a scan of the "
            "tickets changed since the first day, at most 3000, oldest "
            "changes first; complete is false when it was cut). The period "
            "is at most 92 days. Not in the result: Trac "
            "keeps no history of milestone changes, and its XML-RPC gives "
            "wiki attachments without time or author. Under a server "
            "permissions file, the wiki edits (include_wiki, on by "
            "default) also need WIKI_VIEW: without it pass "
            "include_wiki=false, or the call is refused with "
            "permission_denied. User names are compared exactly; "
            "other_case_usernames lists names differing only by case that "
            "have entries in the period. If one of them is the account "
            "meant (Trac may store the signed-in name in lower case), "
            "call again with it as username."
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
                "date_from": {
                    "type": "string",
                    "description": "First day as YYYY-MM-DD (or an ISO date-time), inclusive, in time_zone.",
                },
                "date_to": {
                    "type": "string",
                    "description": "Last day, inclusive; empty means the day of date_from. The period spans at most 92 days.",
                },
                "username": {
                    "type": "string",
                    "description": "Trac user name of the account, case-sensitive; empty means the signed-in account.",
                },
                "time_zone": {
                    "type": "string",
                    "description": "IANA time zone of the days and of the times in the answer (default UTC).",
                    "default": "UTC",
                },
                "include_wiki": {
                    "type": "boolean",
                    "description": "Also list wiki page edits (default true). Under a server permissions file, true (or omitted) also needs WIKI_VIEW; without it pass false.",
                    "default": True,
                },
            },
            "required": ["date_from"],
        },
    ),
]


def _bound(value: str, zone: zoneinfo.ZoneInfo, end: bool) -> datetime:
    """A period bound: a day (its first or last moment) or a date-time."""
    value = value.strip()
    if _DAY.fullmatch(value):
        day = date.fromisoformat(value)
        moment = datetime.combine(
            day, time.max if end else time.min, zone
        )
        return moment.replace(microsecond=999999 if end else 0)
    if value[-1:] in ("Z", "z"):
        # fromisoformat reads "Z" only from Python 3.11.
        value = value[:-1] + "+00:00"
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=zone)


def _to_utc(value: Any) -> datetime | None:
    """A Trac timestamp in UTC.

    Trac's XML-RPC sends DateTime values in UTC without a zone. TracClient
    hands them on as text such as "20261105T08:30:00"; xmlrpc DateTime,
    datetime and unix seconds are read as well.
    """
    match value:
        case str():
            seconds = TracClient._parse_trac_time(value.strip())
            if seconds is None:
                return None
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        case xmlrpc.client.DateTime():
            try:
                parsed = datetime.strptime(
                    value.value, "%Y%m%dT%H:%M:%S"
                )
            except ValueError:
                return None
            return parsed.replace(tzinfo=timezone.utc)
        case datetime():
            return (
                value
                if value.tzinfo
                else value.replace(tzinfo=timezone.utc)
            )
        case int() | float():
            return datetime.fromtimestamp(value, tz=timezone.utc)
    return None


def signed_in_user(client: TracClient) -> str | None:
    """The Trac user name of the account the client acts as, if known.

    Under OIDC it is a claim of the caller's own access token, read without
    checking the signature: it only selects which entries to keep, Trac
    decides what the token may see. With basic auth it is the configured
    user name.
    """
    token = getattr(client.config, "bearer_token", None)
    if token:
        parts = token.split(".")
        if len(parts) == 3:
            try:
                padded = parts[1] + "=" * (-len(parts[1]) % 4)
                claims = json.loads(base64.urlsafe_b64decode(padded))
            except (ValueError, RecursionError):
                return None
            claim = os.environ.get(USER_CLAIM_ENV) or DEFAULT_USER_CLAIM
            name = (
                claims.get(claim) if isinstance(claims, dict) else None
            )
            return name if isinstance(name, str) and name else None
        return None
    name = getattr(client.config, "username", None)
    return name or None


def _changelogs(client: TracClient, ids: list[int]) -> dict[int, list]:
    """``{id: changeLog}`` for each ticket whose change log loaded."""
    return client._batched_multicall(
        ids,
        CHANGELOG_BATCH,
        lambda tid: [
            {"methodName": "ticket.changeLog", "params": [tid]}
        ],
        lambda tid, values: values[0] or [],
        lambda items: client._fetch_each(
            items, client.get_ticket_changelog
        ),
    )


def _timeline_base(client: TracClient) -> str | None:
    """The Trac base URL whose timeline answers as the client's account.

    Only under OIDC: the proxy checks the bearer token on every path below
    the RPC endpoint's instance (``.../login/xmlrpc``). With basic auth the
    usual Apache layout authenticates only ``/login``; ``/timeline`` would
    answer as anonymous, with the tickets anonymous may see, and look
    complete. None then, and the caller scans.
    """
    if not getattr(client.config, "bearer_token", None):
        return None
    url = client.rpc_url.rstrip("/")
    for tail in ("/login/xmlrpc", "/login/rpc", "/xmlrpc", "/rpc"):
        if url.endswith(tail):
            return url[: -len(tail)]
    return url


def _timeline_tickets(
    client: TracClient, user: str, start: datetime, end: datetime
) -> set[int] | None:
    """Tickets with an event of ``user`` in the period, from Trac's timeline.

    The RSS timeline lists ticket creations, updates (with ticket details)
    and attachments with their author; ``authors`` filters them. Requests
    go back from the day after the period in windows of
    TIMELINE_WINDOW_DAYS days. None when a request fails or does not
    return RSS -- then the caller scans instead.
    """
    base = _timeline_base(client)
    if base is None:
        return None
    url = base + "/timeline"
    session = client._get_session()
    # One day of slack on both sides: Trac reads the days in the zone of
    # the account's session.
    first = (start.astimezone(timezone.utc) - timedelta(days=1)).date()
    day = (end.astimezone(timezone.utc) + timedelta(days=1)).date()
    found: set[int] = set()
    while day >= first:
        try:
            response = session.get(
                url,
                params={
                    "format": "rss",
                    "max": "0",
                    "from": day.isoformat(),
                    "daysback": str(TIMELINE_WINDOW_DAYS - 1),
                    "authors": user,
                    "ticket": "on",
                    "ticket_details": "on",
                },
                timeout=(10, client.config.rpc_timeout),
            )
        except requests.RequestException:
            return None
        if (
            response.status_code != 200
            or "<rss" not in response.text[:500]
        ):
            return None
        found.update(
            int(n) for n in _TICKET_LINK.findall(response.text)
        )
        day -= timedelta(days=TIMELINE_WINDOW_DAYS)
    return found


def _collect(
    client: TracClient,
    user: str,
    start: datetime,
    end: datetime,
    include_wiki: bool,
) -> dict[str, Any]:
    """Read and filter; runs in a worker thread."""
    base = client.config.trac_url.rstrip("/")
    # Trac user names are case-sensitive: an entry counts on an exact match.
    # Names that differ only by case are reported, not counted.
    folded = user.casefold()
    others: set[str] = set()
    since = (start.astimezone(timezone.utc) - timedelta(days=1)).date()
    complete = True

    timeline = (
        _timeline_tickets(client, user, start, end)
        if os.environ.get(TIMELINE_ENV, "").strip().lower()
        in ("1", "true", "yes", "on")
        else None
    )
    if timeline is not None:
        source = "timeline"
        ids = sorted(timeline, reverse=True)
    else:
        # Every ticket whose last change is on or after the first day,
        # oldest first: a cut then drops the tickets changed latest, the
        # furthest from a past period. One day of slack: Trac reads the
        # date in the account's zone.
        source = "changetime"
        ids = [
            int(i)
            for i in client.search_tickets(
                f"changetime={since.isoformat()}..&max=0&order=changetime"
            )
            or []
        ]
    if len(ids) > MAX_TICKETS:
        ids = ids[:MAX_TICKETS]
        complete = False
    logs = _changelogs(client, ids)
    if len(logs) < len(ids):
        complete = False

    groups: dict[tuple[int, datetime], dict[str, Any]] = {}
    for tid, log in logs.items():
        for row in log:
            if len(row) < 5 or str(row[1]).casefold() != folded:
                continue
            when = _to_utc(row[0])
            if when is None or not (start <= when <= end):
                continue
            if str(row[1]) != user:
                others.add(str(row[1]))
                continue
            entry = groups.setdefault(
                (tid, when),
                {
                    "time": when,
                    "kind": "ticket_change",
                    "ticket": tid,
                    "fields": [],
                },
            )
            field, new = row[2], row[4]
            if field == "comment":
                text = str(new or "").strip()
                if text:
                    entry["comment"] = text[:COMMENT_CHARS] + (
                        "..." if len(text) > COMMENT_CHARS else ""
                    )
            elif field == "attachment":
                # Trac lists a ticket attachment in the change log with the
                # file name as the new value.
                name = str(new or "").strip()
                if name:
                    entry.setdefault("attachments", []).append(name)
            elif field not in entry["fields"]:
                entry["fields"].append(field)

    # Tickets the account created in the period. "=~" (contains) ignores
    # case, so it also finds the reporters named in other_case_usernames;
    # the reporter of each ticket is then compared. Two days of slack on the
    # end: Trac reads the exclusive bound in the zone of the RPC session.
    created: dict[int, datetime] = {}
    until = (end.astimezone(timezone.utc) + timedelta(days=2)).date()
    query = (
        f"reporter=~{user}&time={since.isoformat()}.."
        f"{until.isoformat()}&max=0"
    )
    created_ids = [int(i) for i in client.search_tickets(query) or []]
    tickets = client.get_tickets(
        sorted(set(created_ids) | {t for t, _ in groups})
    )
    for tid in created_ids:
        got = tickets.get(tid)
        if not got or len(got) < 4 or not isinstance(got[3], dict):
            complete = False
            continue
        reporter = str(got[3].get("reporter", ""))
        if reporter.casefold() != folded:
            continue
        when = _to_utc(got[1])
        if when is None:
            # Another account's ticket does not make the result incomplete.
            complete = complete and reporter != user
        elif start <= when <= end:
            if reporter == user:
                created[tid] = when
            else:
                others.add(reporter)

    activities: list[dict[str, Any]] = []
    for tid, when in created.items():
        activities.append(
            {"time": when, "kind": "ticket_created", "ticket": tid}
        )
    activities.extend(groups.values())
    for item in activities:
        tid = item["ticket"]
        got = tickets.get(tid)
        attrs = (
            got[3]
            if got and len(got) > 3 and isinstance(got[3], dict)
            else {}
        )
        item["summary"] = attrs.get("summary")
        item["url"] = f"{base}/ticket/{tid}"

    if include_wiki:
        wiki, wiki_complete = _wiki_edits(
            client, user, start, end, base, others
        )
        activities.extend(wiki)
        complete = complete and wiki_complete

    activities.sort(key=lambda a: a["time"])
    return {
        "activities": activities,
        "complete": complete,
        "tickets_scanned": len(ids),
        "ticket_source": source,
        "other_case_usernames": sorted(others),
    }


def _wiki_edits(
    client: TracClient,
    user: str,
    start: datetime,
    end: datetime,
    base: str,
    others: set[str],
) -> tuple[list[dict[str, Any]], bool]:
    """Wiki versions the account saved in the period.

    Authors of the period that differ from ``user`` only by case are added
    to ``others``.

    Each round looks at the current version of every open page and reads
    the version before it for all pages that still reach into the period,
    in ``system.multicall`` batches. A page is done at its first version
    before the period; a version that does not load or has no readable time
    ends the page and makes the result incomplete.
    """
    complete = True
    folded = user.casefold()
    changes = (
        client.get_recent_wiki_changes(int(start.timestamp())) or []
    )
    if len(changes) > MAX_WIKI_PAGES:
        # Oldest modification first, an unreadable time last, so that the
        # cut drops the pages modified latest.
        latest = datetime.max.replace(tzinfo=timezone.utc)
        changes = sorted(
            changes,
            key=lambda c: _to_utc(c.get("lastModified")) or latest,
        )
        changes = changes[:MAX_WIKI_PAGES]
        complete = False
    out: list[dict[str, Any]] = []
    current: dict[str, tuple[int, dict[str, Any]]] = {}
    for change in changes:
        name = str(change.get("name") or "")
        version = int(change.get("version") or 0) if name else 0
        if version >= 1:
            current[name] = (version, change)
    for _ in range(MAX_WIKI_VERSIONS):
        wanted_next: list[tuple[str, int]] = []
        for name, (version, info) in current.items():
            when = _to_utc(info.get("lastModified"))
            if when is None:
                complete = False
                continue
            if when < start:
                continue
            author = str(info.get("author", ""))
            if when <= end and author == user:
                out.append(
                    {
                        "time": when,
                        "kind": "wiki_edit",
                        "page": name,
                        "version": version,
                        "comment": info.get("comment") or None,
                        "url": f"{base}/wiki/{name}?version={version}",
                    }
                )
            elif when <= end and author.casefold() == folded:
                others.add(author)
            if version > 1:
                wanted_next.append((name, version - 1))
        if not wanted_next:
            return out, complete
        got = client._batched_multicall(
            wanted_next,
            WIKI_BATCH,
            lambda item: [
                {
                    "methodName": "wiki.getPageInfoVersion",
                    "params": list(item),
                }
            ],
            lambda item, values: values[0],
            lambda items: client._fetch_each(
                items, lambda item: client.get_wiki_page_info(*item)
            ),
        )
        current = {
            name: (version, info)
            for (name, version), info in got.items()
            if isinstance(info, dict)
        }
        if len(current) < len(wanted_next):
            complete = False
    # Pages that still reach into the period after MAX_WIKI_VERSIONS.
    return out, complete and not current


async def _handle_user_activity(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle user_activity."""
    try:
        zone = zoneinfo.ZoneInfo(args.get("time_zone") or "UTC")
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return build_error_response(
            "validation_error",
            f"unknown time_zone {args.get('time_zone')!r}",
            "Pass an IANA time zone such as Europe/Berlin.",
        )
    date_from = str(args.get("date_from") or "")
    try:
        start = _bound(date_from, zone, end=False)
        end = _bound(
            str(args.get("date_to") or date_from), zone, end=True
        )
    except ValueError:
        return build_error_response(
            "validation_error",
            "date_from and date_to must be YYYY-MM-DD or ISO date-times",
            "Pass e.g. date_from=2026-11-05.",
        )
    if end < start:
        return build_error_response(
            "validation_error",
            "date_to lies before date_from",
            "Swap the two dates.",
        )
    if end - start >= timedelta(days=MAX_PERIOD_DAYS):
        return build_error_response(
            "validation_error",
            f"the period is longer than {MAX_PERIOD_DAYS} days",
            "Split it into several calls of at most "
            f"{MAX_PERIOD_DAYS} days.",
        )
    try:
        # The bounds go back and ahead a few days; a date at the edge of
        # the calendar has no such day.
        (start - timedelta(days=2)).astimezone(timezone.utc)
        (end + timedelta(days=2)).astimezone(timezone.utc)
        start.timestamp()
    except (OverflowError, ValueError, OSError):
        return build_error_response(
            "validation_error",
            "date_from or date_to lies outside the supported range",
            "Pass a day such as 2026-11-05.",
        )
    user = str(args.get("username") or "").strip() or signed_in_user(
        client
    )
    if user and _QUERY_CHARS.search(user):
        return build_error_response(
            "validation_error",
            f"username {user!r} contains a character Trac queries treat "
            "as syntax (| & = \\ ! ~ ^ $)",
            "Pass the plain Trac user name.",
        )
    if not user:
        return build_error_response(
            "validation_error",
            "the signed-in account is not known",
            "Pass username.",
        )

    found = await run_sync(
        _collect,
        client,
        user,
        start,
        end,
        # Only True or omitted, the values the registry's WIKI_VIEW
        # check refuses (#322), so a non-boolean fails closed.
        args.get("include_wiki", True) is True,
    )
    activities = found["activities"]
    totals: dict[str, int] = {}
    for item in activities:
        totals[item["kind"]] = totals.get(item["kind"], 0) + 1
    comments = sum(
        1
        for a in activities
        if a["kind"] == "ticket_change" and a.get("comment")
    )
    tickets = len({a["ticket"] for a in activities if "ticket" in a})
    complete = found["complete"]
    if len(activities) > MAX_ACTIVITIES:
        # The counts above cover every activity; the list is cut.
        activities = activities[:MAX_ACTIVITIES]
        complete = False
    for item in activities:
        item["time"] = (
            item["time"].astimezone(zone).isoformat(timespec="seconds")
        )
    result = {
        "username": user,
        "other_case_usernames": found["other_case_usernames"],
        "period": {
            "from": start.isoformat(timespec="seconds"),
            "to": end.isoformat(timespec="seconds"),
        },
        "tickets_scanned": found["tickets_scanned"],
        "ticket_source": found["ticket_source"],
        "total": sum(totals.values()),
        "by_kind": totals,
        "comments": comments,
        "tickets": tickets,
        "complete": complete,
        "activities": activities,
    }

    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text", text=json.dumps(result, ensure_ascii=False)
            )
        ],
        structured_content=result,
    )


USER_ACTIVITY_SPECS: list[ToolSpec] = [
    ToolSpec(
        tool=USER_ACTIVITY_TOOLS[0],
        permissions=frozenset({"TICKET_VIEW"}),
        handler=_handle_user_activity,
        # Trac /trac_mcp_server #322: the wiki half lists page names,
        # versions, times and change comments, which is WIKI_VIEW data.
        argument_permissions={
            ("include_wiki", True): frozenset({"WIKI_VIEW"}),
        },
    ),
]
