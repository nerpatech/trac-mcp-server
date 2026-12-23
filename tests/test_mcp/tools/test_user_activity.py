"""Tests for user_activity: what one account did in a period."""

import asyncio
import base64
import json
import sys
import threading
import xmlrpc.client
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
import requests

from trac_mcp_server.mcp.tools import user_activity
from trac_mcp_server.mcp.tools.user_activity import (
    USER_ACTIVITY_SPECS,
    signed_in_user,
)

HANDLER = USER_ACTIVITY_SPECS[0].handler


# TracClient hands dateTime.iso8601 values on as text; other clients give
# xmlrpc DateTime objects. The fake client builds its data with `stamp`.
STAMPS = {"text": str, "xmlrpc": xmlrpc.client.DateTime}
stamp = STAMPS["text"]


def dt(text):
    return stamp(text)


@pytest.fixture(params=sorted(STAMPS))
def stamps(request, monkeypatch):
    monkeypatch.setattr(
        sys.modules[__name__], "stamp", STAMPS[request.param]
    )


def jwt(claims):
    body = (
        base64.urlsafe_b64encode(json.dumps(claims).encode())
        .decode()
        .rstrip("=")
    )
    return f"e30.{body}.sig"


class FakeClient:
    """Two tickets changed on 2026-11-05 (Europe/Berlin), one later again."""

    def __init__(self, bearer_token=None, username=None):
        self.config = SimpleNamespace(
            trac_url="http://trac.example/trac",
            bearer_token=bearer_token,
            username=username,
        )
        self.queries = []
        self.wiki_batches = []
        self.missing_tickets = set()
        self.logs = {
            # Changed by alice on the day, then by bob a week later: a
            # changetime query for the day misses it.
            7: [
                [
                    dt("20261105T08:30:00"),
                    "alice",
                    "status",
                    "new",
                    "accepted",
                    1,
                ],
                [
                    dt("20261105T08:30:00"),
                    "alice",
                    "comment",
                    "1",
                    "Looks good, taking it.",
                    1,
                ],
                # An attachment: the change log has the file name as new value.
                [
                    dt("20261105T09:00:00"),
                    "alice",
                    "attachment",
                    None,
                    "trace.log",
                    0,
                ],
                [
                    dt("20261112T10:00:00"),
                    "bob",
                    "comment",
                    "2",
                    "done",
                    1,
                ],
            ],
            # Before the day (UTC 23:30 on 04.11 is 00:30 on 05.11 in Berlin)
            # and after it.
            9: [
                [
                    dt("20261104T22:59:59"),
                    "alice",
                    "priority",
                    "minor",
                    "major",
                    1,
                ],
                [
                    dt("20261104T23:30:00"),
                    "alice",
                    "milestone",
                    "",
                    "m1",
                    1,
                ],
                [
                    dt("20261105T23:00:00"),
                    "alice",
                    "comment",
                    "3",
                    "next day",
                    1,
                ],
            ],
        }

    def search_tickets(self, query):
        self.queries.append(query)
        if query.startswith("changetime="):
            return [7, 9]
        if query.lower().startswith("reporter=~alice"):
            # "contains": also a ticket of another reporter.
            return [11, 12, 13]
        return []

    def _batched_multicall(
        self, items, batch_size, calls_for, decode, fetch_singly
    ):
        if items and isinstance(items[0], tuple):
            self.wiki_batches.append(list(items))
            out = {}
            for item in items:
                try:
                    out[item] = decode(
                        item, [self.get_wiki_page_info(*item)]
                    )
                except (KeyError, xmlrpc.client.Fault):
                    pass
            return out
        return {
            i: decode(i, [self.logs[i]])
            for i in items
            if i in self.logs
        }

    def _fetch_each(self, items, read_one):
        return {i: read_one(i) for i in items}

    def get_ticket_changelog(self, tid):
        return self.logs[tid]

    def get_tickets(self, ids):
        created = {
            7: dt("20260101T00:00:00"),
            9: dt("20260101T00:00:00"),
            11: dt("20261105T14:00:00"),
            12: dt("20261106T14:00:00"),
            13: dt("20261105T15:00:00"),
        }
        reporter = {11: "alice", 12: "alice", 13: "malice"}
        return {
            i: [
                i,
                created[i],
                created[i],
                {
                    "summary": f"Ticket {i}",
                    "reporter": reporter.get(i, "carol"),
                },
            ]
            for i in ids
            if i not in self.missing_tickets
        }

    def get_recent_wiki_changes(self, since):
        return [
            {
                "name": "Guide",
                "author": "bob",
                "version": 3,
                "lastModified": dt("20261106T09:00:00"),
            }
        ]

    def get_wiki_page_info(self, name, version):
        return {
            2: {
                "name": name,
                "author": "alice",
                "version": 2,
                "lastModified": dt("20261105T12:00:00"),
                "comment": "typo",
            },
            1: {
                "name": name,
                "author": "alice",
                "version": 1,
                "lastModified": dt("20261001T12:00:00"),
            },
        }[version]


def call(client, **args):
    result = asyncio.run(HANDLER(client, args))
    return result.structured_content


def test_activities_of_one_day(stamps):
    client = FakeClient()
    out = call(
        client,
        date_from="2026-11-05",
        username="alice",
        time_zone="Europe/Berlin",
    )
    assert out["username"] == "alice"
    assert out["complete"] is True
    assert out["by_kind"] == {
        "ticket_created": 1,
        "ticket_change": 3,
        "wiki_edit": 1,
    }
    assert out["comments"] == 1
    kinds = [
        (a["kind"], a.get("ticket"), a.get("page"))
        for a in out["activities"]
    ]
    assert kinds == [
        ("ticket_change", 9, None),
        ("ticket_change", 7, None),
        ("ticket_change", 7, None),
        ("wiki_edit", None, "Guide"),
        ("ticket_created", 11, None),
    ]
    first, second = out["activities"][0], out["activities"][1]
    assert first["time"] == "2026-11-05T00:30:00+01:00" and first[
        "fields"
    ] == ["milestone"]
    assert (
        second["fields"] == ["status"]
        and second["comment"] == "Looks good, taking it."
    )
    assert second["url"] == "http://trac.example/trac/ticket/7"
    assert second["summary"] == "Ticket 7"
    attached = out["activities"][2]
    assert attached["time"] == "2026-11-05T10:00:00+01:00"
    assert (
        attached["attachments"] == ["trace.log"]
        and attached["fields"] == []
    )
    assert "attachments" not in second
    assert out["activities"][3]["version"] == 2
    # The query reaches back one day and has no upper bound.
    assert (
        client.queries[0]
        == "changetime=2026-11-03..&max=0&order=changetime"
    )
    # Created tickets: "contains", two days past the end; the reporter of
    # each ticket is compared afterwards (13 is "malice").
    assert (
        client.queries[1]
        == "reporter=~alice&time=2026-11-03..2026-11-07&max=0"
    )
    # The wiki walk reads one version per page and round, batched.
    assert client.wiki_batches == [[("Guide", 2)], [("Guide", 1)]]
    assert out["ticket_source"] == "changetime"


RSS = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>Trac</title>
<item><title>Ticket #7 updated</title>
<link>http://tl/trac-api/ticket/7#comment:1</link></item>
<item><title>Ticket #9 updated</title>
<link>http://tl/trac-api/ticket/9#comment:3</link></item>
</channel></rss>"""


class FakeSession:
    def __init__(self, status=200, text=RSS):
        self.status, self.text, self.calls = status, text, []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        return SimpleNamespace(status_code=self.status, text=self.text)


def timeline_client(session):
    client = FakeClient(
        bearer_token=jwt({"preferred_username": "alice"})
    )
    client.config.rpc_timeout = 30
    client.rpc_url = "http://tl/trac-api/login/xmlrpc"
    client._get_session = lambda: session
    return client


def test_tickets_from_the_timeline(monkeypatch):
    monkeypatch.setenv("TRAC_MCP_ACTIVITY_TIMELINE", "true")
    session = FakeSession()
    client = timeline_client(session)
    out = call(
        client,
        date_from="2026-11-05",
        time_zone="Europe/Berlin",
        include_wiki=False,
    )
    assert out["ticket_source"] == "timeline"
    assert out["tickets_scanned"] == 2
    assert out["by_kind"] == {"ticket_created": 1, "ticket_change": 3}
    # No scan of every changed ticket; only the query for created tickets.
    assert not [
        q for q in client.queries if q.startswith("changetime=")
    ]
    url, params = session.calls[0]
    assert url == "http://tl/trac-api/timeline"
    assert params["authors"] == "alice"
    assert params["format"] == "rss" and params["max"] == "0"
    assert params["ticket"] == "on" and params["ticket_details"] == "on"
    # One window from the day after the period reaches the day before it.
    assert params["from"] == "2026-11-06" and len(session.calls) == 1


def test_long_period_takes_several_timeline_windows(monkeypatch):
    monkeypatch.setenv("TRAC_MCP_ACTIVITY_TIMELINE", "true")
    session = FakeSession()
    call(
        timeline_client(session),
        date_from="2026-08-06",
        date_to="2026-11-05",
        time_zone="Europe/Berlin",
        include_wiki=False,
    )
    froms = [params["from"] for _, params in session.calls]
    assert froms[0] == "2026-11-06"
    # The last window reaches the day before the period (2026-08-04 UTC).
    assert froms[-1] <= "2026-09-02" and len(froms) == 4
    assert all(int(p["daysback"]) < 90 for _, p in session.calls)


@pytest.mark.parametrize(
    "session",
    [FakeSession(status=403), FakeSession(text="<html>login</html>")],
)
def test_timeline_failure_falls_back_to_the_scan(monkeypatch, session):
    monkeypatch.setenv("TRAC_MCP_ACTIVITY_TIMELINE", "true")
    client = timeline_client(session)
    out = call(
        client,
        date_from="2026-11-05",
        time_zone="Europe/Berlin",
        include_wiki=False,
    )
    assert out["ticket_source"] == "changetime"
    assert client.queries[0].startswith("changetime=")
    assert out["by_kind"]["ticket_change"] == 3


def test_timeline_unused_without_the_setting(monkeypatch):
    monkeypatch.delenv("TRAC_MCP_ACTIVITY_TIMELINE", raising=False)
    session = FakeSession()
    out = call(
        timeline_client(session),
        date_from="2026-11-05",
        time_zone="Europe/Berlin",
        include_wiki=False,
    )
    assert out["ticket_source"] == "changetime" and session.calls == []


def test_signed_in_user_from_token_claim():
    client = FakeClient(
        bearer_token=jwt({"preferred_username": "alice", "sub": "x"})
    )
    out = call(
        client,
        date_from="2026-11-05",
        time_zone="Europe/Berlin",
        include_wiki=False,
    )
    assert out["username"] == "alice"
    assert "wiki_edit" not in out["by_kind"]
    assert signed_in_user(FakeClient(username="carol")) == "carol"
    assert signed_in_user(FakeClient(bearer_token="opaque")) is None


def test_unknown_user_and_bad_dates():
    client = FakeClient(bearer_token="opaque")
    for args in (
        {"date_from": "2026-11-05"},
        {"date_from": "05.11.2026", "username": "alice"},
        {
            "date_from": "2026-11-06",
            "date_to": "2026-11-05",
            "username": "alice",
        },
        {
            "date_from": "2026-11-05",
            "username": "alice",
            "time_zone": "Mars/Base",
        },
    ):
        result = asyncio.run(HANDLER(client, args))
        assert result.is_error, args


@pytest.mark.parametrize(
    ("value", "wiki"),
    [
        (True, True),
        (False, False),
        (None, False),
        (0, False),
        ("false", False),
    ],
)
def test_only_true_or_omitted_include_wiki_lists_wiki_edits(
    stamps, value, wiki
):
    """The handler reads include_wiki as the registry's WIKI_VIEW check
    does: only True (or omitted) turns the wiki half on, so a value that
    escaped schema validation fails closed (Trac /trac_mcp_server #322)."""
    out = call(
        FakeClient(),
        date_from="2026-11-05",
        username="alice",
        time_zone="Europe/Berlin",
        include_wiki=value,
    )
    assert ("wiki_edit" in out["by_kind"]) is wiki


def test_timeline_unused_with_basic_auth(monkeypatch):
    """/timeline answers as anonymous behind the usual basic-auth layout."""
    monkeypatch.setenv("TRAC_MCP_ACTIVITY_TIMELINE", "true")
    session = FakeSession()
    client = FakeClient(username="alice")
    client.config.rpc_timeout = 30
    client.rpc_url = "http://trac.example/trac/login/rpc"
    client._get_session = lambda: session
    out = call(client, date_from="2026-11-05", include_wiki=False)
    assert out["ticket_source"] == "changetime" and session.calls == []


class _TimelineHandler(BaseHTTPRequestHandler):
    """A Trac stand-in: RSS for a bearer token, a login page otherwise."""

    requests_seen: list = []

    def do_GET(self):
        parts = urlsplit(self.path)
        type(self).requests_seen.append(
            (
                parts.path,
                parse_qs(parts.query),
                self.headers.get("Authorization"),
            )
        )
        if (self.headers.get("Authorization") or "").startswith(
            "Bearer "
        ):
            body, kind = RSS.encode(), "application/rss+xml"
        else:
            body, kind = b"<html>login</html>", "text/html"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def trac_http():
    _TimelineHandler.requests_seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TimelineHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("token", [True, False], ids=["bearer", "none"])
def test_timeline_against_a_local_http_server(
    monkeypatch, trac_http, token
):
    monkeypatch.setenv("TRAC_MCP_ACTIVITY_TIMELINE", "true")
    session = requests.Session()
    bearer = jwt({"preferred_username": "alice"})
    if token:
        session.headers["Authorization"] = f"Bearer {bearer}"
    client = timeline_client(session)
    client.rpc_url = trac_http + "/trac-api/login/xmlrpc"
    out = call(
        client,
        date_from="2026-11-05",
        time_zone="Europe/Berlin",
        include_wiki=False,
    )
    ((path, query, _),) = _TimelineHandler.requests_seen
    assert path == "/trac-api/timeline"
    assert query["authors"] == ["alice"] and query["format"] == ["rss"]
    # Without the token the server answers a login page: the tool scans.
    assert out["ticket_source"] == (
        "timeline" if token else "changetime"
    )
    assert out["by_kind"]["ticket_change"] == 3
    session.close()


def test_period_and_dates_out_of_range():
    client = FakeClient()
    for args in (
        {"date_from": "2026-01-01", "date_to": "2026-04-03"},
        {"date_from": "0001-01-01"},
        {"date_from": "9999-12-31"},
    ):
        result = asyncio.run(
            HANDLER(client, {**args, "username": "alice"})
        )
        assert result.is_error, args
        assert "validation_error" in result.content[0].text, args
    # 92 days pass, 93 do not.
    ok = call(
        client,
        date_from="2026-08-06",
        date_to="2026-11-05",
        username="alice",
    )
    too_long = asyncio.run(
        HANDLER(
            client,
            {
                "date_from": "2026-08-05",
                "date_to": "2026-11-05",
                "username": "alice",
            },
        )
    )
    assert too_long.is_error
    assert ok["username"] == "alice"


@pytest.mark.parametrize(
    "name",
    [
        "alice|bob",
        "!alice",
        "~alice",
        "^alice",
        "alice$",
        "a&b=c",
        "a\\b",
    ],
)
def test_username_with_query_syntax_is_refused(name):
    client = FakeClient()
    result = asyncio.run(
        HANDLER(client, {"date_from": "2026-11-05", "username": name})
    )
    assert result.is_error and client.queries == []


def case_client():
    """``alice`` and names differing from it only by case, one per source:
    ``Alice`` in a change log, ``ALice`` as a reporter, ``aliCe`` as a wiki
    author; ``ALICE`` only outside the period, and ``malice``."""
    client = FakeClient()
    inside = "20261105T10:00:00"
    outside = "20261101T10:00:00"
    client.logs = {
        7: [
            [dt(when), author, "priority", "minor", "major", 1]
            for when, author in (
                (inside, "alice"),
                (inside, "Alice"),
                (inside, "malice"),
                (outside, "ALICE"),
            )
        ],
        9: [],
    }
    tickets = {
        11: ("alice", inside),
        12: ("Alice", inside),
        13: ("ALice", inside),
        14: ("malice", inside),
        15: ("ALICE", outside),
    }

    def search_tickets(query):
        if query.startswith("changetime="):
            return [7, 9]
        # "=~" contains, case ignored: every one of these reporters.
        return sorted(tickets)

    def get_tickets(ids):
        out = {}
        for i in ids:
            reporter, created = tickets.get(
                i, ("carol", "20260101T00:00:00")
            )
            out[i] = [
                i,
                dt(created),
                dt(created),
                {"summary": f"Ticket {i}", "reporter": reporter},
            ]
        return out

    client.search_tickets = search_tickets
    client.get_tickets = get_tickets
    client.get_recent_wiki_changes = lambda since: [
        {
            "name": f"Page{author}",
            "author": author,
            "version": 1,
            "lastModified": dt(when),
        }
        for author, when in (
            ("alice", inside),
            ("Alice", inside),
            ("aliCe", inside),
            ("malice", inside),
            ("ALICE", outside),
        )
    ]
    return client


def own_entries(out):
    return sorted(
        (a["kind"], a.get("ticket") or a.get("page"))
        for a in out["activities"]
    )


@pytest.mark.parametrize(
    ("user", "created", "others"),
    [
        ("alice", 11, ["ALice", "Alice", "aliCe"]),
        ("Alice", 12, ["ALice", "aliCe", "alice"]),
    ],
)
def test_user_names_differing_by_case_are_separate_accounts(
    stamps, user, created, others
):
    out = call(case_client(), date_from="2026-11-05", username=user)
    assert own_entries(out) == [
        ("ticket_change", 7),
        ("ticket_created", created),
        ("wiki_edit", f"Page{user}"),
    ]
    assert out["username"] == user
    assert out["total"] == 3 and out["complete"] is True
    assert out["other_case_usernames"] == others


def test_without_wiki_the_wiki_only_variants_are_not_named():
    out = call(
        case_client(),
        date_from="2026-11-05",
        username="alice",
        include_wiki=False,
    )
    assert out["other_case_usernames"] == ["ALice", "Alice"]


def test_a_name_in_the_wrong_case_names_the_stored_one():
    out = call(
        FakeClient(),
        date_from="2026-11-05",
        username="Alice",
        time_zone="Europe/Berlin",
    )
    assert out["total"] == 0 and out["activities"] == []
    assert out["other_case_usernames"] == ["alice"]


def test_a_signed_in_name_in_another_case_names_the_stored_one():
    """With [trac] ignore_auth_case Trac stores the claim's Alice as alice."""
    client = FakeClient(
        bearer_token=jwt({"preferred_username": "Alice"})
    )
    out = call(
        client, date_from="2026-11-05", time_zone="Europe/Berlin"
    )
    assert out["username"] == "Alice" and out["total"] == 0
    assert out["other_case_usernames"] == ["alice"]


@pytest.mark.parametrize(
    ("name", "complete"), [("alice", False), ("Alice", True)]
)
def test_unreadable_creation_time_counts_for_the_exact_name_only(
    name, complete
):
    client = FakeClient()
    client.logs = {}
    client.search_tickets = lambda query: (
        [11] if query.startswith("reporter=") else []
    )
    client.get_tickets = lambda ids: {
        i: [i, "garbage", "garbage", {"reporter": "alice"}] for i in ids
    }
    out = call(
        client,
        date_from="2026-11-05",
        username=name,
        include_wiki=False,
    )
    assert out["total"] == 0 and out["complete"] is complete


def test_no_other_case_names_is_an_empty_list():
    out = call(
        FakeClient(),
        date_from="2026-11-05",
        username="alice",
        time_zone="Europe/Berlin",
    )
    assert out["other_case_usernames"] == []


def cut_wiki_client(changes):
    """Recent changes as given (Trac answers newest first), one version
    each, by alice."""
    client = FakeClient()
    client.get_recent_wiki_changes = lambda since: [
        {
            "name": name,
            "author": "alice",
            "version": 1,
            "lastModified": dt(when),
        }
        for name, when in changes
    ]
    return client


@pytest.mark.parametrize(
    ("cap", "changes"),
    [
        (
            2,
            [
                ("Newest", "20261201T09:00:00"),
                ("Newer", "20261120T09:00:00"),
                ("InPeriod", "20261105T12:00:00"),
            ],
        ),
        # A page whose time does not read is cut before a readable one.
        (
            1,
            [
                ("Broken", "garbage"),
                ("InPeriod", "20261105T12:00:00"),
            ],
        ),
    ],
    ids=["newest-cut", "unreadable-cut"],
)
def test_wiki_page_cut_drops_the_pages_modified_latest(
    monkeypatch, cap, changes
):
    monkeypatch.setattr(user_activity, "MAX_WIKI_PAGES", cap)
    out = call(
        cut_wiki_client(changes),
        date_from="2026-11-05",
        username="alice",
    )
    pages = [
        a["page"] for a in out["activities"] if a["kind"] == "wiki_edit"
    ]
    assert pages == ["InPeriod"]
    assert out["complete"] is False


def test_created_ticket_that_did_not_load_is_incomplete():
    client = FakeClient()
    client.missing_tickets = {11}
    out = call(
        client,
        date_from="2026-11-05",
        username="alice",
        time_zone="Europe/Berlin",
        include_wiki=False,
    )
    assert "ticket_created" not in out["by_kind"]
    assert out["complete"] is False


@pytest.mark.parametrize("broken", ["fault", "time"])
def test_wiki_version_that_did_not_load_is_incomplete(broken):
    client = FakeClient()
    pages = client.get_wiki_page_info

    def info(name, version):
        if version == 1:
            if broken == "fault":
                raise xmlrpc.client.Fault(1, "no")
            return {
                "name": name,
                "author": "x",
                "lastModified": "garbage",
            }
        return pages(name, version)

    client.get_wiki_page_info = info
    out = call(
        client,
        date_from="2026-11-05",
        username="alice",
        time_zone="Europe/Berlin",
    )
    assert out["by_kind"]["wiki_edit"] == 1
    assert out["complete"] is False


def test_counts_cover_every_activity_when_the_list_is_cut(monkeypatch):
    monkeypatch.setattr(user_activity, "MAX_ACTIVITIES", 2)
    out = call(
        FakeClient(),
        date_from="2026-11-05",
        username="alice",
        time_zone="Europe/Berlin",
        include_wiki=False,
    )
    assert len(out["activities"]) == 2 and out["complete"] is False
    assert out["total"] == 4
    # Tickets 7, 9 and 11, though the list kept only 9 and 7.
    assert out["tickets"] == 3


@pytest.mark.parametrize("suffix", ["Z", "z"])
def test_a_bound_ending_in_z_is_utc(suffix):
    # datetime.fromisoformat reads "Z" only from Python 3.11 (#348).
    bound = user_activity._bound(
        f"2026-11-05T08:30:00{suffix}", ZoneInfo("Europe/Berlin"), False
    )
    assert bound == datetime(2026, 11, 5, 8, 30, tzinfo=timezone.utc)
