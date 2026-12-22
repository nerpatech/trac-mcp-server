"""
Integration tests for milestone tool dispatch in MCP server.

These tests verify that milestone tools are properly registered in handle_list_tools
and that milestone tool calls are correctly routed via ToolRegistry in server.py.
"""

import asyncio
import contextlib
import unittest
import uuid
import xmlrpc.client
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from trac_mcp_server.mcp.server import (
    PING_SPEC,
    handle_call_tool,
    handle_list_tools,
    set_registry,
)
from trac_mcp_server.mcp.tools import ALL_SPECS
from trac_mcp_server.mcp.tools.milestone import MILESTONE_SPECS
from trac_mcp_server.mcp.tools.registry import ToolRegistry


def _init_registry():
    """Initialize the global registry for testing."""
    registry = ToolRegistry([PING_SPEC] + ALL_SPECS)
    set_registry(registry)


def _clear_registry():
    """Clear the global registry after testing."""
    set_registry(None)


class TestMilestoneToolRegistration(unittest.TestCase):
    """Test milestone tools are registered in handle_list_tools."""

    def setUp(self):
        _init_registry()

    def tearDown(self):
        _clear_registry()

    def test_all_milestone_tools_registered(self):
        """Test all 5 milestone tools appear in handle_list_tools response."""
        tools = asyncio.run(handle_list_tools())
        tool_names = [t.name for t in tools]

        # Verify all 5 milestone tools are registered
        self.assertIn("milestone_list", tool_names)
        self.assertIn("milestone_get", tool_names)
        self.assertIn("milestone_create", tool_names)
        self.assertIn("milestone_update", tool_names)
        self.assertIn("milestone_delete", tool_names)

    def test_milestone_list_schema(self):
        """Test milestone_list has correct schema."""
        tools = asyncio.run(handle_list_tools())
        list_tool = next(t for t in tools if t.name == "milestone_list")

        # Should have no required parameters
        self.assertEqual(list_tool.input_schema["type"], "object")
        self.assertEqual(list_tool.input_schema["required"], [])
        self.assertEqual(
            set(list_tool.input_schema["properties"]),
            {"prefix", "details", "status"},
        )
        self.assertEqual(
            list_tool.input_schema["properties"]["status"]["enum"],
            ["all", "open", "completed"],
        )

    def test_milestone_get_schema(self):
        """Test milestone_get has correct schema."""
        tools = asyncio.run(handle_list_tools())
        get_tool = next(t for t in tools if t.name == "milestone_get")

        # Should require name
        self.assertIn("name", get_tool.input_schema["properties"])
        self.assertEqual(get_tool.input_schema["required"], ["name"])

    def test_milestone_create_schema(self):
        """Test milestone_create has correct schema with attributes."""
        tools = asyncio.run(handle_list_tools())
        create_tool = next(
            t for t in tools if t.name == "milestone_create"
        )

        # Should require name, attributes is optional
        self.assertIn("name", create_tool.input_schema["properties"])
        self.assertIn(
            "attributes", create_tool.input_schema["properties"]
        )
        self.assertEqual(create_tool.input_schema["required"], ["name"])

        # Attributes should have due, completed, description
        attrs_schema = create_tool.input_schema["properties"][
            "attributes"
        ]
        self.assertIn("due", attrs_schema["properties"])
        self.assertIn("completed", attrs_schema["properties"])
        self.assertIn("description", attrs_schema["properties"])

    def test_milestone_update_schema(self):
        """Test milestone_update has correct schema."""
        tools = asyncio.run(handle_list_tools())
        update_tool = next(
            t for t in tools if t.name == "milestone_update"
        )

        # Should require name and attributes
        self.assertIn("name", update_tool.input_schema["properties"])
        self.assertIn(
            "attributes", update_tool.input_schema["properties"]
        )
        self.assertEqual(
            sorted(update_tool.input_schema["required"]),
            ["attributes", "name"],
        )

    def test_milestone_delete_schema(self):
        """Test milestone_delete has correct schema."""
        tools = asyncio.run(handle_list_tools())
        delete_tool = next(
            t for t in tools if t.name == "milestone_delete"
        )

        # Should require name
        self.assertIn("name", delete_tool.input_schema["properties"])
        self.assertEqual(delete_tool.input_schema["required"], ["name"])

    def test_ticket_fields_registered(self):
        """Test ticket_fields tool is registered."""
        tools = asyncio.run(handle_list_tools())
        tool_names = [t.name for t in tools]
        self.assertIn("ticket_fields", tool_names)


class TestMilestoneToolDispatch(unittest.TestCase):
    """Test milestone tool calls are dispatched correctly."""

    def setUp(self):
        _init_registry()

    def tearDown(self):
        _clear_registry()

    @patch("trac_mcp_server.mcp.server.get_instances")
    @patch("trac_mcp_server.mcp.tools.milestone.run_sync")
    def test_list_milestones_dispatch(
        self, mock_run_sync, mock_get_instances
    ):
        """Test milestone_list is dispatched to handle_milestone_tool."""
        # Mock TracClient
        mock_client = MagicMock()
        mock_get_instances.return_value.get_client.return_value = (
            mock_client
        )

        # Mock run_sync to return milestone names
        async def mock_run_sync_impl(func, *args):
            return ["v1.0", "v2.0", "Future"]

        mock_run_sync.side_effect = mock_run_sync_impl

        # Call handle_call_tool
        result = asyncio.run(handle_call_tool("milestone_list", {}))

        # Verify result - now returns CallToolResult
        from mcp.types import CallToolResult

        self.assertIsInstance(result, CallToolResult)
        self.assertEqual(len(result.content), 1)
        self.assertEqual(result.content[0].type, "text")
        self.assertIn("v1.0", result.content[0].text)
        self.assertIn("v2.0", result.content[0].text)
        # Verify structured content
        self.assertIsNotNone(result.structured_content)
        self.assertEqual(
            result.structured_content["milestones"],
            ["v1.0", "v2.0", "Future"],
        )

    @patch("trac_mcp_server.mcp.server.get_instances")
    @patch("trac_mcp_server.mcp.tools.milestone.run_sync")
    def test_get_milestone_dispatch(
        self, mock_run_sync, mock_get_instances
    ):
        """Test milestone_get is dispatched to handle_milestone_tool."""
        # Mock TracClient
        mock_client = MagicMock()
        mock_get_instances.return_value.get_client.return_value = (
            mock_client
        )

        # Mock run_sync to return milestone data
        async def mock_run_sync_impl(func, *args):
            return {
                "name": "v1.0",
                "due": 0,
                "completed": 0,
                "description": "First release",
            }

        mock_run_sync.side_effect = mock_run_sync_impl

        # Call handle_call_tool
        result = asyncio.run(
            handle_call_tool("milestone_get", {"name": "v1.0"})
        )

        # Verify result - now returns CallToolResult
        from mcp.types import CallToolResult

        self.assertIsInstance(result, CallToolResult)
        self.assertEqual(len(result.content), 1)
        self.assertEqual(result.content[0].type, "text")
        self.assertIn("v1.0", result.content[0].text)
        self.assertIn("First release", result.content[0].text)
        # Verify structured content
        self.assertIsNotNone(result.structured_content)
        self.assertEqual(result.structured_content["name"], "v1.0")

    @patch("trac_mcp_server.mcp.server.get_instances")
    @patch("trac_mcp_server.mcp.tools.milestone.run_sync")
    def test_create_milestone_dispatch(
        self, mock_run_sync, mock_get_instances
    ):
        """Test milestone_create is dispatched to handle_milestone_tool."""
        # Mock TracClient
        mock_client = MagicMock()
        mock_get_instances.return_value.get_client.return_value = (
            mock_client
        )

        # Mock run_sync (create returns None)
        async def mock_run_sync_impl(func, *args):
            return None

        mock_run_sync.side_effect = mock_run_sync_impl

        # Call handle_call_tool
        result = asyncio.run(
            handle_call_tool(
                "milestone_create",
                {
                    "name": "v3.0",
                    "attributes": {"description": "Future work"},
                },
            )
        )

        # Verify result - now returns CallToolResult
        from mcp.types import CallToolResult

        self.assertIsInstance(result, CallToolResult)
        self.assertEqual(len(result.content), 1)
        self.assertEqual(result.content[0].type, "text")
        self.assertIn("Created milestone: v3.0", result.content[0].text)

    @patch("trac_mcp_server.mcp.server.get_instances")
    @patch("trac_mcp_server.mcp.tools.milestone.run_sync")
    def test_due_zero_string_is_unset_on_create_and_update(
        self, mock_run_sync, mock_get_instances
    ):
        """`due: "0"` is sent as 0 (no due date), like `completed: "0"`
        and an int 0, not refused as an unparseable date (#302)."""
        mock_get_instances.return_value.get_client.return_value = (
            MagicMock()
        )
        sent = []

        async def mock_run_sync_impl(func, *args):
            sent.append(args)
            return None

        mock_run_sync.side_effect = mock_run_sync_impl

        for tool in ("milestone_create", "milestone_update"):
            for due in ("0", 0):
                sent.clear()
                result = asyncio.run(
                    handle_call_tool(
                        tool,
                        {
                            "name": "v9",
                            "attributes": {
                                "due": due,
                                "completed": "0",
                            },
                        },
                    )
                )
                self.assertFalse(result.is_error, (tool, due))
                self.assertEqual(
                    sent[0][1], {"due": 0, "completed": 0}, (tool, due)
                )

    @patch("trac_mcp_server.mcp.server.get_instances")
    @patch("trac_mcp_server.mcp.tools.milestone.run_sync")
    def test_update_milestone_dispatch(
        self, mock_run_sync, mock_get_instances
    ):
        """Test milestone_update is dispatched to handle_milestone_tool."""
        # Mock TracClient
        mock_client = MagicMock()
        mock_get_instances.return_value.get_client.return_value = (
            mock_client
        )

        # Mock run_sync (update returns None)
        async def mock_run_sync_impl(func, *args):
            return None

        mock_run_sync.side_effect = mock_run_sync_impl

        # Call handle_call_tool
        result = asyncio.run(
            handle_call_tool(
                "milestone_update",
                {
                    "name": "v1.0",
                    "attributes": {
                        "completed": 0,
                        "description": "Updated",
                    },
                },
            )
        )

        # Verify result - now returns CallToolResult
        from mcp.types import CallToolResult

        self.assertIsInstance(result, CallToolResult)
        self.assertEqual(len(result.content), 1)
        self.assertEqual(result.content[0].type, "text")
        self.assertIn(
            "Updated milestone 'v1.0'", result.content[0].text
        )

    @patch("trac_mcp_server.mcp.server.get_instances")
    @patch("trac_mcp_server.mcp.tools.milestone.run_sync")
    def test_delete_milestone_dispatch(
        self, mock_run_sync, mock_get_instances
    ):
        """Test milestone_delete is dispatched to handle_milestone_tool."""
        # Mock TracClient
        mock_client = MagicMock()
        mock_get_instances.return_value.get_client.return_value = (
            mock_client
        )

        # Mock run_sync (delete returns None)
        async def mock_run_sync_impl(func, *args):
            return None

        mock_run_sync.side_effect = mock_run_sync_impl

        # Call handle_call_tool
        result = asyncio.run(
            handle_call_tool("milestone_delete", {"name": "old"})
        )

        # Verify result - now returns CallToolResult
        from mcp.types import CallToolResult

        self.assertIsInstance(result, CallToolResult)
        self.assertEqual(len(result.content), 1)
        self.assertEqual(result.content[0].type, "text")
        self.assertIn("Deleted milestone: old", result.content[0].text)

    @patch("trac_mcp_server.mcp.server.get_instances")
    @patch("trac_mcp_server.mcp.tools.ticket_read.run_sync")
    def test_ticket_fields_dispatch(
        self, mock_run_sync, mock_get_instances
    ):
        """Test ticket_fields is dispatched to handle_ticket_tool."""
        # Mock TracClient
        mock_client = MagicMock()
        mock_get_instances.return_value.get_client.return_value = (
            mock_client
        )

        # Mock run_sync to return field metadata
        async def mock_run_sync_impl(func, *args):
            return [
                {
                    "name": "summary",
                    "type": "text",
                    "label": "Summary",
                    "custom": False,
                },
                {
                    "name": "status",
                    "type": "select",
                    "label": "Status",
                    "options": ["new", "closed"],
                    "custom": False,
                },
                {
                    "name": "work_units",
                    "type": "text",
                    "label": "Work Units",
                    "custom": True,
                },
            ]

        mock_run_sync.side_effect = mock_run_sync_impl

        # Call handle_call_tool
        result = asyncio.run(handle_call_tool("ticket_fields", {}))

        # Verify result - now returns CallToolResult with structuredContent
        from mcp.types import CallToolResult

        self.assertIsInstance(result, CallToolResult)
        self.assertEqual(len(result.content), 1)
        self.assertEqual(result.content[0].type, "text")
        self.assertIn("summary", result.content[0].text)
        self.assertIn("Standard Fields:", result.content[0].text)
        self.assertIn("Custom Fields:", result.content[0].text)
        self.assertIn("work_units", result.content[0].text)
        # Verify structured content
        self.assertIsNotNone(result.structured_content)
        self.assertIn("fields", result.structured_content)
        self.assertEqual(len(result.structured_content["fields"]), 3)


class TestMilestoneListFilters(unittest.TestCase):
    """milestone_list with prefix, details and status."""

    NAMES = ["Release_7.0", "Release_7.1", "Release_7.2", "Release_8.0"]
    DATA = {
        "Release_7.0": {
            "name": "Release_7.0",
            "due": datetime(2024, 1, 1, 0, 0, 0),
            "completed": datetime(2024, 1, 5, 10, 0, 0),
            "description": "",
        },
        "Release_7.1": {
            "name": "Release_7.1",
            "due": 0,
            "completed": 0,
            "description": "",
        },
        # Release_7.2 does not load (absent from get_milestones)
        "Release_8.0": {
            "name": "Release_8.0",
            "due": datetime(2026, 12, 31, 0, 0, 0),
            "completed": 0,
            "description": "",
        },
    }

    def setUp(self):
        _init_registry()
        patcher = patch("trac_mcp_server.mcp.server.get_instances")
        self.mock_get_instances = patcher.start()
        self.addCleanup(patcher.stop)
        self.client = MagicMock()
        self.client.get_all_milestones.return_value = list(self.NAMES)
        self.client.get_milestones.side_effect = lambda names: {
            n: self.DATA[n] for n in names if n in self.DATA
        }
        self.mock_get_instances.return_value.get_client.return_value = (
            self.client
        )

    def tearDown(self):
        _clear_registry()

    def call(self, args):
        return asyncio.run(handle_call_tool("milestone_list", args))

    def test_no_arguments_lists_names_without_reading_details(self):
        result = self.call({})

        self.assertEqual(
            result.structured_content, {"milestones": self.NAMES}
        )
        self.client.get_milestones.assert_not_called()

    def test_prefix_keeps_only_matching_names(self):
        result = self.call({"prefix": "Release_7"})

        self.assertEqual(
            result.structured_content["milestones"],
            ["Release_7.0", "Release_7.1", "Release_7.2"],
        )
        self.assertNotIn("Release_8.0", result.content[0].text)

    def test_prefix_is_case_sensitive(self):
        result = self.call({"prefix": "release_7"})

        self.assertEqual(result.structured_content, {"milestones": []})
        self.assertIn("No milestones found", result.content[0].text)

    def test_details_reads_the_listed_milestones_in_one_batch(self):
        result = self.call({"prefix": "Release_7", "details": True})

        self.client.get_milestones.assert_called_once_with(
            ["Release_7.0", "Release_7.1", "Release_7.2"]
        )
        self.assertEqual(
            result.structured_content["details"],
            [
                {
                    "name": "Release_7.0",
                    "due": "2024-01-01T00:00:00",
                    "completed": "2024-01-05T10:00:00",
                },
                {"name": "Release_7.1", "due": None, "completed": None},
            ],
        )
        self.assertEqual(
            result.structured_content["failed"], ["Release_7.2"]
        )
        text = result.content[0].text
        self.assertIn(
            "Release_7.1 | due: (Not set) | completed: (Not set)", text
        )
        self.assertIn(
            "failed to load 1 milestone(s): Release_7.2", text
        )

    def test_status_all_keeps_a_failed_milestone_in_the_list(self):
        """status=all: a milestone that fails to load is still listed.

        `milestones` is the same with and without details, the header
        counts it, its line says it failed, and it stays in `failed`
        and out of `details`.
        """
        plain = self.call({"prefix": "Release_7"})
        result = self.call({"prefix": "Release_7", "details": True})

        self.assertEqual(
            result.structured_content["milestones"],
            plain.structured_content["milestones"],
        )
        self.assertEqual(
            result.structured_content["milestones"],
            ["Release_7.0", "Release_7.1", "Release_7.2"],
        )
        self.assertEqual(
            result.structured_content["failed"], ["Release_7.2"]
        )
        self.assertEqual(
            [d["name"] for d in result.structured_content["details"]],
            ["Release_7.0", "Release_7.1"],
        )
        text = result.content[0].text
        self.assertTrue(
            text.startswith(
                "3 milestone(s) starting with 'Release_7':\n"
            )
        )
        lines = text.split("\n")
        self.assertEqual(
            [line.split(" | ")[0] for line in lines[1:4]],
            ["Release_7.0", "Release_7.1", "Release_7.2"],
        )
        self.assertEqual(lines[3], "Release_7.2 | (failed to load)")
        self.assertIn(
            "failed to load 1 milestone(s): Release_7.2", text
        )
        self.assertIn("listed above without dates", text)
        self.assertIn("milestone_get", text)
        self.assertNotIn("not counted", text)

    def test_status_open_leaves_a_failed_milestone_out(self):
        result = self.call({"prefix": "Release_7", "status": "open"})

        self.assertEqual(
            result.structured_content["milestones"], ["Release_7.1"]
        )
        self.assertEqual(
            result.structured_content["failed"], ["Release_7.2"]
        )
        text = result.content[0].text
        self.assertIn("1 milestone(s) (open) starting with", text)
        self.assertNotIn("Release_7.2 |", text)
        self.assertIn(
            "failed to load 1 milestone(s): Release_7.2", text
        )
        self.assertIn("not counted", text)

    def test_status_completed_leaves_a_failed_milestone_out(self):
        result = self.call(
            {"prefix": "Release_7", "status": "completed"}
        )

        self.assertEqual(
            result.structured_content["milestones"], ["Release_7.0"]
        )
        self.assertEqual(
            result.structured_content["failed"], ["Release_7.2"]
        )
        text = result.content[0].text
        self.assertIn("1 milestone(s) (completed) starting with", text)
        self.assertNotIn("Release_7.2 |", text)
        self.assertIn("not counted", text)

    def test_empty_string_completed_counts_as_open(self):
        """An empty raw `completed` is unset: open, shown `(Not set)`."""
        data = {
            "Release_7.1": {
                "name": "Release_7.1",
                "due": "",
                "completed": "",
                "description": "",
            }
        }
        self.client.get_milestones.side_effect = lambda names: {
            n: data[n] for n in names if n in data
        }

        open_result = self.call(
            {"prefix": "Release_7.1", "status": "open"}
        )
        done_result = self.call(
            {"prefix": "Release_7.1", "status": "completed"}
        )

        self.assertEqual(
            open_result.structured_content["details"],
            [{"name": "Release_7.1", "due": None, "completed": None}],
        )
        self.assertIn(
            "Release_7.1 | due: (Not set) | completed: (Not set)",
            open_result.content[0].text,
        )
        self.assertEqual(
            done_result.structured_content["milestones"], []
        )

    def test_none_completed_counts_as_open(self):
        data = {
            "Release_7.1": {
                "name": "Release_7.1",
                "due": None,
                "completed": None,
            }
        }
        self.client.get_milestones.side_effect = lambda names: {
            n: data[n] for n in names if n in data
        }

        result = self.call({"prefix": "Release_7.1", "status": "open"})

        self.assertEqual(
            result.structured_content["details"],
            [{"name": "Release_7.1", "due": None, "completed": None}],
        )

    def test_prefix_matching_nothing_with_details_has_the_filtered_shape(
        self,
    ):
        result = self.call({"prefix": "Nope", "details": True})

        self.assertEqual(
            result.structured_content,
            {"milestones": [], "details": [], "failed": []},
        )
        self.assertEqual(
            result.content[0].text,
            "0 milestone(s) starting with 'Nope': none",
        )

    def test_prefix_matching_nothing_with_status_has_the_filtered_shape(
        self,
    ):
        result = self.call({"prefix": "Nope", "status": "completed"})

        self.assertEqual(
            result.structured_content,
            {"milestones": [], "details": [], "failed": []},
        )
        self.assertEqual(
            result.content[0].text,
            "0 milestone(s) (completed) starting with 'Nope': none",
        )

    def test_no_milestones_at_all_with_details_has_the_filtered_shape(
        self,
    ):
        self.client.get_all_milestones.return_value = []

        result = self.call({"details": True})

        self.assertEqual(
            result.structured_content,
            {"milestones": [], "details": [], "failed": []},
        )
        self.assertEqual(result.content[0].text, "0 milestone(s): none")
        self.client.get_milestones.assert_not_called()

    def test_nothing_matched_without_details_keeps_the_old_texts(self):
        result = self.call({"prefix": "Nope"})
        self.assertEqual(
            result.content[0].text,
            "No milestones found starting with 'Nope'.",
        )
        self.assertEqual(result.structured_content, {"milestones": []})

        self.client.get_all_milestones.return_value = []
        result = self.call({})
        self.assertEqual(result.content[0].text, "No milestones found.")
        self.assertEqual(result.structured_content, {"milestones": []})

    def test_status_open_keeps_milestones_without_completion_date(self):
        result = self.call({"status": "open"})

        self.assertEqual(
            result.structured_content["milestones"],
            ["Release_7.1", "Release_8.0"],
        )
        self.assertIn("2 milestone(s) (open):", result.content[0].text)

    def test_status_completed_keeps_milestones_with_completion_date(
        self,
    ):
        result = self.call(
            {"prefix": "Release_7", "status": "completed"}
        )

        self.assertEqual(
            result.structured_content["milestones"], ["Release_7.0"]
        )

    def test_status_without_match_says_none(self):
        result = self.call(
            {"prefix": "Release_8", "status": "completed"}
        )

        self.assertEqual(result.structured_content["milestones"], [])
        self.assertIn(
            "0 milestone(s) (completed) starting with 'Release_8': none",
            result.content[0].text,
        )

    def test_invalid_status_is_a_validation_error(self):
        result = self.call({"status": "closed"})

        self.assertTrue(result.is_error)
        self.assertIn("validation_error", result.content[0].text)
        self.client.get_all_milestones.assert_not_called()


class TestMilestoneToolErrors(unittest.TestCase):
    """Test milestone tool error handling."""

    def setUp(self):
        _init_registry()

    def tearDown(self):
        _clear_registry()

    @patch("trac_mcp_server.mcp.server.get_instances")
    @patch("trac_mcp_server.mcp.tools.milestone.run_sync")
    def test_milestone_not_found(
        self, mock_run_sync, mock_get_instances
    ):
        """Test error when milestone not found."""
        # Mock TracClient
        mock_client = MagicMock()
        mock_get_instances.return_value.get_client.return_value = (
            mock_client
        )

        # Mock run_sync to raise Fault
        async def mock_run_sync_impl(func, *args):
            raise xmlrpc.client.Fault(1, "Milestone not found")

        mock_run_sync.side_effect = mock_run_sync_impl

        # Call handle_call_tool
        result = asyncio.run(
            handle_call_tool("milestone_get", {"name": "missing"})
        )

        # Verify error response - now returns CallToolResult with isError=True
        from mcp.types import CallToolResult

        self.assertIsInstance(result, CallToolResult)
        self.assertTrue(result.is_error)
        self.assertEqual(len(result.content), 1)
        self.assertEqual(result.content[0].type, "text")
        self.assertIn("Error", result.content[0].text)
        self.assertIn("not found", result.content[0].text.lower())

    @patch("trac_mcp_server.mcp.server.get_instances")
    @patch("trac_mcp_server.mcp.tools.milestone.run_sync")
    def test_milestone_permission_error(
        self, mock_run_sync, mock_get_instances
    ):
        """Test error when user lacks TICKET_ADMIN permission."""
        # Mock TracClient
        mock_client = MagicMock()
        mock_get_instances.return_value.get_client.return_value = (
            mock_client
        )

        # Mock run_sync to raise permission Fault
        async def mock_run_sync_impl(func, *args):
            raise xmlrpc.client.Fault(403, "TICKET_ADMIN required")

        mock_run_sync.side_effect = mock_run_sync_impl

        # Call handle_call_tool
        result = asyncio.run(
            handle_call_tool(
                "milestone_create", {"name": "v4.0", "attributes": {}}
            )
        )

        # Verify error response - now returns CallToolResult with isError=True
        from mcp.types import CallToolResult

        self.assertIsInstance(result, CallToolResult)
        self.assertTrue(result.is_error)
        self.assertEqual(len(result.content), 1)
        self.assertEqual(result.content[0].type, "text")
        self.assertIn("Error", result.content[0].text)
        self.assertIn("permission", result.content[0].text.lower())

    @patch("trac_mcp_server.mcp.server.get_instances")
    def test_unknown_milestone_tool(self, mock_get_instances):
        """Test error for invalid milestone tool name."""
        # Mock TracClient
        mock_client = MagicMock()
        mock_get_instances.return_value.get_client.return_value = (
            mock_client
        )

        # Call with invalid tool name - should return error response, not raise exception
        result = asyncio.run(handle_call_tool("milestone_unknown", {}))

        # Verify error response - now returns CallToolResult with isError=True
        from mcp.types import CallToolResult

        self.assertIsInstance(result, CallToolResult)
        self.assertTrue(result.is_error)
        self.assertEqual(len(result.content), 1)
        self.assertEqual(result.content[0].type, "text")
        self.assertIn("Error", result.content[0].text)
        self.assertIn("Unknown", result.content[0].text)


# -- Live round-trip (create -> get -> list -> update -> delete) -------------


@pytest.mark.live
@pytest.mark.asyncio
async def test_live_milestone_lifecycle():
    """End-to-end on `/trac_test`: a milestone goes through every tool.

    Trac /trac_mcp_server #288. The only live check of the milestone
    tools was a standalone script that is now deleted; this is their live
    row.
    Calls go through ``ToolRegistry.call_tool``, as the server does, so a
    Trac fault comes back as the error result a client would see. The
    create runs outside the `try`, so a failed create reports its own
    error; if a later assertion fails before the delete, `finally`
    removes the milestone without masking that failure. A milestone this
    row leaves behind (a killed run) is not swept: Trac keeps no
    modification time for one (see ``tests/live_helpers.py``), so it is
    named ``t288-<hex8>`` and removed by hand.
    """
    from tests.live_helpers import trac_test_client

    client = trac_test_client()
    registry = ToolRegistry(MILESTONE_SPECS)
    name = f"t288-{uuid.uuid4().hex[:8]}"

    created = await registry.call_tool(
        "milestone_create",
        {"name": name, "attributes": {"description": "before"}},
        client,
    )
    assert not created.is_error, created.content[0].text

    deleted = None
    try:
        got = await registry.call_tool(
            "milestone_get", {"name": name}, client
        )
        assert not got.is_error, got.content[0].text
        assert got.structured_content is not None
        assert got.structured_content["name"] == name
        assert got.structured_content["description"] == "before"
        assert got.structured_content["completed"] is None

        listed = await registry.call_tool(
            "milestone_list", {"prefix": name}, client
        )
        assert not listed.is_error, listed.content[0].text
        assert listed.structured_content == {"milestones": [name]}

        updated = await registry.call_tool(
            "milestone_update",
            {"name": name, "attributes": {"description": "after"}},
            client,
        )
        assert not updated.is_error, updated.content[0].text

        reread = await registry.call_tool(
            "milestone_get", {"name": name}, client
        )
        assert not reread.is_error, reread.content[0].text
        assert reread.structured_content is not None
        assert reread.structured_content["description"] == "after"

        deleted = await registry.call_tool(
            "milestone_delete", {"name": name}, client
        )
        assert not deleted.is_error, deleted.content[0].text

        gone = await registry.call_tool(
            "milestone_get", {"name": name}, client
        )
        assert gone.is_error is True
        # An error result carries its type only as the text's first
        # line (build_error_response has no structured form).
        assert gone.content[0].text.startswith("Error (not_found):")
    finally:
        if deleted is None or deleted.is_error:
            # The body failed before the delete took effect: clean up,
            # and let the original failure propagate rather than mask it.
            with contextlib.suppress(Exception):
                await registry.call_tool(
                    "milestone_delete", {"name": name}, client
                )


if __name__ == "__main__":
    unittest.main()
