"""Tests for batch ticket tool handlers."""

import asyncio
import threading
import time
import unittest
import xmlrpc.client
from unittest.mock import AsyncMock, MagicMock, patch

import mcp.types as types
import pytest

from trac_mcp_server.core.client import TracClient
from trac_mcp_server.mcp.tools.registry import ToolRegistry, ToolSpec
from trac_mcp_server.mcp.tools.ticket_batch import (
    TICKET_BATCH_SPECS,
    TICKET_BATCH_TOOLS,
    _handle_batch_create,
    _handle_batch_delete,
    _handle_batch_update,
)
from trac_mcp_server.mcp.tools.ticket_write import (
    workflow_field_refusal,
)
from trac_mcp_server.mcp.tools.write_gate import GateItemResult


class TestTicketBatchToolSchemas(unittest.TestCase):
    """Tests for batch tool schema definitions."""

    def test_batch_tools_count(self):
        """There are exactly 3 batch tools."""
        self.assertEqual(len(TICKET_BATCH_TOOLS), 3)

    def test_batch_create_schema(self):
        """ticket_batch_create schema has required tickets array."""
        tool = next(
            t
            for t in TICKET_BATCH_TOOLS
            if t.name == "ticket_batch_create"
        )
        self.assertEqual(tool.name, "ticket_batch_create")
        schema = tool.input_schema
        self.assertEqual(schema["required"], ["tickets"])
        tickets_prop = schema["properties"]["tickets"]
        self.assertEqual(tickets_prop["type"], "array")
        item_schema = tickets_prop["items"]
        self.assertEqual(item_schema["type"], "object")
        self.assertIn("summary", item_schema["required"])
        self.assertIn("description", item_schema["required"])

    def test_batch_delete_schema(self):
        """ticket_batch_delete takes required tickets: objects with
        ticket_id and base_ts, both required (ticket #315)."""
        tool = next(
            t
            for t in TICKET_BATCH_TOOLS
            if t.name == "ticket_batch_delete"
        )
        self.assertEqual(tool.name, "ticket_batch_delete")
        schema = tool.input_schema
        self.assertEqual(schema["required"], ["tickets"])
        self.assertNotIn("ticket_ids", schema["properties"])
        prop = schema["properties"]["tickets"]
        self.assertEqual(prop["type"], "array")
        item = prop["items"]
        self.assertEqual(item["type"], "object")
        self.assertEqual(
            item["properties"]["ticket_id"]["type"], "integer"
        )
        self.assertEqual(item["properties"]["ticket_id"]["minimum"], 1)
        self.assertEqual(
            item["properties"]["base_ts"]["type"], "string"
        )
        self.assertEqual(
            sorted(item["required"]), ["base_ts", "ticket_id"]
        )
        self.assertIs(item["additionalProperties"], False)
        self.assertIn("base_ts", tool.description)
        self.assertIn("TICKET_ADMIN", tool.description)

    def test_batch_update_schema(self):
        """ticket_batch_update schema has required updates array."""
        tool = next(
            t
            for t in TICKET_BATCH_TOOLS
            if t.name == "ticket_batch_update"
        )
        self.assertEqual(tool.name, "ticket_batch_update")
        schema = tool.input_schema
        self.assertEqual(schema["required"], ["updates"])
        updates_prop = schema["properties"]["updates"]
        self.assertEqual(updates_prop["type"], "array")
        item_schema = updates_prop["items"]
        self.assertEqual(item_schema["type"], "object")
        self.assertIn("ticket_id", item_schema["required"])

    def test_batch_update_item_schema_carries_workflow_fields(self):
        """Items accept `action` and the action_* input fields, like
        ticket_update (ticket #261), and the descriptions say a status
        or resolution needs an action.
        """
        tool = next(
            t
            for t in TICKET_BATCH_TOOLS
            if t.name == "ticket_batch_update"
        )
        item_schema = tool.input_schema["properties"]["updates"][
            "items"
        ]
        props = item_schema["properties"]
        self.assertEqual(props["action"]["type"], "string")
        self.assertIn(
            r"^action_[A-Za-z0-9_]+$", item_schema["patternProperties"]
        )
        self.assertIn(
            "without `action`", props["status"]["description"]
        )
        self.assertIn(
            "requires an action", props["resolution"]["description"]
        )
        self.assertIn(
            'resolution=""', props["resolution"]["description"]
        )
        self.assertIn("action", tool.description)


class TestHandleBatchCreate(unittest.TestCase):
    """Tests for _handle_batch_create handler."""

    def setUp(self):
        self.mock_client = MagicMock()
        self.mock_client.config.max_batch_size = 500
        # Gate off: on a MagicMock config it defaults on, renders fail and
        # check_write swallows them -- a dependency these tests must not have.
        self.mock_client.config.write_gate = False

    def test_batch_create_success(self):
        """Batch create with 3 tickets returns all succeeded."""
        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            # The mocks key on arguments so they do not depend on arrival
            # order (which, with the gate on, the check_write thread hop
            # can reorder), so answer by what was asked for.
            # run_sync_limited(fn, summary, description, type, attributes)
            ids = {"Ticket A": 1, "Ticket B": 2, "Ticket C": 3}
            mock_rsl.side_effect = lambda _fn, summary, *_a: ids[
                summary
            ]

            result = asyncio.run(
                _handle_batch_create(
                    self.mock_client,
                    {
                        "tickets": [
                            {
                                "summary": "Ticket A",
                                "description": "Desc A",
                            },
                            {
                                "summary": "Ticket B",
                                "description": "Desc B",
                            },
                            {
                                "summary": "Ticket C",
                                "description": "Desc C",
                            },
                        ]
                    },
                )
            )

            self.assertIsInstance(result, types.CallToolResult)
            self.assertIn("3/3 succeeded", result.content[0].text)
            self.assertIn("0 failed", result.content[0].text)
            sc = result.structured_content
            self.assertEqual(sc["succeeded"], 3)
            self.assertEqual(sc["failed_count"], 0)
            self.assertEqual(len(sc["created"]), 3)
            self.assertEqual(sc["created"][0]["id"], 1)
            self.assertEqual(sc["created"][1]["id"], 2)
            self.assertEqual(sc["created"][2]["id"], 3)

    def test_batch_create_pairs_ids_when_completions_reverse(self):
        """Each created entry pairs its own id with its own summary even
        when the calls finish in reverse input order (a positional
        side_effect list would hand A the id meant for C)."""
        ids = {"Ticket A": 1, "Ticket B": 2, "Ticket C": 3}
        delays = {"Ticket A": 0.15, "Ticket B": 0.08, "Ticket C": 0.0}
        arrived = []
        completed = []

        async def create(_fn, summary, *_args):
            arrived.append(summary)
            await asyncio.sleep(delays[summary])
            completed.append(summary)
            return ids[summary]

        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            mock_rsl.side_effect = create

            result = asyncio.run(
                _handle_batch_create(
                    self.mock_client,
                    {
                        "tickets": [
                            {
                                "summary": s,
                                "description": f"Desc {s}",
                            }
                            for s in (
                                "Ticket A",
                                "Ticket B",
                                "Ticket C",
                            )
                        ]
                    },
                )
            )

        # Prove the test exercised reordering: all three calls were in
        # flight together and finished in the reverse of input order.
        self.assertEqual(len(arrived), 3)
        self.assertEqual(
            completed, ["Ticket C", "Ticket B", "Ticket A"]
        )
        self.assertNotEqual(
            completed, ["Ticket A", "Ticket B", "Ticket C"]
        )

        sc = result.structured_content
        self.assertEqual(sc["succeeded"], 3)
        self.assertEqual(
            [(c["summary"], c["id"]) for c in sc["created"]],
            [("Ticket A", 1), ("Ticket B", 2), ("Ticket C", 3)],
        )

    def test_batch_create_partial_failure(self):
        """Batch create with one xmlrpc fault reports partial failure."""
        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:

            def create(_fn, summary, *_args):
                if summary == "Ticket B":
                    raise xmlrpc.client.Fault(500, "Server error")
                return 1

            mock_rsl.side_effect = create

            result = asyncio.run(
                _handle_batch_create(
                    self.mock_client,
                    {
                        "tickets": [
                            {
                                "summary": "Ticket A",
                                "description": "Desc A",
                            },
                            {
                                "summary": "Ticket B",
                                "description": "Desc B",
                            },
                        ]
                    },
                )
            )

            self.assertIsInstance(result, types.CallToolResult)
            self.assertIn("1/2 succeeded", result.content[0].text)
            self.assertIn("1 failed", result.content[0].text)
            sc = result.structured_content
            self.assertEqual(sc["succeeded"], 1)
            self.assertEqual(sc["failed_count"], 1)
            self.assertEqual(len(sc["created"]), 1)
            self.assertEqual(len(sc["failed"]), 1)
            self.assertEqual(sc["created"][0]["summary"], "Ticket A")
            self.assertEqual(sc["failed"][0]["summary"], "Ticket B")

    def test_batch_create_missing_tickets(self):
        """Missing tickets key returns validation error."""
        result = asyncio.run(_handle_batch_create(self.mock_client, {}))

        self.assertIsInstance(result, types.CallToolResult)
        self.assertTrue(result.is_error)
        self.assertIn("validation_error", result.content[0].text)
        self.assertIn(
            "tickets list is required", result.content[0].text
        )

    def test_batch_create_empty_list(self):
        """Empty tickets list returns validation error."""
        result = asyncio.run(
            _handle_batch_create(self.mock_client, {"tickets": []})
        )

        self.assertIsInstance(result, types.CallToolResult)
        self.assertTrue(result.is_error)
        self.assertIn("validation_error", result.content[0].text)

    def test_batch_create_exceeds_max_batch_size(self):
        """Batch exceeding max size returns validation error."""
        self.mock_client.config.max_batch_size = 2
        tickets = [
            {"summary": f"T{i}", "description": f"D{i}"}
            for i in range(3)
        ]
        result = asyncio.run(
            _handle_batch_create(self.mock_client, {"tickets": tickets})
        )

        self.assertIsInstance(result, types.CallToolResult)
        self.assertTrue(result.is_error)
        self.assertIn("validation_error", result.content[0].text)
        self.assertIn(
            "Batch size 3 exceeds maximum 2", result.content[0].text
        )

    def test_batch_create_missing_summary(self):
        """Ticket missing summary appears in failed list."""
        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            mock_rsl.return_value = 1

            result = asyncio.run(
                _handle_batch_create(
                    self.mock_client,
                    {
                        "tickets": [
                            {"description": "No summary here"},
                            {
                                "summary": "Good ticket",
                                "description": "With desc",
                            },
                        ]
                    },
                )
            )

            sc = result.structured_content
            self.assertEqual(sc["succeeded"], 1)
            self.assertEqual(sc["failed_count"], 1)
            self.assertEqual(
                sc["failed"][0]["error"], "summary is required"
            )

    def test_batch_create_missing_description(self):
        """Ticket missing description appears in failed list."""
        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            mock_rsl.return_value = 1

            result = asyncio.run(
                _handle_batch_create(
                    self.mock_client,
                    {
                        "tickets": [
                            {"summary": "No description"},
                            {
                                "summary": "Good ticket",
                                "description": "With desc",
                            },
                        ]
                    },
                )
            )

            sc = result.structured_content
            self.assertEqual(sc["succeeded"], 1)
            self.assertEqual(sc["failed_count"], 1)
            self.assertEqual(
                sc["failed"][0]["error"], "description is required"
            )

    def test_batch_create_stores_each_description_as_written(self):
        """Every item in the batch is stored byte-for-byte, not just the
        first -- the loop body is where a per-item conversion would come
        back (ticket #69)."""
        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            ids = {"A": 10, "B": 11}
            mock_rsl.side_effect = lambda _fn, summary, *_a: ids[
                summary
            ]

            asyncio.run(
                _handle_batch_create(
                    self.mock_client,
                    {
                        "tickets": [
                            {
                                "summary": "A",
                                "description": "'''bold'''",
                            },
                            {
                                "summary": "B",
                                "description": "= heading =",
                            },
                        ]
                    },
                )
            )

            self.assertEqual(mock_rsl.call_count, 2)
            # Order-independent: (summary, description) of each call.
            stored = {
                (call[0][1], call[0][2])
                for call in mock_rsl.call_args_list
            }
            self.assertEqual(
                stored,
                {("A", "'''bold'''"), ("B", "= heading =")},
            )


class TestHandleBatchDelete(unittest.TestCase):
    """Tests for _handle_batch_delete handler (ticket #315: per-item
    base_ts precondition)."""

    def setUp(self):
        self.mock_client = MagicMock()
        self.mock_client.config.max_batch_size = 500
        self.ts = {1: "100", 2: "200", 3: "300"}
        self.mock_client.get_ticket.side_effect = self._get_ticket
        self.mock_client.delete_ticket.return_value = True

    def _get_ticket(self, tid):
        if tid not in self.ts:
            raise xmlrpc.client.Fault(
                404, f"Ticket {tid} does not exist."
            )
        value = self.ts[tid]
        attrs = {} if value is None else {"_ts": value}
        return [tid, 0, 0, attrs]

    def _run(self, tickets):
        return asyncio.run(
            _handle_batch_delete(self.mock_client, {"tickets": tickets})
        )

    def _deleted_ids(self):
        return [
            c.args[0]
            for c in self.mock_client.delete_ticket.call_args_list
        ]

    def test_batch_delete_success(self):
        """All base_ts match: all deleted."""
        result = self._run(
            [
                {"ticket_id": 1, "base_ts": "100"},
                {"ticket_id": 2, "base_ts": "200"},
                {"ticket_id": 3, "base_ts": "300"},
            ]
        )

        self.assertIsInstance(result, types.CallToolResult)
        self.assertIn("3/3 succeeded", result.content[0].text)
        sc = result.structured_content
        self.assertEqual(sc["succeeded"], 3)
        self.assertEqual(sc["failed_count"], 0)
        self.assertEqual(sc["deleted"], [1, 2, 3])
        self.assertEqual(sorted(self._deleted_ids()), [1, 2, 3])

    def test_batch_delete_stale_base_ts_refused_others_deleted(self):
        """A stale base_ts refuses only that item; it is not deleted."""
        result = self._run(
            [
                {"ticket_id": 1, "base_ts": "100"},
                {"ticket_id": 2, "base_ts": "1"},
                {"ticket_id": 3, "base_ts": "300"},
            ]
        )

        sc = result.structured_content
        self.assertEqual(sc["deleted"], [1, 3])
        self.assertEqual(sc["succeeded"], 2)
        self.assertEqual(sc["failed_count"], 1)
        self.assertEqual(sc["failed"][0]["id"], 2)
        self.assertIn("was NOT deleted", sc["failed"][0]["error"])
        self.assertNotIn(2, self._deleted_ids())

    def test_batch_delete_missing_base_ts_refused_before_read(self):
        """An item without base_ts is refused and never read."""
        result = self._run(
            [{"ticket_id": 1}, {"ticket_id": 2, "base_ts": "200"}]
        )

        sc = result.structured_content
        self.assertEqual(sc["deleted"], [2])
        self.assertEqual(sc["failed"][0]["id"], 1)
        self.assertIn("base_ts", sc["failed"][0]["error"])
        read_ids = [
            c.args[0]
            for c in self.mock_client.get_ticket.call_args_list
        ]
        self.assertNotIn(1, read_ids)
        self.assertNotIn(1, self._deleted_ids())

    def test_batch_delete_malformed_items_refused(self):
        """A non-dict item or one without ticket_id fails with id None."""
        result = self._run(
            [5, {"base_ts": "1"}, {"ticket_id": 2, "base_ts": "200"}]
        )

        sc = result.structured_content
        self.assertEqual(sc["deleted"], [2])
        self.assertEqual(sc["failed_count"], 2)
        self.assertEqual([f["id"] for f in sc["failed"]], [None, None])
        self.mock_client.get_ticket.assert_called_once_with(2)

    def test_batch_delete_missing_ticket_fails_only_that_item(self):
        """get_ticket raising for a missing ticket fails only that item."""
        result = self._run(
            [
                {"ticket_id": 1, "base_ts": "100"},
                {"ticket_id": 99, "base_ts": "5"},
            ]
        )

        sc = result.structured_content
        self.assertEqual(sc["deleted"], [1])
        self.assertEqual(sc["failed"][0]["id"], 99)
        self.assertNotIn(99, self._deleted_ids())

    def test_batch_delete_read_without_ts_refused(self):
        """A read that carries no _ts cannot match: refused, not deleted."""
        self.ts[2] = None
        result = self._run(
            [
                {"ticket_id": 1, "base_ts": "100"},
                {"ticket_id": 2, "base_ts": "None"},
            ]
        )

        sc = result.structured_content
        self.assertEqual(sc["deleted"], [1])
        self.assertEqual(sc["failed"][0]["id"], 2)
        self.assertIn("was NOT deleted", sc["failed"][0]["error"])
        self.assertNotIn(2, self._deleted_ids())

    def test_batch_delete_partial_failure(self):
        """A delete that fails after a matching base_ts is reported."""

        def delete(tid):
            if tid == 2:
                raise xmlrpc.client.Fault(403, "Permission denied")
            return True

        self.mock_client.delete_ticket.side_effect = delete
        result = self._run(
            [
                {"ticket_id": 1, "base_ts": "100"},
                {"ticket_id": 2, "base_ts": "200"},
                {"ticket_id": 3, "base_ts": "300"},
            ]
        )

        sc = result.structured_content
        self.assertEqual(sc["succeeded"], 2)
        self.assertEqual(sc["failed_count"], 1)
        self.assertEqual(sc["deleted"], [1, 3])
        self.assertEqual(sc["failed"][0]["id"], 2)

    def test_batch_delete_missing_tickets(self):
        """Missing tickets returns validation error."""
        result = asyncio.run(_handle_batch_delete(self.mock_client, {}))

        self.assertTrue(result.is_error)
        self.assertIn("validation_error", result.content[0].text)

    def test_batch_delete_empty_list(self):
        """Empty tickets list returns validation error."""
        result = self._run([])

        self.assertTrue(result.is_error)
        self.assertIn("validation_error", result.content[0].text)
        self.assertIn("tickets", result.content[0].text)

    def test_batch_delete_exceeds_max_batch_size(self):
        """Batch exceeding max size returns validation error."""
        self.mock_client.config.max_batch_size = 2
        result = self._run(
            [{"ticket_id": i, "base_ts": "1"} for i in (1, 2, 3)]
        )

        self.assertTrue(result.is_error)
        self.assertIn(
            "Batch size 3 exceeds maximum 2", result.content[0].text
        )
        self.mock_client.get_ticket.assert_not_called()


class TestHandleBatchUpdate(unittest.TestCase):
    """Tests for _handle_batch_update handler."""

    def setUp(self):
        self.mock_client = MagicMock()
        self.mock_client.config.max_batch_size = 500
        # Gate off: on a MagicMock config it defaults on, renders fail and
        # check_write swallows them -- a dependency these tests must not have.
        self.mock_client.config.write_gate = False

    def test_batch_update_success(self):
        """Batch update all succeed."""
        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            mock_rsl.return_value = True

            result = asyncio.run(
                _handle_batch_update(
                    self.mock_client,
                    {
                        "updates": [
                            {"ticket_id": 1, "action": "accept"},
                            {"ticket_id": 2, "priority": "high"},
                        ]
                    },
                )
            )

            self.assertIsInstance(result, types.CallToolResult)
            self.assertIn("2/2 succeeded", result.content[0].text)
            sc = result.structured_content
            self.assertEqual(sc["succeeded"], 2)
            self.assertEqual(sc["failed_count"], 0)
            self.assertEqual(sc["updated"], [1, 2])

    def test_batch_update_partial_failure(self):
        """One update fails, others succeed."""
        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            # run_sync_limited(client.update_ticket, id, comment, attrs)
            def update(_fn, ticket_id, *_args):
                if ticket_id == 6:
                    raise RuntimeError("connection lost")
                return True

            mock_rsl.side_effect = update

            result = asyncio.run(
                _handle_batch_update(
                    self.mock_client,
                    {
                        "updates": [
                            {"ticket_id": 5, "action": "accept"},
                            {"ticket_id": 6, "action": "reopen"},
                        ]
                    },
                )
            )

            sc = result.structured_content
            self.assertEqual(sc["succeeded"], 1)
            self.assertEqual(sc["failed_count"], 1)
            self.assertIn(5, sc["updated"])
            self.assertEqual(sc["failed"][0]["id"], 6)
            self.assertIn("connection lost", sc["failed"][0]["error"])

    def test_batch_update_missing_updates(self):
        """Missing updates key returns validation error."""
        result = asyncio.run(_handle_batch_update(self.mock_client, {}))

        self.assertTrue(result.is_error)
        self.assertIn("validation_error", result.content[0].text)

    def test_batch_update_empty_list(self):
        """Empty updates list returns validation error."""
        result = asyncio.run(
            _handle_batch_update(self.mock_client, {"updates": []})
        )

        self.assertTrue(result.is_error)
        self.assertIn("validation_error", result.content[0].text)

    def test_batch_update_missing_ticket_id(self):
        """Update missing ticket_id appears in failed list."""
        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            mock_rsl.return_value = True

            result = asyncio.run(
                _handle_batch_update(
                    self.mock_client,
                    {
                        "updates": [
                            {"action": "reopen"},  # missing ticket_id
                            {"ticket_id": 1, "action": "reopen"},
                        ]
                    },
                )
            )

            sc = result.structured_content
            self.assertEqual(sc["succeeded"], 1)
            self.assertEqual(sc["failed_count"], 1)
            self.assertIn(
                "ticket_id is required", sc["failed"][0]["error"]
            )

    def test_batch_update_stores_comment_as_written(self):
        """Comments in updates are stored byte-for-byte (ticket #69)."""
        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            mock_rsl.return_value = True

            asyncio.run(
                _handle_batch_update(
                    self.mock_client,
                    {
                        "updates": [
                            {
                                "ticket_id": 1,
                                "comment": "'''bold comment'''",
                            },
                        ]
                    },
                )
            )

            call_args = mock_rsl.call_args[0]
            self.assertEqual(call_args[2], "'''bold comment'''")

    @staticmethod
    def _resolve_actions():
        """get_ticket_actions in its real wire shape (see the
        ticket_update remap tests in test_ticket.py)."""
        return [
            ["leave", "leave", [], []],
            [
                "resolve",
                "resolve",
                ["closed"],
                [
                    [
                        "action_resolve_resolve_resolution",
                        "fixed",
                        ["fixed", "invalid", "wontfix"],
                    ]
                ],
            ],
        ]

    def _update_calls(self, mock_rsl):
        return {
            c.args[1]: c.args[3]
            for c in mock_rsl.call_args_list
            if c.args[0] is self.mock_client.update_ticket
        }

    def test_batch_update_action_with_resolution_is_remapped(self):
        """action + resolution lands as the action and the action's own
        resolution field, not a bare resolution the workflow overwrites
        (ticket #261, the #32/#49 remap shared with ticket_update).
        """
        result, _, calls = self._run_batch(
            [
                {
                    "ticket_id": 9,
                    "action": "resolve",
                    "resolution": "fixed",
                    "comment": "done",
                }
            ],
            actions=self._resolve_actions(),
        )

        attrs = calls[9]
        self.assertEqual(attrs["action"], "resolve")
        self.assertEqual(
            attrs["action_resolve_resolve_resolution"], "fixed"
        )
        self.assertNotIn("resolution", attrs)
        self.assertEqual(result.structured_content["updated"], [9])
        self.assertEqual(result.structured_content["warnings"], [])

    def test_batch_update_explicit_action_field_passes_through(self):
        """An explicit action_<a>_<a>_<field> key is forwarded as given
        and needs no ticket_actions lookup.
        """
        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            mock_rsl.return_value = True

            asyncio.run(
                _handle_batch_update(
                    self.mock_client,
                    {
                        "updates": [
                            {
                                "ticket_id": 9,
                                "action": "resolve",
                                "action_resolve_resolve_resolution": "wontfix",
                            }
                        ]
                    },
                )
            )

        attrs = self._update_calls(mock_rsl)[9]
        self.assertEqual(
            attrs,
            {
                "action": "resolve",
                "action_resolve_resolve_resolution": "wontfix",
            },
        )
        self.mock_client.get_ticket_actions.assert_not_called()

    def test_batch_update_bare_status_item_refused_sibling_runs(self):
        """A bare status is refused for that item alone: nothing is
        written for it, the sibling still runs (ticket #261).
        """
        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            mock_rsl.return_value = True

            result = asyncio.run(
                _handle_batch_update(
                    self.mock_client,
                    {
                        "updates": [
                            {"ticket_id": 1, "status": "closed"},
                            {"ticket_id": 2, "priority": "high"},
                        ]
                    },
                )
            )

        sc = result.structured_content
        self.assertEqual(sc["updated"], [2])
        self.assertEqual(sc["failed_count"], 1)
        self.assertEqual(sc["failed"][0]["id"], 1)
        self.assertIn("'status'", sc["failed"][0]["error"])
        self.assertIn("action", sc["failed"][0]["error"])
        self.assertEqual(list(self._update_calls(mock_rsl)), [2])
        self.assertIn("#1:", result.content[0].text)

    def test_batch_update_bare_resolution_item_refused(self):
        """A bare resolution is refused the same way, with the same text
        ticket_update uses.
        """
        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            mock_rsl.return_value = True

            result = asyncio.run(
                _handle_batch_update(
                    self.mock_client,
                    {
                        "updates": [
                            {"ticket_id": 3, "resolution": "fixed"}
                        ]
                    },
                )
            )

        sc = result.structured_content
        self.assertEqual(sc["updated"], [])
        self.assertEqual(sc["failed"][0]["id"], 3)
        self.assertEqual(
            sc["failed"][0]["error"],
            workflow_field_refusal({"resolution": "fixed"}),
        )
        mock_rsl.assert_not_called()

    def test_batch_update_refusal_comes_before_the_link_gate(self):
        """A refused item does no gate network work."""
        self.mock_client.config.write_gate = True
        with (
            patch(
                "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
            ) as mock_rsl,
            patch(
                "trac_mcp_server.mcp.tools.ticket_batch.gate_item"
            ) as mock_check,
        ):
            asyncio.run(
                _handle_batch_update(
                    self.mock_client,
                    {
                        "updates": [
                            {
                                "ticket_id": 3,
                                "status": "closed",
                                "comment": "see wiki:NoSuchPage",
                            }
                        ]
                    },
                )
            )
        mock_check.assert_not_called()
        mock_rsl.assert_not_called()

    def test_batch_update_remap_warning_surfaces_on_item(self):
        """The ticket_actions lookup itself failed: the item still
        succeeds but carries the remap warning, in the text and the
        structure.
        """
        result, _, calls = self._run_batch(
            [
                {
                    "ticket_id": 4,
                    "action": "resolve",
                    "resolution": "fixed",
                }
            ],
            actions_raise=True,
        )

        sc = result.structured_content
        self.assertEqual(sc["updated"], [4])
        self.assertEqual(sc["failed_count"], 0)
        self.assertEqual(sc["warnings"][0]["id"], 4)
        self.assertIn(
            "could not find an input field",
            sc["warnings"][0]["warning"],
        )
        self.assertIn("WARNING", result.content[0].text)
        self.assertEqual(calls[4]["resolution"], "fixed")

    # --- review fixes (ticket #261) ---

    def _run_batch(self, updates, actions=None, actions_raise=False):
        """Run _handle_batch_update with run_sync_limited patched, so the
        per-item get_ticket_actions lookup is observable too. Returns
        (result, mock, {ticket_id: attributes passed to update_ticket})."""

        def side_effect(func, *a, **kw):
            if func is self.mock_client.get_ticket_actions:
                if actions_raise:
                    raise RuntimeError("actions lookup failed")
                return actions
            return True

        with patch(
            "trac_mcp_server.mcp.tools.ticket_batch.run_sync_limited"
        ) as mock_rsl:
            mock_rsl.side_effect = side_effect
            result = asyncio.run(
                _handle_batch_update(
                    self.mock_client, {"updates": updates}
                )
            )
        return result, mock_rsl, self._update_calls(mock_rsl)

    @staticmethod
    def _accept_and_resolve_actions():
        return [
            ["accept", "accept", ["accepted"], []],
            [
                "resolve",
                "resolve",
                ["closed"],
                [
                    [
                        "action_resolve_resolve_resolution",
                        "fixed",
                        ["fixed", "invalid"],
                    ]
                ],
            ],
        ]

    def test_batch_update_actions_lookup_goes_through_run_sync_limited(
        self,
    ):
        """The per-item get_ticket_actions lookup honours
        TRAC_MAX_PARALLEL_REQUESTS: it goes through run_sync_limited."""
        _, mock_rsl, calls = self._run_batch(
            [
                {
                    "ticket_id": 9,
                    "action": "resolve",
                    "resolution": "fixed",
                }
            ],
            actions=self._accept_and_resolve_actions(),
        )
        self.assertIn(
            self.mock_client.get_ticket_actions,
            [c.args[0] for c in mock_rsl.call_args_list],
        )
        self.assertEqual(
            calls[9]["action_resolve_resolve_resolution"], "fixed"
        )

    def test_batch_update_empty_or_null_action_counts_as_absent(self):
        for action in (None, ""):
            with self.subTest(action=action):
                result, mock_rsl, calls = self._run_batch(
                    [
                        {
                            "ticket_id": 1,
                            "status": "closed",
                            "action": action,
                        },
                        {
                            "ticket_id": 2,
                            "priority": "high",
                            "action": action,
                        },
                    ]
                )
                sc = result.structured_content
                self.assertEqual(sc["failed"][0]["id"], 1)
                self.assertIn("'status'", sc["failed"][0]["error"])
                self.assertEqual(list(calls), [2])
                self.assertEqual(calls[2], {"priority": "high"})

    def test_batch_update_action_keys_without_action_refused(self):
        result, mock_rsl, calls = self._run_batch(
            [
                {
                    "ticket_id": 5,
                    "action_resolve_resolve_resolution": "fixed",
                }
            ]
        )
        sc = result.structured_content
        self.assertEqual(sc["updated"], [])
        self.assertIn(
            "action_resolve_resolve_resolution",
            sc["failed"][0]["error"],
        )
        self.assertEqual(calls, {})

    def test_batch_update_empty_resolution_alone_clears(self):
        result, mock_rsl, calls = self._run_batch(
            [{"ticket_id": 6, "resolution": ""}]
        )
        self.assertEqual(result.structured_content["updated"], [6])
        self.assertEqual(calls[6], {"resolution": ""})

    def test_batch_update_empty_resolution_with_action_no_warning(self):
        result, mock_rsl, calls = self._run_batch(
            [{"ticket_id": 6, "action": "reopen", "resolution": ""}],
            actions=self._accept_and_resolve_actions(),
        )
        sc = result.structured_content
        self.assertEqual(sc["updated"], [6])
        self.assertEqual(sc["warnings"], [])
        self.assertEqual(
            calls[6], {"action": "reopen", "resolution": ""}
        )
        self.assertNotIn(
            self.mock_client.get_ticket_actions,
            [c.args[0] for c in mock_rsl.call_args_list],
        )

    def test_batch_update_action_without_resolution_field_refused(self):
        result, mock_rsl, calls = self._run_batch(
            [
                {
                    "ticket_id": 7,
                    "action": "accept",
                    "resolution": "fixed",
                },
                {"ticket_id": 8, "priority": "high"},
            ],
            actions=self._accept_and_resolve_actions(),
        )
        sc = result.structured_content
        self.assertEqual(sc["updated"], [8])
        self.assertEqual(sc["failed"][0]["id"], 7)
        self.assertIn(
            "action 'accept' takes no resolution",
            sc["failed"][0]["error"],
        )
        self.assertIn("action='resolve'", sc["failed"][0]["error"])
        self.assertNotIn(7, calls)

    def test_batch_update_unknown_action_refused(self):
        result, mock_rsl, calls = self._run_batch(
            [
                {
                    "ticket_id": 7,
                    "action": "bogus",
                    "resolution": "fixed",
                }
            ],
            actions=self._accept_and_resolve_actions(),
        )
        sc = result.structured_content
        self.assertEqual(sc["updated"], [])
        error = sc["failed"][0]["error"]
        self.assertIn("'bogus' is not available", error)
        self.assertIn("accept", error)
        self.assertIn("resolve", error)
        self.assertEqual(calls, {})

    def test_batch_update_actions_lookup_failure_warns_and_sends(self):
        result, mock_rsl, calls = self._run_batch(
            [
                {
                    "ticket_id": 4,
                    "action": "resolve",
                    "resolution": "fixed",
                }
            ],
            actions_raise=True,
        )
        sc = result.structured_content
        self.assertEqual(sc["updated"], [4])
        self.assertIn(
            "could not find an input field",
            sc["warnings"][0]["warning"],
        )
        self.assertEqual(calls[4]["resolution"], "fixed")

    def test_batch_update_exceeds_max_batch_size(self):
        """Batch exceeding max size returns validation error."""
        self.mock_client.config.max_batch_size = 1
        result = asyncio.run(
            _handle_batch_update(
                self.mock_client,
                {
                    "updates": [
                        {"ticket_id": 1, "status": "closed"},
                        {"ticket_id": 2, "status": "closed"},
                    ]
                },
            )
        )

        self.assertTrue(result.is_error)
        self.assertIn(
            "Batch size 2 exceeds maximum 1", result.content[0].text
        )


class TestHandleTicketBatchToolDispatcher(unittest.TestCase):
    """Tests for ToolRegistry dispatch of ticket batch tools."""

    def setUp(self):
        self.mock_client = MagicMock()
        self.mock_client.config.max_batch_size = 500
        self.registry = ToolRegistry(TICKET_BATCH_SPECS)

    def _make_registry_with_mock(self, tool_name, mock_handler):
        """Build a ToolRegistry with a single mock-handler ToolSpec."""
        tool_def = next(
            s.tool
            for s in TICKET_BATCH_SPECS
            if s.tool.name == tool_name
        )
        spec = ToolSpec(
            tool=tool_def,
            permissions=frozenset(),
            handler=mock_handler,
        )
        return ToolRegistry([spec])

    def test_routes_to_batch_create(self):
        """Registry routes ticket_batch_create to _handle_batch_create."""
        mock_handler = AsyncMock(
            return_value=types.CallToolResult(
                content=[
                    types.TextContent(type="text", text="batch created")
                ]
            )
        )
        registry = self._make_registry_with_mock(
            "ticket_batch_create", mock_handler
        )

        result = asyncio.run(
            registry.call_tool(
                "ticket_batch_create",
                {"tickets": []},
                self.mock_client,
            )
        )

        mock_handler.assert_awaited_once_with(
            self.mock_client, {"tickets": []}
        )
        self.assertEqual(result.content[0].text, "batch created")

    def test_routes_to_batch_delete(self):
        """Registry routes ticket_batch_delete to _handle_batch_delete."""
        mock_handler = AsyncMock(
            return_value=types.CallToolResult(
                content=[
                    types.TextContent(type="text", text="batch deleted")
                ]
            )
        )
        registry = self._make_registry_with_mock(
            "ticket_batch_delete", mock_handler
        )

        result = asyncio.run(
            registry.call_tool(
                "ticket_batch_delete",
                {"tickets": [{"ticket_id": 1, "base_ts": "1"}]},
                self.mock_client,
            )
        )

        mock_handler.assert_awaited_once_with(
            self.mock_client,
            {"tickets": [{"ticket_id": 1, "base_ts": "1"}]},
        )
        self.assertEqual(result.content[0].text, "batch deleted")

    def test_routes_to_batch_update(self):
        """Registry routes ticket_batch_update to _handle_batch_update."""
        mock_handler = AsyncMock(
            return_value=types.CallToolResult(
                content=[
                    types.TextContent(type="text", text="batch updated")
                ]
            )
        )
        registry = self._make_registry_with_mock(
            "ticket_batch_update", mock_handler
        )

        result = asyncio.run(
            registry.call_tool(
                "ticket_batch_update",
                {"updates": []},
                self.mock_client,
            )
        )

        mock_handler.assert_awaited_once_with(
            self.mock_client, {"updates": []}
        )
        self.assertEqual(result.content[0].text, "batch updated")

    def test_unknown_batch_tool(self):
        """Unknown batch tool name raises ValueError."""
        with self.assertRaises(ValueError, msg="Unknown tool"):
            asyncio.run(
                self.registry.call_tool(
                    "ticket_batch_unknown", {}, self.mock_client
                )
            )

    def test_none_arguments_defaults_to_empty_dict(self):
        """Passing None arguments is converted to empty dict."""
        mock_handler = AsyncMock(
            return_value=types.CallToolResult(
                content=[types.TextContent(type="text", text="result")]
            )
        )
        registry = self._make_registry_with_mock(
            "ticket_batch_create", mock_handler
        )

        asyncio.run(
            registry.call_tool(
                "ticket_batch_create", None, self.mock_client
            )
        )

        mock_handler.assert_awaited_once_with(self.mock_client, {})


class _LockingClient:
    """Fake client modelling Trac's optimistic lock (ticket #308):
    ``update_ticket`` reads the ticket's ts, takes a while, and raises a
    Fault if the ts moved in between, else bumps it and stores the
    comment."""

    def __init__(self, barrier_comments=()):
        self.config = MagicMock()
        self.config.max_batch_size = 500
        self.config.write_gate = False
        self.stored: dict[int, list[str]] = {}
        #: Writes that started while another write to the same ticket
        #: was still in flight.
        self.overlaps: list[str] = []
        self._ts: dict[int, int] = {}
        self._in_flight: set[int] = set()
        self._lock = threading.Lock()
        self._barrier_comments = set(barrier_comments)
        self._barrier = threading.Barrier(
            max(len(self._barrier_comments), 1), timeout=5
        )

    def update_ticket(self, ticket_id, comment="", attributes=None):
        with self._lock:
            read_ts = self._ts.get(ticket_id, 0)
            if ticket_id in self._in_flight:
                self.overlaps.append(comment)
            self._in_flight.add(ticket_id)
        try:
            if comment in self._barrier_comments:
                # Passes only if the other parties are in flight too.
                self._barrier.wait()
            time.sleep(0.02)
            if comment.startswith("bad"):
                raise RuntimeError("refused by the fake")
            with self._lock:
                if self._ts.get(ticket_id, 0) != read_ts:
                    raise xmlrpc.client.Fault(
                        1,
                        "This ticket has been modified since you "
                        "started editing",
                    )
                self._ts[ticket_id] = read_ts + 1
                self.stored.setdefault(ticket_id, []).append(comment)
        finally:
            with self._lock:
                self._in_flight.discard(ticket_id)
        return []


def _update_on(client, items):
    """One ticket_batch_update call; ``items`` is (ticket_id, comment),
    a ticket_id of None leaving the key out."""
    return _handle_batch_update(
        client,
        {
            "updates": [
                {"comment": c}
                if t is None
                else {"ticket_id": t, "comment": c}
                for t, c in items
            ]
        },
    )


async def test_308_items_for_one_ticket_all_land_in_the_given_order():
    client = _LockingClient()

    result = await _update_on(
        client, [(7, "one"), (7, "two"), (7, "three")]
    )

    sc = result.structured_content
    assert sc["updated"] == [7, 7, 7], sc["failed"]
    assert sc["failed"] == []
    assert client.stored == {7: ["one", "two", "three"]}


async def test_308_tickets_run_in_parallel_and_one_ticket_never_does():
    # The barrier releases only when both tickets' first writes are in
    # flight at once; run one after the other, it times out and fails.
    client = _LockingClient(barrier_comments={"a1", "b1"})

    result = await _update_on(
        client, [(1, "a1"), (1, "a2"), (2, "b1"), (2, "b2")]
    )

    sc = result.structured_content
    assert sc["updated"] == [1, 1, 2, 2], sc["failed"]
    assert client.overlaps == []
    assert client.stored == {1: ["a1", "a2"], 2: ["b1", "b2"]}


async def test_308_interleaved_input_is_reported_in_input_order():
    client = _LockingClient()

    result = await _update_on(
        client,
        [(1, "a1"), (2, "b1"), (1, "bad a2"), (None, "x"), (2, "b2")],
    )

    sc = result.structured_content
    assert sc["updated"] == [1, 2, 2], sc["failed"]
    assert [f["id"] for f in sc["failed"]] == [1, 0]
    assert sc["failed"][1]["error"] == "ticket_id is required"
    text = result.content[0].text
    assert (
        "Updated:\n  - #1\n  - #2\n  - #2\n\nFailed:\n  - #1: " in text
    ), text
    assert client.stored == {1: ["a1"], 2: ["b1", "b2"]}


async def test_308_a_failed_item_does_not_stop_the_later_ones():
    client = _LockingClient()

    result = await _update_on(
        client, [(3, "bad first"), (3, "second"), (3, "third")]
    )

    sc = result.structured_content
    assert sc["updated"] == [3, 3], sc["failed"]
    assert len(sc["failed"]) == 1
    assert "refused by the fake" in sc["failed"][0]["error"]
    assert client.stored == {3: ["second", "third"]}


async def test_308_an_item_that_raises_leaves_the_others_attempted():
    """gate_item is called outside ``_update_one``'s try, so it can
    raise out of an item: every other item is still attempted, the same
    ticket's later ones included, and the exception then propagates."""
    client = _LockingClient()

    async def gate(_client, fields, *_args, **_kwargs):
        if fields["comment"] == "boom":
            raise KeyError("gate broke")
        return GateItemResult()

    with patch(
        "trac_mcp_server.mcp.tools.ticket_batch.gate_item", gate
    ):
        with pytest.raises(KeyError, match="gate broke"):
            await _update_on(
                client,
                [(4, "boom"), (4, "a2"), (4, "a3"), (5, "b1")],
            )

    assert client.stored == {4: ["a2", "a3"], 5: ["b1"]}


@pytest.mark.live
async def test_live_batch_update_action_and_bare_status():
    """Real Trac (/trac_test), ticket #261: an item with action +
    resolution closes its ticket as fixed (the resolution remapped onto
    the action's field), while an item with a bare status is refused and
    its ticket is left as it was."""
    from tests.live_helpers import trac_test_config

    client = TracClient(trac_test_config())
    resolved_id = client.create_ticket(
        "#261 live test: batch action",
        "Throwaway; deleted by the test.",
        attributes={"owner": "agent_rpc"},
    )
    refused_id = client.create_ticket(
        "#261 live test: batch bare status",
        "Throwaway; deleted by the test.",
        attributes={"owner": "agent_rpc"},
    )
    try:
        result = await _handle_batch_update(
            client,
            {
                "updates": [
                    {
                        "ticket_id": resolved_id,
                        "action": "resolve",
                        "resolution": "fixed",
                        "comment": "closed through action",
                    },
                    {"ticket_id": refused_id, "status": "closed"},
                ]
            },
        )
        sc = result.structured_content
        assert sc["updated"] == [resolved_id], result.content[0].text
        assert sc["warnings"] == []
        assert [f["id"] for f in sc["failed"]] == [refused_id]
        assert "'status'" in sc["failed"][0]["error"]
        assert "action" in sc["failed"][0]["error"]

        resolved = client.get_ticket(resolved_id)[3]
        assert resolved["status"] == "closed"
        assert resolved["resolution"] == "fixed"

        refused = client.get_ticket(refused_id)[3]
        assert refused["status"] == "new"
        assert not refused.get("resolution")
    finally:
        client.delete_ticket(resolved_id)
        client.delete_ticket(refused_id)


@pytest.mark.live
async def test_live_batch_update_two_items_one_ticket():
    """Real Trac (/trac_test), ticket #308: two items for one ticket are
    applied one after the other, so both land and the second may cite
    the first's comment."""
    from tests.live_helpers import trac_test_config

    client = TracClient(trac_test_config())
    ticket_id = client.create_ticket(
        "#308 live test: batch same ticket",
        "Throwaway; deleted by the test.",
        attributes={"owner": "agent_rpc"},
    )
    try:
        result = await _handle_batch_update(
            client,
            {
                "updates": [
                    {"ticket_id": ticket_id, "comment": "first"},
                    {
                        "ticket_id": ticket_id,
                        "comment": "second, after comment:1",
                    },
                ]
            },
        )
        sc = result.structured_content
        assert sc["succeeded"] == 2, result.content[0].text
        assert sc["failed_count"] == 0

        comments = []
        for entry in client.get_ticket_changelog(ticket_id):
            if entry[2] == "comment" and entry[4]:
                parsed = TracClient.parse_comment_number(entry[3])
                assert parsed is not None, entry
                comments.append((parsed.cnum, entry[4]))
        assert comments == [
            (1, "first"),
            (2, "second, after comment:1"),
        ]
    finally:
        client.delete_ticket(ticket_id)


@pytest.mark.live
async def test_live_batch_delete_base_ts_per_item():
    """Real Trac (/trac_test), ticket #315: an item with the ticket's
    current _ts is deleted, an item with a stale base_ts is refused and
    its ticket still exists."""
    from tests.live_helpers import trac_test_config

    client = TracClient(trac_test_config())
    good_id = client.create_ticket(
        "#315 live test: batch delete match",
        "Throwaway; deleted by the test.",
        attributes={"owner": "agent_rpc"},
    )
    stale_id = client.create_ticket(
        "#315 live test: batch delete stale",
        "Throwaway; deleted by the test.",
        attributes={"owner": "agent_rpc"},
    )
    try:
        good_ts = str(client.get_ticket(good_id)[3]["_ts"])
        result = await _handle_batch_delete(
            client,
            {
                "tickets": [
                    {"ticket_id": good_id, "base_ts": good_ts},
                    {"ticket_id": stale_id, "base_ts": "1"},
                ]
            },
        )
        sc = result.structured_content
        assert sc["deleted"] == [good_id], result.content[0].text
        assert [f["id"] for f in sc["failed"]] == [stale_id]
        assert "was NOT deleted" in sc["failed"][0]["error"]

        # The refused ticket is still there.
        assert client.get_ticket(stale_id)[0] == stale_id
        # The deleted one is gone.
        with pytest.raises(xmlrpc.client.Fault):
            client.get_ticket(good_id)
    finally:
        for tid in (good_id, stale_id):
            try:
                client.delete_ticket(tid)
            except Exception:
                pass
