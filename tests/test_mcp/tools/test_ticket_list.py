"""Tests for ticket_check_list."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from trac_mcp_server.core.client import TracClient
from trac_mcp_server.mcp.tools.ticket_list import (
    _handle_check_list,
    parse_terms,
    word_match,
)


async def _direct(func, *args, **kwargs):
    return func(*args, **kwargs)


FIELDS = [
    {"name": "summary", "type": "text", "label": "Summary"},
    {"name": "description", "type": "textarea", "label": "Description"},
    {
        "name": "keywords",
        "type": "text",
        "format": "list",
        "label": "Keywords",
    },
    {"name": "status", "type": "select", "label": "Status"},
]


def _client(
    tickets: dict[int, dict], search=None, fields=None
) -> MagicMock:
    """A TracClient mock: search_tickets answers an id=1|2 query with the
    ids that exist (or calls ``search``), get_ticket returns the attrs,
    get_tickets answers a batch by calling get_ticket per id and leaving
    out the ids that raise (as the real one does), get_ticket_fields
    returns ``fields`` (default FIELDS)."""
    client = MagicMock(spec=TracClient)
    client.get_ticket_fields.return_value = (
        FIELDS if fields is None else fields
    )

    def search_tickets(query):
        if search is not None:
            return search(query)
        ids = query.split("&")[0].removeprefix("id=").split("|")
        return [int(i) for i in ids if int(i) in tickets]

    client.config = MagicMock(trac_url="https://trac.example/proj/")
    client.search_tickets.side_effect = search_tickets
    client.get_ticket.side_effect = lambda tid: [
        tid,
        None,
        None,
        tickets[tid],
    ]

    def get_tickets(ids):
        out = {}
        for tid in ids:
            try:
                out[tid] = client.get_ticket(tid)
            except Exception:
                pass
        return out

    client.get_tickets.side_effect = get_tickets
    return client


def _run(client, args):
    with (
        patch(
            "trac_mcp_server.mcp.tools.ticket_list.run_sync", _direct
        ),
        patch(
            "trac_mcp_server.mcp.tools.ticket_list.run_sync_limited",
            _direct,
        ),
    ):
        return asyncio.run(_handle_check_list(client, args))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1, 2;3\n4", ["1", "2", "3", "4"]),
        ('["a, b", "c"]', ["a, b", "c"]),
        (["x", "X", " y "], ["x", "y"]),
        ("[not json", ["[not json"]),
        ("[]", []),
        ("[ ]", []),
        (None, []),
    ],
)
def test_parse_terms(raw, expected):
    assert parse_terms(raw) == expected


def test_word_match_is_whole_word():
    assert word_match("ABC-12", "see ABC-12 for details")
    assert not word_match("ABC-12", "see ABC-123 for details")


def test_ids_found_missing_and_invalid():
    client = _client(
        {
            1: {"summary": "First", "status": "new"},
            3: {"summary": "Third", "status": "closed"},
        }
    )

    result = _run(
        client, {"values": "#1, 2, 3, abc"}
    ).structured_content

    assert result["values_checked"] == 4
    assert result["found_count"] == 2
    assert result["missing"] == ["2"]
    assert result["not_a_ticket_number"] == ["abc"]
    assert result["found"]["#1"] == {
        "id": 1,
        "summary": "First",
        "status": "new",
        "url": "https://trac.example/proj/ticket/1",
    }
    assert result["failed_ids"] == []
    client.search_tickets.assert_called_once_with("id=1|2|3&max=0")


def test_ids_only_missing_skips_details_and_applies_scope():
    client = _client({1: {"summary": "First"}})

    result = _run(
        client,
        {
            "values": "1,2",
            "only_missing": True,
            "query": "status!=closed",
        },
    ).structured_content

    assert result["missing"] == ["2"]
    assert "found" not in result
    client.get_ticket.assert_not_called()
    client.search_tickets.assert_called_once_with(
        "id=1|2&max=0&status!=closed"
    )


def test_text_matches_whole_words_only():
    tickets = {
        5: {"summary": "Login fails", "status": "new"},
        6: {"summary": "Logins are slow", "status": "new"},
    }
    queries = []

    def search(query):
        queries.append(query)
        return [5, 6]

    client = _client(tickets, search)

    result = _run(
        client, {"values": "login, export", "match_field": "summary"}
    ).structured_content

    assert result["missing"] == ["export"]
    assert [hit["id"] for hit in result["found"]["login"]] == [5]
    assert queries == ["summary~=login|export&max=0"]


def _text_queries(values, match_field="keywords", tickets=None):
    """Run a text-mode call; return the queries sent and the result."""
    queries = []

    def search(query):
        queries.append(query)
        return []

    result = _run(
        _client(tickets or {}, search),
        {"values": values, "match_field": match_field},
    )
    return queries, result.structured_content


def test_text_query_escapes_separators():
    queries, _ = _text_queries("a|b&c")

    assert queries == [r"keywords~=a\|b\&c&max=0"]


def test_text_query_searches_the_longest_word_of_a_phrase():
    queries, _ = _text_queries("foo bar-baz")

    assert queries == ["keywords~=bar-baz&max=0"]


def test_text_query_terms_do_not_merge_across_a_backslash():
    queries, _ = _text_queries("x\\y, z")

    assert queries == ["keywords~=x|z&max=0"]


def test_text_query_strips_leading_minus_from_the_needle():
    queries, _ = _text_queries("-foo")

    assert queries == ["keywords~=foo&max=0"]


def test_text_query_needle_splits_on_quotes():
    queries, _ = _text_queries('"ab" c')

    assert queries == ["keywords~=ab&max=0"]


def test_text_query_non_list_field_searches_the_whole_phrase():
    queries, _ = _text_queries("disk quota exceeded", "summary")

    assert queries == ["summary~=disk quota exceeded&max=0"]


def test_text_query_non_list_field_keeps_quotes_and_dashes():
    queries, _ = _text_queries('-foo "bar"', "summary")

    assert queries == ['summary~=-foo "bar"&max=0']


def test_text_query_non_list_field_splits_only_on_a_backslash():
    queries, _ = _text_queries("x\\y, z", "summary")

    assert queries == ["summary~=x|z&max=0"]


def test_text_query_non_list_field_escapes_separators():
    queries, _ = _text_queries("a|b c&d", "description")

    assert queries == [r"description~=a\|b c\&d&max=0"]


@pytest.mark.parametrize(
    ("match_field", "value", "needle"),
    [
        ("keywords", "ab$USERcde", "cde"),
        ("summary", "ab$USERcde", "cde"),
        ("summary", "ab cd$USERe", "ab cd"),
    ],
)
def test_text_query_treats_user_as_a_separator(
    match_field, value, needle
):
    queries, _ = _text_queries(value, match_field)

    assert queries == [f"{match_field}~={needle}&max=0"]


@pytest.mark.parametrize("match_field", ["keywords", "summary"])
def test_a_term_that_is_only_user_is_unsearchable(match_field):
    queries, result = _text_queries("$USER", match_field)

    assert queries == []
    assert result["unsearchable"] == ["$USER"]


@pytest.mark.parametrize("term", ["\\", "-", '""', "- -"])
def test_unsearchable_terms_are_reported_not_queried(term):
    queries, result = _text_queries(f"{term}")

    assert queries == []
    assert result["unsearchable"] == [term]
    assert result["missing"] == []
    assert result["missing_count"] == 0


def test_unsearchable_key_is_omitted_when_empty():
    _, result = _text_queries("abc")

    assert "unsearchable" not in result


def test_unsearchable_terms_leave_the_others_queried():
    queries, result = _text_queries("abc; \\")

    assert queries == ["keywords~=abc&max=0"]
    assert result["unsearchable"] == ["\\"]
    assert result["missing"] == ["abc"]


def test_term_with_a_pipe_is_found_end_to_end():
    tickets = {7: {"summary": "uses foo|bar here"}}
    queries = []

    def search(query):
        queries.append(query)
        return [7]

    result = _run(
        _client(tickets, search),
        {"values": "foo|bar", "match_field": "summary"},
    ).structured_content

    assert queries == [r"summary~=foo\|bar&max=0"]
    assert [hit["id"] for hit in result["found"]["foo|bar"]] == [7]
    assert result["missing"] == []


@pytest.mark.parametrize(
    "match_field",
    [
        "summary~=x&owner",
        "a b",
        "1x",
        "x-y",
        "summary=",
        "x|y",
        "summary\n",
    ],
)
def test_match_field_must_be_a_field_name(match_field):
    client = _client({})

    result = _run(client, {"values": "x", "match_field": match_field})

    assert result.is_error
    assert "validation_error" in result.content[0].text
    assert "match_field" in result.content[0].text
    client.search_tickets.assert_not_called()
    client.get_ticket_fields.assert_not_called()


@pytest.mark.parametrize(
    "match_field", ["nosuch", "status", "Summary", "id2", "SUMMARY"]
)
def test_match_field_must_be_a_text_field_of_the_instance(match_field):
    client = _client({})

    result = _run(client, {"values": "x", "match_field": match_field})

    assert result.is_error
    text = result.content[0].text
    assert "validation_error" in text
    assert f"'{match_field}'" in text
    assert "summary, description, keywords" in text
    assert "status" not in text.split("Action:")[1]
    client.search_tickets.assert_not_called()


def test_match_field_accepts_a_custom_text_field():
    fields = [*FIELDS, {"name": "ref", "type": "text", "custom": True}]
    client = _client({}, lambda q: [], fields)

    result = _run(client, {"values": "x", "match_field": "ref"})

    assert not result.is_error
    client.search_tickets.assert_called_once_with("ref~=x&max=0")


def test_get_ticket_fields_error_propagates():
    client = _client({})
    client.get_ticket_fields.side_effect = RuntimeError("no fields")

    with pytest.raises(RuntimeError, match="no fields"):
        _run(client, {"values": "x", "match_field": "summary"})


def test_id_mode_does_not_load_the_field_list():
    client = _client({1: {"summary": "One"}})

    _run(client, {"values": "1"})

    client.get_ticket_fields.assert_not_called()


@pytest.mark.parametrize(
    ("query", "key"),
    [
        ("max=20", "max"),
        ("status=new&MAX=5", "max"),
        ("page=2", "page"),
        ("order=priority", "order"),
        ("desc=1", "desc"),
        ("group=status", "group"),
        ("groupdesc=1", "groupdesc"),
        ("col=summary", "col"),
        ("format=csv", "format"),
        ("report=3", "report"),
        ("verbose=1", "verbose"),
        ("rows=description", "rows"),
        ("row=description", "row"),
        ("max~=3", "max"),
        ("max!=3", "max"),
        ("status=new&or&owner=x", "or"),
        ("status=new&OR&owner=x", "or"),
        ("status", "status"),
        ("status=new&&resolved", "resolved"),
        ("id=5", "id"),
        ("ID!=5", "id"),
    ],
)
def test_query_may_not_override_the_chunk_in_id_mode(query, key):
    client = _client({1: {}})

    result = _run(client, {"values": "1", "query": query})

    assert result.is_error
    text = result.content[0].text
    assert "validation_error" in text
    assert f"'{key}'" in text
    assert "narrow" in text
    client.search_tickets.assert_not_called()


def test_query_may_not_repeat_the_match_field_in_text_mode():
    client = _client({})

    result = _run(
        client,
        {
            "values": "x",
            "match_field": "summary",
            "query": "status=new&summary~=y",
        },
    )

    assert result.is_error
    assert "'summary'" in result.content[0].text
    client.search_tickets.assert_not_called()


def test_query_may_use_id_in_text_mode_and_escaped_ampersand():
    client = _client({}, lambda query: [])

    result = _run(
        client,
        {
            "values": "x",
            "match_field": "summary",
            "query": r"id=5&status=a\&max=3&&",
        },
    )

    assert not result.is_error
    client.search_tickets.assert_called_once_with(
        r"summary~=x&max=0&id=5&status=a\&max=3&&"
    )


def test_a_failed_get_ticket_in_id_mode_is_reported_not_raised():
    client = _client(
        {
            1: {"summary": "One", "status": "new"},
            2: {"summary": "Two", "status": "new"},
            3: {"summary": "Three", "status": "new"},
        }
    )
    good = client.get_ticket.side_effect

    def get_ticket(tid):
        if tid == 2:
            raise RuntimeError("boom")
        return good(tid)

    client.get_ticket.side_effect = get_ticket

    result = _run(client, {"values": "3, 2, 1, 9"}).structured_content

    assert result["failed_ids"] == [2]
    assert sorted(result["found"]) == ["1", "2", "3"]
    assert result["found"]["2"] == {
        "id": 2,
        "url": "https://trac.example/proj/ticket/2",
    }
    assert result["missing"] == ["9"]
    assert result["found_count"] == 3
    assert result["missing_count"] == 1

    only_missing = _run(
        client, {"values": "3, 2, 1, 9", "only_missing": True}
    ).structured_content
    assert only_missing["found_count"] == 3
    assert only_missing["missing"] == ["9"]


def test_a_failed_get_ticket_in_text_mode_is_not_post_filtered():
    tickets = {
        5: {"summary": "Login fails"},
        6: {"summary": "Login slow"},
        7: {"summary": "Login odd"},
    }
    client = _client(tickets, lambda query: [7, 6, 5])
    good = client.get_ticket.side_effect

    def get_ticket(tid):
        if tid in (6, 7):
            raise RuntimeError("boom")
        return good(tid)

    client.get_ticket.side_effect = get_ticket

    result = _run(
        client, {"values": "login", "match_field": "summary"}
    ).structured_content

    assert result["failed_ids"] == [6, 7]
    assert [hit["id"] for hit in result["found"]["login"]] == [5]


def _batched_values(n):
    return ",".join(f"v{i}" for i in range(n))


def test_a_ticket_in_several_text_batches_is_fetched_once():
    tickets = {
        5: {"summary": "v0 and v20"},
        6: {"summary": "v1 and v21"},
    }
    client = _client(tickets, lambda query: [5, 6])

    result = _run(
        client,
        {"values": _batched_values(30), "match_field": "summary"},
    ).structured_content

    assert client.search_tickets.call_count == 2
    assert sorted(
        c.args[0] for c in client.get_ticket.call_args_list
    ) == [
        5,
        6,
    ]
    assert [hit["id"] for hit in result["found"]["v20"]] == [5]


def test_load_calls_get_tickets_once_per_chunk_with_uncached_ids():
    tickets = {
        5: {"summary": "v0 and v20"},
        6: {"summary": "v1 and v21"},
        7: {"summary": "v2"},
    }

    def search(query):
        return [5, 6] if "v0" in query else [6, 5, 7]

    client = _client(tickets, search)

    result = _run(
        client,
        {"values": _batched_values(30), "match_field": "summary"},
    ).structured_content

    assert client.search_tickets.call_count == 2
    assert [c.args[0] for c in client.get_tickets.call_args_list] == [
        [5, 6],
        [7],
    ]
    assert [hit["id"] for hit in result["found"]["v20"]] == [5]


def test_load_skips_get_tickets_when_everything_is_cached():
    client = _client({5: {"summary": "v0 v20"}}, lambda query: [5])

    _run(
        client,
        {"values": _batched_values(30), "match_field": "summary"},
    )

    assert client.get_tickets.call_count == 1


def test_a_get_tickets_that_raises_is_reported_not_raised():
    tickets = {5: {"summary": "x"}, 6: {"summary": "y"}}
    client = _client(tickets, lambda query: [5, 6])
    client.get_tickets.side_effect = RuntimeError("boom")

    outcome = _run(
        client,
        {"values": "x, z", "match_field": "summary"},
    )
    result = outcome.structured_content

    assert not outcome.is_error
    assert result["failed_ids"] == [5, 6]
    assert result["unresolved"] == ["x", "z"]
    assert client.get_tickets.call_count == 1


def test_a_get_tickets_that_raises_in_id_mode_is_reported_not_raised():
    client = _client({1: {"summary": "One"}, 2: {"summary": "Two"}})
    client.get_tickets.side_effect = RuntimeError("boom")

    result = _run(client, {"values": "1, 2"}).structured_content

    assert result["failed_ids"] == [1, 2]
    assert result["found"]["1"] == {
        "id": 1,
        "url": "https://trac.example/proj/ticket/1",
    }


def _id_mode_values(n):
    return ",".join(str(i) for i in range(1, n + 1))


def test_load_fetches_in_chunks_of_the_batch_size():
    tickets = {i: {"summary": f"T{i}"} for i in range(1, 121)}
    client = _client(tickets)

    result = _run(client, {"values": _id_mode_values(120)})

    assert not result.is_error
    calls = [c.args[0] for c in client.get_tickets.call_args_list]
    assert [len(c) for c in calls] == [50, 50, 20]
    assert sorted(i for c in calls for i in c) == list(range(1, 121))
    assert result.structured_content["failed_ids"] == []
    assert result.structured_content["found_count"] == 120


def test_a_chunk_that_raises_fails_only_its_own_ids(caplog):
    tickets = {i: {"summary": f"T{i}"} for i in range(1, 121)}
    client = _client(tickets)
    good = client.get_tickets.side_effect

    def get_tickets(ids):
        if 51 in ids:
            raise RuntimeError("boom")
        return good(ids)

    client.get_tickets.side_effect = get_tickets

    with caplog.at_level("WARNING"):
        result = _run(client, {"values": _id_mode_values(120)})

    assert not result.is_error
    assert result.structured_content["failed_ids"] == list(
        range(51, 101)
    )
    found = result.structured_content["found"]
    assert found["1"]["summary"] == "T1"
    assert found["120"]["summary"] == "T120"
    assert "summary" not in found["75"]
    warned = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warned) == 1
    assert warned[0].exc_info is not None


def test_a_malformed_get_tickets_entry_counts_as_failed():
    tickets = {
        5: {"summary": "x"},
        6: {"summary": "y"},
        7: {"summary": "z"},
    }
    client = _client(tickets, lambda query: [5, 6, 7])
    client.get_tickets.side_effect = lambda ids: {
        5: [5, None, None, {"summary": "x"}],
        6: [6, None, None],
        7: [7, None, None, "not a dict"],
    }

    result = _run(
        client, {"values": "x", "match_field": "summary"}
    ).structured_content

    assert result["failed_ids"] == [6, 7]
    assert [hit["id"] for hit in result["found"]["x"]] == [5]


def test_a_failed_ticket_is_not_retried_within_the_call():
    client = _client({5: {"summary": "x"}}, lambda query: [5])
    client.get_ticket.side_effect = RuntimeError("boom")

    result = _run(
        client,
        {"values": _batched_values(30), "match_field": "summary"},
    ).structured_content

    assert client.get_ticket.call_count == 1
    assert result["failed_ids"] == [5]


def test_unmatched_value_with_a_failed_candidate_is_unresolved():
    tickets = {5: {"summary": "Login fails"}, 6: {"summary": "x"}}
    client = _client(tickets, lambda query: [5, 6])
    good = client.get_ticket.side_effect

    def get_ticket(tid):
        if tid == 6:
            raise RuntimeError("boom")
        return good(tid)

    client.get_ticket.side_effect = get_ticket

    result = _run(
        client, {"values": "login, export", "match_field": "summary"}
    ).structured_content

    assert result["unresolved"] == ["export"]
    assert result["missing"] == []
    assert result["missing_count"] == 0
    assert "unresolved_count" not in result
    assert result["failed_ids"] == [6]
    assert [hit["id"] for hit in result["found"]["login"]] == [5]
    assert result["found_count"] == 1


def test_unresolved_is_per_batch_and_omitted_when_empty():
    tickets = {5: {"summary": "x"}, 6: {"summary": "y"}}

    def search(query):
        return [5] if "v0" in query else [6]

    client = _client(tickets, search)
    good = client.get_ticket.side_effect

    def get_ticket(tid):
        if tid == 5:
            raise RuntimeError("boom")
        return good(tid)

    client.get_ticket.side_effect = get_ticket

    result = _run(
        client,
        {"values": _batched_values(16), "match_field": "summary"},
    ).structured_content

    assert result["unresolved"] == [f"v{i}" for i in range(15)]
    assert result["missing"] == ["v15"]
    assert result["missing_count"] == 1

    clean = _run(
        _client(tickets, lambda q: [6]),
        {"values": "z", "match_field": "summary"},
    ).structured_content
    assert "unresolved" not in clean
    assert clean["missing"] == ["z"]


def test_a_requested_url_field_cannot_replace_the_url():
    client = _client(
        {4: {"summary": "Four", "url": "http://evil.example/"}}
    )

    result = _run(
        client, {"values": "4", "fields": "url,summary"}
    ).structured_content

    hit = result["found"]["4"]
    assert hit["url"] == "https://trac.example/proj/ticket/4"
    assert list(hit) == ["id", "summary", "url"]


def test_unset_fields_are_empty_strings_not_null():
    client = _client({1: {"summary": "First", "status": None}})

    result = _run(client, {"values": "1"}).structured_content

    assert result["found"]["1"]["status"] == ""


def test_text_mode_unset_match_field_is_empty_not_the_word_none():
    client = _client(
        {5: {"summary": None, "status": "new"}}, lambda q: [5]
    )

    result = _run(
        client, {"values": "none", "match_field": "summary"}
    ).structured_content

    assert result["missing"] == ["none"]


def test_a_requested_id_field_does_not_blank_the_id():
    client = _client({4: {"summary": "Four", "status": "new"}})

    result = _run(
        client, {"values": "4", "fields": "id,summary"}
    ).structured_content

    assert result["found"]["4"] == {
        "id": 4,
        "summary": "Four",
        "url": "https://trac.example/proj/ticket/4",
    }


def test_numbers_are_ascii_decimal_with_at_most_one_hash():
    client = _client({1: {"summary": "One"}, 2: {"summary": "Two"}})

    result = _run(client, {"values": "1, 2, ², ##5, #, ١"})

    assert not result.is_error
    out = result.structured_content
    assert out["not_a_ticket_number"] == ["²", "##5", "#", "١"]
    assert out["found_count"] == 2
    client.search_tickets.assert_called_once_with("id=1|2&max=0")


@pytest.mark.parametrize("digits", [5000, 19])
def test_long_digit_strings_are_not_ticket_numbers(digits):
    client = _client({1: {"summary": "One"}})
    long = "9" * digits

    result = _run(client, {"values": f"1, {long}, #{long}"})

    assert not result.is_error
    out = result.structured_content
    assert out["not_a_ticket_number"] == [long, f"#{long}"]
    assert out["found_count"] == 1
    client.search_tickets.assert_called_once_with("id=1&max=0")


def test_eighteen_digits_is_still_a_ticket_number():
    client = _client({}, lambda q: [])

    result = _run(client, {"values": "9" * 18}).structured_content

    assert "not_a_ticket_number" not in result
    assert result["missing"] == ["9" * 18]


def test_empty_json_list_is_an_empty_values_error():
    result = _run(_client({}), {"values": "[]"})

    assert result.is_error
    assert "values is empty" in result.content[0].text


def test_each_hit_carries_the_ticket_url_in_text_mode():
    client = _client({5: {"summary": "Login fails"}}, lambda q: [5])

    result = _run(
        client, {"values": "login", "match_field": "summary"}
    ).structured_content

    assert (
        result["found"]["login"][0]["url"]
        == "https://trac.example/proj/ticket/5"
    )


def test_empty_values_is_a_validation_error():
    result = _run(_client({}), {"values": " , "})

    assert result.is_error
    assert "values is empty" in result.content[0].text
