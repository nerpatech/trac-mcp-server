"""
Tests for wiki MCP tool handlers.

These tests verify wiki tool definitions, cursor encoding/decoding,
and handler behavior with mocked TracClient.
"""

import asyncio
import base64
import json
import unittest
import xmlrpc.client
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from trac_mcp_server.config import Config
from trac_mcp_server.core.client import (
    WikiPageConflict,
    WikiPageExists,
    WikiPageNotModified,
)
from trac_mcp_server.mcp.tools import WIKI_TOOLS
from trac_mcp_server.mcp.tools.errors import format_timestamp
from trac_mcp_server.mcp.tools.registry import ToolRegistry
from trac_mcp_server.mcp.tools.wiki_read import (
    _handle_get,
    _handle_get_history,
    _handle_recent_changes,
    _handle_search,
    decode_cursor,
    encode_cursor,
)
from trac_mcp_server.mcp.tools.wiki_write import (
    WIKI_WRITE_SPECS,
    _handle_create,
    _handle_delete,
    _handle_update,
)

# The server has no tracrpc_comment conditional put (Trac
# /trac_mcp_server #129): put_wiki_page falls back to its client-side
# precheck, which is the path the stand-ins below were written for.
_NO_PLUGIN = xmlrpc.client.Fault(
    -32601, 'RPC method "wiki.putPageIfVersion" not found'
)


class TestCursorEncoding(unittest.TestCase):
    """Test cursor encoding and decoding."""

    def test_encode_cursor(self):
        """Test encode_cursor creates valid base64."""
        cursor = encode_cursor(10, 100)

        # Should be valid base64
        self.assertIsInstance(cursor, str)

        # Should be decodable
        decoded = base64.b64decode(cursor.encode("utf-8"))
        data = json.loads(decoded.decode("utf-8"))

        self.assertEqual(data["offset"], 10)
        self.assertEqual(data["total"], 100)

    def test_decode_cursor(self):
        """Test decode_cursor returns correct offset and total."""
        cursor = encode_cursor(20, 150)
        offset, total = decode_cursor(cursor)

        self.assertEqual(offset, 20)
        self.assertEqual(total, 150)

    def test_decode_cursor_invalid(self):
        """Test decode_cursor raises ValueError on invalid input."""
        with self.assertRaises(ValueError):
            decode_cursor("not-valid-base64")

        with self.assertRaises(ValueError):
            # Valid base64 but not valid JSON
            invalid = base64.b64encode(b"not json").decode("utf-8")
            decode_cursor(invalid)

        with self.assertRaises(ValueError):
            # Valid JSON but missing required keys
            invalid_json = json.dumps({"foo": "bar"})
            invalid = base64.b64encode(
                invalid_json.encode("utf-8")
            ).decode("utf-8")
            decode_cursor(invalid)


class TestWikiTools(unittest.TestCase):
    """Test WIKI_TOOLS definitions."""

    def test_sixteen_tools_defined(self):
        """Test WIKI_TOOLS contains exactly 16 tools.

        5 read (wiki_get, wiki_search, wiki_recent_changes,
        wiki_get_history, wiki_diff) + 1 conventions (wiki_conventions) + 3 write (create, update, delete) +
        3 file (wiki_file_push, wiki_file_pull, wiki_file_detect_format) +
        4 attachment (put, get, list, delete).
        """
        self.assertEqual(len(WIKI_TOOLS), 16)

    def test_tool_names(self):
        """Test tool names are correct."""
        tool_names = [tool.name for tool in WIKI_TOOLS]

        self.assertIn("wiki_get", tool_names)
        self.assertIn("wiki_search", tool_names)
        self.assertIn("wiki_create", tool_names)
        self.assertIn("wiki_update", tool_names)
        self.assertIn("wiki_delete", tool_names)
        self.assertIn("wiki_recent_changes", tool_names)
        self.assertIn("wiki_get_history", tool_names)

    def test_wiki_get_history_schema(self):
        """Test wiki_get_history has correct required fields."""
        history_tool = next(
            t for t in WIKI_TOOLS if t.name == "wiki_get_history"
        )

        self.assertIn(
            "page_name", history_tool.input_schema["properties"]
        )
        self.assertIn("limit", history_tool.input_schema["properties"])
        self.assertEqual(
            history_tool.input_schema["required"], ["page_name"]
        )

    def test_wiki_get_schema(self):
        """Test wiki_get has correct required fields."""
        get_tool = next(t for t in WIKI_TOOLS if t.name == "wiki_get")

        self.assertIn("page_name", get_tool.input_schema["properties"])
        self.assertIn("version", get_tool.input_schema["properties"])
        self.assertEqual(
            get_tool.input_schema["required"], ["page_name"]
        )

    def test_wiki_search_schema(self):
        """Test wiki_search has correct required fields."""
        search_tool = next(
            t for t in WIKI_TOOLS if t.name == "wiki_search"
        )

        self.assertIn("query", search_tool.input_schema["properties"])
        self.assertIn("prefix", search_tool.input_schema["properties"])
        self.assertIn("limit", search_tool.input_schema["properties"])
        self.assertIn("cursor", search_tool.input_schema["properties"])
        self.assertEqual(
            search_tool.input_schema["required"], ["query"]
        )

    def test_wiki_create_schema(self):
        """Test wiki_create has correct required fields."""
        create_tool = next(
            t for t in WIKI_TOOLS if t.name == "wiki_create"
        )

        self.assertIn(
            "page_name", create_tool.input_schema["properties"]
        )
        self.assertIn("content", create_tool.input_schema["properties"])
        self.assertIn("comment", create_tool.input_schema["properties"])
        self.assertEqual(
            create_tool.input_schema["required"],
            ["page_name", "content"],
        )

    def test_wiki_update_schema(self):
        """Test wiki_update has correct required fields."""
        update_tool = next(
            t for t in WIKI_TOOLS if t.name == "wiki_update"
        )

        self.assertIn(
            "page_name", update_tool.input_schema["properties"]
        )
        self.assertIn("content", update_tool.input_schema["properties"])
        self.assertIn("version", update_tool.input_schema["properties"])
        self.assertIn("comment", update_tool.input_schema["properties"])
        self.assertEqual(
            update_tool.input_schema["required"],
            ["page_name", "content", "version"],
        )

    def test_wiki_delete_schema(self):
        """Test wiki_delete has correct required fields."""
        delete_tool = next(
            t for t in WIKI_TOOLS if t.name == "wiki_delete"
        )

        self.assertIn(
            "page_name", delete_tool.input_schema["properties"]
        )
        self.assertEqual(
            delete_tool.input_schema["required"], ["page_name"]
        )
        # Verify description mentions warning about irreversibility
        self.assertIsNotNone(delete_tool.description)
        self.assertIn("cannot be undone", delete_tool.description or "")
        self.assertIn("WIKI_DELETE", delete_tool.description or "")


class TestFormatTimestamp(unittest.TestCase):
    """Test format_timestamp helper."""

    def test_datetime_input(self):
        """Test formatting datetime objects."""
        dt = datetime(2026, 2, 1, 14, 30, 0)
        result = format_timestamp(dt)

        self.assertEqual(result, "2026-02-01 14:30")

    def test_int_timestamp_input(self):
        """Test formatting integer timestamps."""
        # 2026-02-01 14:30:00 UTC
        timestamp = 1769982600
        result = format_timestamp(timestamp)

        # Should be formatted (local time may differ)
        self.assertIn("2026-02-01", result)

    def test_float_timestamp_input(self):
        """Test formatting float timestamps."""
        timestamp = 1769982600.5
        result = format_timestamp(timestamp)

        # Should be formatted
        self.assertIn("2026-02-01", result)

    def test_string_passthrough(self):
        """Test string values pass through."""
        result = format_timestamp("2026-02-01")

        self.assertEqual(result, "2026-02-01")


class TestHandleGet(unittest.TestCase):
    """Test _handle_get handler."""

    def setUp(self):
        """Set up mock client."""
        self.mock_client = MagicMock()

    def test_handle_get_success(self):
        """Test _handle_get formats response correctly."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync_limited"
        ) as mock_run_sync_limited:
            # Set up run_sync_limited to return values directly (not coroutines)
            mock_run_sync_limited.side_effect = [
                {  # get_wiki_page_info result (read first, #292)
                    "name": "TestPage",
                    "version": 5,
                    "author": "alice",
                    "lastModified": datetime(2026, 2, 1, 14, 0, 0),
                },
                "= Test Page =\n\nTest content.",  # get_wiki_page result
            ]

            # Call handler
            result = asyncio.run(
                _handle_get(self.mock_client, {"page_name": "TestPage"})
            )

            # Verify response - now returns CallToolResult
            from mcp.types import CallToolResult

            self.assertIsInstance(result, CallToolResult)
            self.assertEqual(len(result.content), 1)
            text = result.content[0].text

            self.assertIn("# TestPage", text)
            self.assertIn("Version: 5", text)
            self.assertIn("Author: alice", text)
            self.assertIn("2026-02-01 14:00", text)
            # Verify structured content
            self.assertIsNotNone(result.structured_content)
            self.assertEqual(
                result.structured_content["name"], "TestPage"
            )
            self.assertEqual(result.structured_content["version"], 5)

    def test_handle_get_missing_page_name(self):
        """Test _handle_get returns error when page_name is missing."""
        result = asyncio.run(_handle_get(self.mock_client, {}))

        self.assertTrue(result.is_error)
        self.assertEqual(len(result.content), 1)
        text = result.content[0].text

        self.assertIn("Error (validation_error)", text)
        self.assertIn("page_name is required", text)


class TestHandleGetPinned(unittest.TestCase):
    """wiki_get reads the version first and the content at it, so the
    version reported is the one the text is of (Trac /trac_mcp_server
    #292)."""

    def _client(self, info, content="= T =\n"):
        client = MagicMock()
        self.order = []
        client.get_wiki_page_info.side_effect = lambda *a, **k: (
            self.order.append(("info", a)) or info
        )
        client.get_wiki_page.side_effect = lambda *a, **k: (
            self.order.append(("content", a)) or content
        )
        return client

    def test_info_is_read_before_the_content(self):
        client = self._client({"version": 5, "author": "a"})

        result = asyncio.run(_handle_get(client, {"page_name": "P"}))

        self.assertFalse(result.is_error)
        self.assertEqual(
            [k for k, _ in self.order], ["info", "content"]
        )

    def test_the_content_is_read_at_the_infos_version(self):
        client = self._client({"version": 5, "author": "a"})

        result = asyncio.run(_handle_get(client, {"page_name": "P"}))

        client.get_wiki_page_info.assert_called_once_with("P", None)
        client.get_wiki_page.assert_called_once_with("P", 5)
        self.assertEqual(result.structured_content["version"], 5)

    def test_a_requested_version_is_passed_to_both_reads(self):
        client = self._client({"version": 3, "author": "a"})

        result = asyncio.run(
            _handle_get(client, {"page_name": "P", "version": 3})
        )

        client.get_wiki_page_info.assert_called_once_with("P", 3)
        client.get_wiki_page.assert_called_once_with("P", 3)
        self.assertEqual(result.structured_content["version"], 3)

    def test_an_unusable_version_reads_the_content_unpinned(self):
        for info in ({}, {"version": 0}):
            with self.subTest(info=info):
                client = self._client(info)

                result = asyncio.run(
                    _handle_get(client, {"page_name": "P"})
                )

                self.assertFalse(result.is_error)
                client.get_wiki_page.assert_called_once_with("P", None)
                # The output is as it was: the info's own "version" key,
                # defaulting to 1 when it has none.
                self.assertEqual(
                    result.structured_content["version"],
                    info.get("version", 1),
                )

    def test_an_info_answer_of_zero_returns_the_unpinned_content(self):
        client = self._client(0)

        result = asyncio.run(_handle_get(client, {"page_name": "P"}))

        self.assertFalse(result.is_error)
        client.get_wiki_page.assert_called_once_with("P", None)
        self.assertIn("= T =", result.content[0].text)
        self.assertEqual(result.structured_content["version"], 1)
        self.assertEqual(result.structured_content["author"], "unknown")

    def test_not_found_from_either_read_is_still_raised(self):
        for failing in ("get_wiki_page_info", "get_wiki_page"):
            with self.subTest(failing=failing):
                client = self._client({"version": 5})
                getattr(
                    client, failing
                ).side_effect = xmlrpc.client.Fault(
                    1, "Page P does not exist"
                )

                with self.assertRaises(xmlrpc.client.Fault):
                    asyncio.run(_handle_get(client, {"page_name": "P"}))


class TestInfoVersionHelper(unittest.TestCase):
    """_info_version lives in the read-only module; the write module
    imports it (Trac /trac_mcp_server #292)."""

    def test_wiki_read_does_not_import_the_write_module(self):
        import inspect

        from trac_mcp_server.mcp.tools import wiki_read

        source = inspect.getsource(wiki_read)
        self.assertNotIn("wiki_file import", source)
        self.assertNotIn(".wiki_file", source)

    def test_wiki_file_uses_the_same_helper(self):
        from trac_mcp_server.mcp.tools import wiki_file, wiki_read

        self.assertIs(wiki_file._info_version, wiki_read._info_version)

    def test_only_a_positive_int_is_a_version(self):
        from trac_mcp_server.mcp.tools.wiki_read import _info_version

        self.assertEqual(_info_version({"version": 5}), 5)
        for bad in (
            {},
            0,
            None,
            "x",
            {"version": 0},
            {"version": None},
            {"version": "5"},
            {"version": True},
            {"version": 2.5},
        ):
            with self.subTest(info=bad):
                self.assertIsNone(_info_version(bad))

    def test_the_wiki_get_description_says_the_read_is_pinned(self):
        tool = next(t for t in WIKI_TOOLS if t.name == "wiki_get")
        text = " ".join(tool.description.split())
        self.assertIn("version", text)
        self.assertIn("read first", text)


class TestHandleSearch(unittest.TestCase):
    """Test _handle_search handler."""

    def setUp(self):
        """Set up mock client."""
        self.mock_client = MagicMock()

    def test_handle_search_success(self):
        """Test _handle_search returns paginated results."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read._search_wiki_pages"
        ) as mock_run_sync:
            # Return search results directly
            mock_run_sync.return_value = [
                {
                    "name": "PageOne",
                    "score": 2.5,
                    "snippet": "matched text in page one",
                },
                {
                    "name": "PageTwo",
                    "score": 1.25,
                    "snippet": "matched text in page two",
                },
                {
                    "name": "PageThree",
                    "score": 0.5,
                    "snippet": "matched text in page three",
                },
            ]

            # Call handler with limit=2
            result = asyncio.run(
                _handle_search(
                    self.mock_client, {"query": "test", "limit": 2}
                )
            )

            # Verify response
            from mcp.types import CallToolResult

            self.assertIsInstance(result, CallToolResult)
            self.assertEqual(len(result.content), 1)
            text = result.content[0].text

            self.assertIn("Found 3 wiki pages", text)
            self.assertIn("**PageOne**", text)
            self.assertIn("**PageTwo**", text)
            self.assertNotIn("**PageThree**", text)
            self.assertIn("cursor", text)  # Should have next cursor
            # the score is shown next to the snippet, to 2 decimals
            self.assertIn(
                "**PageOne** (score 2.50)\n  matched text in page one",
                text,
            )
            self.assertIn("(score 1.25)", text)

    def test_handle_search_with_prefix(self):
        """Test _handle_search passes prefix down to the search."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read._search_wiki_pages"
        ) as mock_run_sync:
            # The search applies the prefix before ranking; the
            # handler only paginates what it returns.
            mock_run_sync.return_value = [
                {"name": "User/Alice", "score": 2.0, "snippet": "a"},
                {"name": "User/Bob", "score": 1.0, "snippet": "b"},
            ]

            # Call handler with prefix filter
            result = asyncio.run(
                _handle_search(
                    self.mock_client,
                    {"query": "test", "prefix": "User/"},
                )
            )

            # Verify response
            from mcp.types import CallToolResult

            self.assertIsInstance(result, CallToolResult)
            self.assertEqual(len(result.content), 1)
            text = result.content[0].text

            self.assertIn("Found 2 wiki pages", text)
            self.assertIn("**User/Alice**", text)
            self.assertIn("**User/Bob**", text)
            mock_run_sync.assert_called_once_with(
                self.mock_client, "test", "User/"
            )

    def test_handle_search_without_prefix_passes_none(self):
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read._search_wiki_pages"
        ) as mock_run_sync:
            mock_run_sync.return_value = []
            result = asyncio.run(
                _handle_search(self.mock_client, {"query": "test"})
            )
            mock_run_sync.assert_called_once_with(
                self.mock_client, "test", None
            )
            self.assertEqual(
                result.content[0].text,
                "No wiki pages found matching query.",
            )

    def test_handle_search_empty_with_prefix_names_the_prefix(self):
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read._search_wiki_pages"
        ) as mock_run_sync:
            mock_run_sync.return_value = []
            result = asyncio.run(
                _handle_search(
                    self.mock_client,
                    {"query": "test", "prefix": "User/"},
                )
            )
            self.assertEqual(
                result.content[0].text,
                "No wiki pages found matching query with prefix"
                " 'User/'.",
            )

    def test_handle_search_query_without_searchable_words(self):
        """A query of stopwords and one-character words has no terms:
        say so, rather than "No wiki pages found"."""
        for query in ("why was the", "a", "I a", "?! --"):
            with patch(
                "trac_mcp_server.mcp.tools.wiki_read._search_wiki_pages"
            ) as mock_run_sync:
                result = asyncio.run(
                    _handle_search(self.mock_client, {"query": query})
                )
            self.assertTrue(result.is_error, query)
            text = result.content[0].text
            self.assertIn("Error (validation_error)", text)
            self.assertIn(
                "The query has no searchable words: stopwords and"
                " one-character words are ignored.",
                text,
            )
            mock_run_sync.assert_not_called()

    def test_handle_search_missing_query(self):
        """Test _handle_search returns error when query is missing."""
        result = asyncio.run(_handle_search(self.mock_client, {}))

        self.assertTrue(result.is_error)
        self.assertEqual(len(result.content), 1)
        text = result.content[0].text

        self.assertIn("Error (validation_error)", text)
        self.assertIn("query is required", text)


class TestHandleRecentChanges(unittest.TestCase):
    """Test _handle_recent_changes handler."""

    def setUp(self):
        """Set up mock client."""
        self.mock_client = MagicMock()

    def test_recent_changes_success(self):
        """Test _handle_recent_changes returns formatted page list."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync"
        ) as mock_run_sync:
            mock_run_sync.return_value = [
                {
                    "name": "PageA",
                    "author": "alice",
                    "lastModified": 1707900000,
                    "version": 3,
                },
                {
                    "name": "PageB",
                    "author": "bob",
                    "lastModified": 1707800000,
                    "version": 1,
                },
            ]

            result = asyncio.run(
                _handle_recent_changes(
                    self.mock_client, {"since_days": 30}
                )
            )

            from mcp.types import CallToolResult

            self.assertIsInstance(result, CallToolResult)
            text = result.content[0].text

            self.assertIn("PageA", text)
            self.assertIn("PageB", text)
            self.assertIn("alice", text)
            self.assertIn("bob", text)
            self.assertIn("30 days", text)

            # Verify structured content
            self.assertIsNotNone(result.structured_content)
            self.assertEqual(len(result.structured_content["pages"]), 2)
            self.assertEqual(
                result.structured_content["since_days"], 30
            )

    def test_recent_changes_default_days(self):
        """Test _handle_recent_changes uses default since_days=30 when not provided."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync"
        ) as mock_run_sync:
            mock_run_sync.return_value = [
                {
                    "name": "RecentPage",
                    "author": "charlie",
                    "lastModified": 1707900000,
                    "version": 2,
                },
            ]

            result = asyncio.run(
                _handle_recent_changes(self.mock_client, {})
            )

            from mcp.types import CallToolResult

            self.assertIsInstance(result, CallToolResult)
            text = result.content[0].text

            # Default is 30 days
            self.assertIn("30 days", text)
            self.assertEqual(
                result.structured_content["since_days"], 30
            )

            # Verify run_sync was called (client.get_recent_wiki_changes)
            mock_run_sync.assert_called_once()

    def test_recent_changes_empty(self):
        """Test _handle_recent_changes with no results."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync"
        ) as mock_run_sync:
            mock_run_sync.return_value = []

            result = asyncio.run(
                _handle_recent_changes(
                    self.mock_client, {"since_days": 7}
                )
            )

            from mcp.types import CallToolResult

            self.assertIsInstance(result, CallToolResult)
            text = result.content[0].text

            self.assertIn("No wiki pages modified", text)
            self.assertIn("7 days", text)
            self.assertEqual(result.structured_content["pages"], [])

    def test_recent_changes_with_limit(self):
        """Test _handle_recent_changes respects limit parameter."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync"
        ) as mock_run_sync:
            # Return more results than the limit
            mock_run_sync.return_value = [
                {
                    "name": f"Page{i}",
                    "author": "alice",
                    "lastModified": 1707900000 - i * 1000,
                    "version": 1,
                }
                for i in range(10)
            ]

            result = asyncio.run(
                _handle_recent_changes(self.mock_client, {"limit": 3})
            )

            from mcp.types import CallToolResult

            self.assertIsInstance(result, CallToolResult)
            text = result.content[0].text

            # Should show "showing 3 of 10"
            self.assertIn("showing 3 of 10", text)
            # Structured content should only have 3 pages
            self.assertEqual(len(result.structured_content["pages"]), 3)

    def test_recent_changes_xmlrpc_datetime(self):
        """Test _handle_recent_changes handles xmlrpc.client.DateTime timestamps."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync"
        ) as mock_run_sync:
            # Use xmlrpc.client.DateTime like the real server returns
            xml_dt = xmlrpc.client.DateTime("20260201T14:00:00")
            mock_run_sync.return_value = [
                {
                    "name": "XmlRpcPage",
                    "author": "admin",
                    "lastModified": xml_dt,
                    "version": 5,
                },
            ]

            result = asyncio.run(
                _handle_recent_changes(
                    self.mock_client, {"since_days": 30}
                )
            )

            from mcp.types import CallToolResult

            self.assertIsInstance(result, CallToolResult)
            text = result.content[0].text

            self.assertIn("XmlRpcPage", text)
            self.assertIn("admin", text)
            # A DateTime shows as its compact wire value, like every
            # other kind of lastModified (Trac #270)
            self.assertIn("modified: 20260201T14:00:00 by admin", text)


class TestHandleGetHistory(unittest.TestCase):
    """Test _handle_get_history handler."""

    def setUp(self):
        """Set up mock client."""
        self.mock_client = MagicMock()

    def _build_info_responses(self, current_version: int) -> list:
        """Build fake get_wiki_page_info responses.

        Returns (current_info, v5_info, v4_info, v3_info, v2_info, v1_info).
        The first call is the unversioned lookup, then each per-version call.
        """
        current = {
            "name": "WikiStart",
            "version": current_version,
            "author": f"alice{current_version}",
            "lastModified": datetime(2026, 3, 1, 14, 0, 0),
            "comment": f"revision {current_version} comment",
        }
        versioned = [
            {
                "name": "WikiStart",
                "version": v,
                "author": f"alice{v}",
                "lastModified": datetime(2026, 3, 1, 14, 0, 0),
                "comment": f"revision {v} comment",
            }
            for v in range(current_version, 0, -1)
        ]
        return [current] + versioned

    def test_handle_get_history_success(self):
        """_handle_get_history returns revisions newest-first."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync_limited"
        ) as mock_run_sync_limited:
            mock_run_sync_limited.side_effect = (
                self._build_info_responses(5)
            )

            result = asyncio.run(
                _handle_get_history(
                    self.mock_client, {"page_name": "WikiStart"}
                )
            )

            from mcp.types import CallToolResult

            self.assertIsInstance(result, CallToolResult)
            self.assertFalse(getattr(result, "is_error", False))

            structured = result.structured_content
            self.assertIsNotNone(structured)
            self.assertEqual(structured["page_name"], "WikiStart")

            revisions = structured["revisions"]
            self.assertEqual(len(revisions), 5)
            # Newest first
            self.assertEqual(revisions[0]["version"], 5)
            self.assertEqual(revisions[-1]["version"], 1)
            # Comment preserved
            self.assertEqual(
                revisions[0]["comment"], "revision 5 comment"
            )
            self.assertEqual(
                revisions[-1]["comment"], "revision 1 comment"
            )
            # Text content has header
            text = result.content[0].text
            self.assertIn("# WikiStart history", text)
            self.assertIn("v5 by alice5", text)
            self.assertIn("revision 5 comment", text)

    def test_handle_get_history_fetches_in_windows(self):
        """Versions are fetched concurrently in windows of _INFO_WINDOW,
        newest-first, with a Fault or a non-dict answer skipping that
        version (#302)."""
        from trac_mcp_server.mcp.tools.wiki_read import _INFO_WINDOW

        current_version = 40
        state = {"now": 0, "max": 0, "calls": 0}

        def info(v):
            return {
                "name": "P",
                "version": v,
                "author": f"a{v}",
                "lastModified": datetime(2026, 3, 1, 14, 0, 0),
                "comment": f"c{v}",
            }

        async def fake(func, page, version=None):
            if version is None:
                return info(current_version)
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            state["calls"] += 1
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            state["now"] -= 1
            if version == 37:
                raise xmlrpc.client.Fault(1, "gap")
            if version == 20:
                return 0
            return info(version)

        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync_limited",
            fake,
        ):
            result = asyncio.run(
                _handle_get_history(
                    self.mock_client, {"page_name": "P"}
                )
            )
        got = [
            r["version"] for r in result.structured_content["revisions"]
        ]
        expected = [
            v
            for v in range(current_version, 0, -1)
            if v not in (37, 20)
        ]
        self.assertEqual(got, expected)
        self.assertEqual(state["calls"], current_version)
        self.assertGreater(state["max"], 1)
        self.assertLessEqual(state["max"], _INFO_WINDOW)

    def test_handle_get_history_limit_counts_skipped(self):
        """limit cuts the version range before skips are applied."""

        async def fake(func, page, version=None):
            if version is None:
                return {"version": 10}
            if version == 9:
                return 0
            return {
                "name": "P",
                "version": version,
                "author": "a",
                "lastModified": datetime(2026, 3, 1, 14, 0, 0),
                "comment": "",
            }

        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync_limited",
            fake,
        ):
            result = asyncio.run(
                _handle_get_history(
                    self.mock_client, {"page_name": "P", "limit": 3}
                )
            )
        got = [
            r["version"] for r in result.structured_content["revisions"]
        ]
        self.assertEqual(got, [10, 8])

    def test_handle_get_history_with_limit(self):
        """_handle_get_history respects limit parameter."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync_limited"
        ) as mock_run_sync_limited:
            # Current version lookup + 3 versioned calls (limit=3)
            responses = self._build_info_responses(5)
            # Trim to current + first 3 versions only
            mock_run_sync_limited.side_effect = responses[:4]

            result = asyncio.run(
                _handle_get_history(
                    self.mock_client,
                    {"page_name": "WikiStart", "limit": 3},
                )
            )

            revisions = result.structured_content["revisions"]
            self.assertEqual(len(revisions), 3)
            self.assertEqual(
                [r["version"] for r in revisions], [5, 4, 3]
            )

    def test_handle_get_history_preserves_comment_field(self):
        """_handle_get_history preserves comment field in structuredContent."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync_limited"
        ) as mock_run_sync_limited:
            mock_run_sync_limited.side_effect = [
                {
                    "name": "WikiStart",
                    "version": 2,
                    "author": "alice",
                    "lastModified": datetime(2026, 3, 1, 14, 0, 0),
                    "comment": "initial",
                },
                {
                    "name": "WikiStart",
                    "version": 2,
                    "author": "bob",
                    "lastModified": datetime(2026, 3, 1, 15, 0, 0),
                    "comment": "auto-pm: ticket #42",
                },
                {
                    "name": "WikiStart",
                    "version": 1,
                    "author": "alice",
                    "lastModified": datetime(2026, 3, 1, 14, 0, 0),
                    "comment": "first edit",
                },
            ]

            result = asyncio.run(
                _handle_get_history(
                    self.mock_client, {"page_name": "WikiStart"}
                )
            )

            revisions = result.structured_content["revisions"]
            self.assertEqual(len(revisions), 2)
            # Attribution marker preserved exactly
            self.assertEqual(
                revisions[0]["comment"], "auto-pm: ticket #42"
            )
            self.assertEqual(revisions[1]["comment"], "first edit")

    def test_handle_get_history_missing_page_name(self):
        """_handle_get_history returns validation error when page_name missing."""
        result = asyncio.run(_handle_get_history(self.mock_client, {}))

        self.assertTrue(result.is_error)
        text = result.content[0].text
        self.assertIn("validation_error", text)
        self.assertIn("page_name is required", text)

    def test_handle_get_history_nonexistent_page_is_not_found(self):
        """getPageInfo answers a missing page with 0, not a fault; that is
        not_found with wiki_get's wording, not a server_error (#121)."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync_limited"
        ) as mock_run_sync_limited:
            mock_run_sync_limited.side_effect = [0]

            result = asyncio.run(
                _handle_get_history(
                    self.mock_client, {"page_name": "NoSuchPage"}
                )
            )

            self.assertTrue(result.is_error)
            text = result.content[0].text
            self.assertIn("not_found", text)
            self.assertIn('Wiki page "NoSuchPage" does not exist', text)
            self.assertNotIn("server_error", text)
            # One lookup, no per-version walk.
            self.assertEqual(mock_run_sync_limited.call_count, 1)

    def test_handle_get_history_empty_comment_coerced_to_string(self):
        """_handle_get_history returns empty string for missing/None comment."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_read.run_sync_limited"
        ) as mock_run_sync_limited:
            mock_run_sync_limited.side_effect = [
                {
                    "name": "WikiStart",
                    "version": 1,
                    "author": "alice",
                    "lastModified": datetime(2026, 3, 1, 14, 0, 0),
                    # No comment field at all (old Trac XmlRpcPlugin)
                },
                {
                    "name": "WikiStart",
                    "version": 1,
                    "author": "alice",
                    "lastModified": datetime(2026, 3, 1, 14, 0, 0),
                    "comment": None,
                },
            ]

            result = asyncio.run(
                _handle_get_history(
                    self.mock_client, {"page_name": "WikiStart"}
                )
            )

            revisions = result.structured_content["revisions"]
            self.assertEqual(len(revisions), 1)
            self.assertEqual(revisions[0]["comment"], "")


class TestHandleCreate(unittest.TestCase):
    """Test _handle_create handler."""

    def setUp(self):
        """Set up mock client and config."""
        self.mock_client = MagicMock()
        self.mock_config = Config(
            trac_url="http://test", username="test", password="test"
        )
        self.mock_client.config = self.mock_config

    def test_handle_create_success(self):
        """Test _handle_create creates the page."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            # Set up side effect - first call raises not found, second returns success
            call_count = [0]

            def side_effect_func(*args, **kwargs):
                call_count[0] += 1
                if call_count[0] == 1:
                    # First call is get_wiki_page_info (check if exists)
                    raise xmlrpc.client.Fault(404, "Page not found")
                else:
                    # Second call is put_wiki_page (create)
                    return {
                        "name": "NewPage",
                        "version": 1,
                        "author": "alice",
                    }

            mock_run_sync.side_effect = side_effect_func

            # Call handler
            result = asyncio.run(
                _handle_create(
                    self.mock_client,
                    {"page_name": "NewPage", "content": "# New Page"},
                )
            )

            # Verify response
            from mcp.types import CallToolResult

            self.assertIsInstance(result, CallToolResult)
            self.assertEqual(len(result.content), 1)
            text = result.content[0].text

            self.assertIn("Created wiki page 'NewPage'", text)
            self.assertIn("version 1", text)

    def _create_identical_race(self, current_version):
        """Run wiki_create where the page is absent at the existence
        check and putPage then reports a byte-identical no-op."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = [
                xmlrpc.client.Fault(404, "Page not found"),
                WikiPageNotModified(
                    "Page not modified (content identical)",
                    "NewPage",
                    None,
                    current_version,
                ),
            ]
            return asyncio.run(
                _handle_create(
                    self.mock_client,
                    {"page_name": "NewPage", "content": "# New Page"},
                )
            )

    def test_handle_create_identical_content_race(self):
        """The page was absent at the existence check and created by
        another writer with byte-identical content before putPage:
        already_exists, naming the version (ticket #174 review)."""
        result = self._create_identical_race(2)

        self.assertTrue(result.is_error)
        text = result.content[0].text
        self.assertIn("Error (already_exists)", text)
        self.assertIn(
            "created by another writer with identical content "
            "after this call's existence check (version 2)",
            text,
        )
        self.assertIn("Trac stored nothing", text)
        self.assertIn("Nothing needs doing", text)

    def test_handle_create_identical_content_race_version_unknown(self):
        result = self._create_identical_race(None)

        self.assertTrue(result.is_error)
        text = result.content[0].text
        self.assertIn("Error (already_exists)", text)
        self.assertIn("(version unknown)", text)
        self.assertIn("Trac stored nothing", text)

    def test_handle_create_asks_for_a_create_only_write(self):
        """The put is create-only (ticket #272): without it a page made
        by someone else after the existence check is overwritten."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = [
                xmlrpc.client.Fault(404, "Page not found"),
                {"name": "NewPage", "version": 1, "author": "alice"},
            ]
            result = asyncio.run(
                _handle_create(
                    self.mock_client,
                    {"page_name": "NewPage", "content": "# New Page"},
                )
            )

        self.assertFalse(result.is_error)
        put_call = mock_run_sync.call_args_list[1]
        self.assertEqual(put_call.args[1], "NewPage")
        self.assertIsNone(put_call.args[4])  # no version
        self.assertIs(put_call.kwargs.get("create_only"), True)

    def _create_exists_race(self, current_version):
        """Run wiki_create where the page is absent at the existence
        check and put_wiki_page then refuses: another writer created
        it in between."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = [
                xmlrpc.client.Fault(404, "Page not found"),
                WikiPageExists("exists", "NewPage", current_version),
            ]
            return asyncio.run(
                _handle_create(
                    self.mock_client,
                    {"page_name": "NewPage", "content": "# New Page"},
                )
            )

    def test_handle_create_page_appeared_after_the_check(self):
        """A page that appears between the handler's check and the put is
        already_exists naming the other writer's version, never "Created"
        (ticket #272)."""
        result = self._create_exists_race(4)

        self.assertTrue(result.is_error)
        text = result.content[0].text
        self.assertIn("Error (already_exists)", text)
        self.assertIn(
            "Page 'NewPage' was created by another writer after this "
            "call's existence check (version 4). Trac stored nothing.",
            text,
        )
        self.assertIn("wiki_update", text)
        self.assertNotIn("Created wiki page", text)

    def test_handle_create_page_appeared_version_unknown(self):
        result = self._create_exists_race(None)

        self.assertTrue(result.is_error)
        text = result.content[0].text
        self.assertIn("Error (already_exists)", text)
        self.assertIn("(version unknown)", text)
        self.assertIn("Trac stored nothing", text)

    def _create_through_real_client(self, rpc, content="# New Page"):
        """wiki_create through a real TracClient whose RPC is ``rpc``."""
        from trac_mcp_server.core.client import TracClient

        client = TracClient(self.mock_config)
        with (
            patch.object(client, "_rpc_request", side_effect=rpc),
            patch(
                "trac_mcp_server.mcp.tools.wiki_write.gate_or_refuse",
                return_value=(None, []),
            ),
        ):
            return asyncio.run(
                _handle_create(
                    client,
                    {"page_name": "NewPage", "content": content},
                )
            )

    @staticmethod
    def _racing_server(plugin, other_text, calls):
        """An RPC stand-in: NewPage is absent at the handler's existence
        check, and another writer has created it (version 2, with
        ``other_text``) by the time the put arrives. Stores nothing."""
        gets = []

        def _rpc(namespace, method, *args):
            calls.append(method)
            if method == "getPage":
                gets.append(1)
                if len(gets) == 1:
                    raise xmlrpc.client.Fault(
                        404, 'Wiki page "NewPage" does not exist'
                    )
                return other_text
            if method == "putPageIfVersion":
                if not plugin:
                    raise xmlrpc.client.Fault(
                        -32601,
                        'RPC method "wiki.putPageIfVersion" not found',
                    )
                assert args[3] == 0
                raise xmlrpc.client.Fault(
                    409,
                    "'[wiki-version-conflict current_version=2] "
                    "Version conflict' while executing "
                    "'wiki.putPageIfVersion()'",
                )
            if method == "getPageInfo":
                return {"name": "NewPage", "version": 2}
            raise AssertionError(f"unexpected RPC {namespace}.{method}")

        return _rpc

    def test_handle_create_real_client_page_appears_before_the_put(
        self,
    ):
        """End to end through a real TracClient: the page is absent at
        the check, and the plugin's conflict fault for version 0, with
        other content, comes back as already_exists. The stand-in
        server has the page by the time the put arrives and stores
        nothing."""
        calls = []
        result = self._create_through_real_client(
            self._racing_server(True, "# Someone else's", calls)
        )

        self.assertTrue(result.is_error)
        text = result.content[0].text
        self.assertIn("Error (already_exists)", text)
        self.assertIn("created by another writer after", text)
        self.assertIn("(version 2)", text)
        self.assertNotIn("identical content", text)
        self.assertNotIn("Created wiki page", text)
        self.assertEqual(
            calls, ["getPage", "putPageIfVersion", "getPage"]
        )

    def test_handle_create_real_client_page_appears_no_plugin(self):
        calls = []
        result = self._create_through_real_client(
            self._racing_server(False, "# Someone else's", calls)
        )

        self.assertTrue(result.is_error)
        text = result.content[0].text
        self.assertIn("created by another writer after", text)
        self.assertIn("(version 2)", text)
        self.assertNotIn("identical content", text)
        self.assertNotIn("putPage", calls)

    def _assert_identical_content_race(self, plugin):
        calls = []
        result = self._create_through_real_client(
            self._racing_server(plugin, "# New Page", calls)
        )

        self.assertTrue(result.is_error)
        text = result.content[0].text
        self.assertIn("Error (already_exists)", text)
        self.assertIn(
            "created by another writer with identical content "
            "after this call's existence check (version 2)",
            text,
        )
        self.assertIn("Nothing needs doing", text)
        self.assertNotIn("putPage", calls)

    def test_handle_create_real_client_identical_content_race_plugin(
        self,
    ):
        """Ticket #174 through the create-only path: the page another
        writer created holds exactly this content, so the answer is
        the no-op's, not "created by another writer"."""
        self._assert_identical_content_race(True)

    def test_handle_create_real_client_identical_content_race_no_plugin(
        self,
    ):
        self._assert_identical_content_race(False)

    def test_handle_create_warns_when_a_write_landed_before_the_put(
        self,
    ):
        """No plugin and the re-check finds nothing, but the page reads
        back at version 2: someone's version 1 slipped in after the
        re-check and was replaced. Stored, so a warning, not an
        error."""
        infos = []

        def _rpc(namespace, method, *args):
            if method == "getPage":
                raise xmlrpc.client.Fault(
                    404, 'Wiki page "NewPage" does not exist'
                )
            if method == "putPageIfVersion":
                raise xmlrpc.client.Fault(
                    -32601,
                    'RPC method "wiki.putPageIfVersion" not found',
                )
            if method == "getPageInfo":
                infos.append(1)
                if len(infos) == 1:  # the re-check
                    return 0
                return {"name": "NewPage", "version": 2}
            if method == "putPage":
                return True
            raise AssertionError(f"unexpected RPC {namespace}.{method}")

        result = self._create_through_real_client(_rpc)

        self.assertFalse(result.is_error)
        text = result.content[0].text
        self.assertIn("Created wiki page 'NewPage' (version 2)", text)
        self.assertIn("Warning: possible overwrite on 'NewPage'", text)
        self.assertIn("version 1", text)
        self.assertIn("wiki_diff(page_name='NewPage'", text)

    def test_handle_create_no_warning_for_version_one(self):
        infos = []

        def _rpc(namespace, method, *args):
            if method == "getPage":
                raise xmlrpc.client.Fault(
                    404, 'Wiki page "NewPage" does not exist'
                )
            if method == "putPageIfVersion":
                return True
            if method == "getPageInfo":
                infos.append(1)
                return {"name": "NewPage", "version": 1}
            raise AssertionError(f"unexpected RPC {namespace}.{method}")

        result = self._create_through_real_client(_rpc)

        self.assertFalse(result.is_error)
        self.assertEqual(
            result.content[0].text,
            "Created wiki page 'NewPage' (version 1)",
        )

    def test_handle_create_already_exists(self):
        """Test _handle_create detects existing page."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            # Return page info (page exists)
            mock_run_sync.return_value = {
                "name": "ExistingPage",
                "version": 3,
            }

            # Call handler
            result = asyncio.run(
                _handle_create(
                    self.mock_client,
                    {"page_name": "ExistingPage", "content": "content"},
                )
            )

            # Verify response
            self.assertTrue(result.is_error)
            self.assertEqual(len(result.content), 1)
            text = result.content[0].text

            self.assertIn("Error (already_exists)", text)
            self.assertIn("already exists", text)
            self.assertIn("wiki_update", text)

    def test_handle_create_real_not_found_shape_still_means_absent(
        self,
    ):
        """TracXMLRPC's missing-page fault, Fault(404, 'Wiki page "X"
        does not exist'), is classified by its code: create goes on to
        put the page (Trac #189)."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = [
                xmlrpc.client.Fault(
                    404, 'Wiki page "NewPage" does not exist'
                ),
                {"name": "NewPage", "version": 1, "author": "alice"},
            ]

            result = asyncio.run(
                _handle_create(
                    self.mock_client,
                    {"page_name": "NewPage", "content": "# New Page"},
                )
            )

            self.assertFalse(result.is_error)
            self.assertIn(
                "Created wiki page 'NewPage'", result.content[0].text
            )

    def test_handle_create_code_1_invalid_name_is_not_absent(self):
        """A code-1 fault is any TracError, and its quoted name
        'Not Found Notes' is no evidence of a missing page: the
        existence check re-raises it instead of creating (Trac #189)."""
        fault = xmlrpc.client.Fault(
            1,
            "'Invalid Wiki page name 'Not Found Notes'' while "
            "executing 'wiki.getPage()'",
        )
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = [fault, {"version": 1}]

            with self.assertRaises(xmlrpc.client.Fault) as ctx:
                asyncio.run(
                    _handle_create(
                        self.mock_client,
                        {
                            "page_name": "Not Found Notes",
                            "content": "# New Page",
                        },
                    )
                )

            self.assertIs(ctx.exception, fault)
            # Only the existence check ran; nothing was created.
            self.assertEqual(mock_run_sync.call_count, 1)

    def test_wiki_create_code_1_invalid_name_is_a_server_error(self):
        """End to end through the dispatcher: the code-1 fault is
        neither a created page nor an absent one (Trac #189)."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = [
                xmlrpc.client.Fault(
                    1,
                    "'Invalid Wiki page name 'Not Found Notes'' "
                    "while executing 'wiki.getPage()'",
                ),
                {"version": 1},
            ]

            result = asyncio.run(
                ToolRegistry(WIKI_WRITE_SPECS).call_tool(
                    "wiki_create",
                    {
                        "page_name": "Not Found Notes",
                        "content": "# New Page",
                    },
                    self.mock_client,
                )
            )

            self.assertTrue(result.is_error)
            text = result.content[0].text
            self.assertIn("Error (server_error)", text)
            self.assertNotIn("Created wiki page", text)
            self.assertEqual(mock_run_sync.call_count, 1)


class TestHandleUpdate(unittest.TestCase):
    """Test _handle_update handler."""

    def setUp(self):
        """Set up mock client and config."""
        self.mock_client = MagicMock()
        self.mock_config = Config(
            trac_url="http://test", username="test", password="test"
        )
        self.mock_client.config = self.mock_config

    def test_handle_update_success(self):
        """Test _handle_update updates page successfully."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            # Set up mocks
            mock_run_sync.return_value = {
                "name": "TestPage",
                "version": 6,
                "author": "alice",
            }

            # Call handler
            result = asyncio.run(
                _handle_update(
                    self.mock_client,
                    {
                        "page_name": "TestPage",
                        "content": "# Updated",
                        "version": 5,
                    },
                )
            )

            # Verify response
            from mcp.types import CallToolResult

            self.assertIsInstance(result, CallToolResult)
            self.assertEqual(len(result.content), 1)
            text = result.content[0].text

            self.assertIn("Updated wiki page 'TestPage'", text)
            self.assertIn("version 6", text)

    def test_handle_update_version_conflict(self):
        """A WikiPageConflict from put_wiki_page (client precheck, plugin
        or post-fault re-read) reports the current version."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = WikiPageConflict(
                "Version conflict on 'TestPage'", "TestPage", 5, 7
            )

            result = asyncio.run(
                _handle_update(
                    self.mock_client,
                    {
                        "page_name": "TestPage",
                        "content": "# Updated",
                        "version": 5,
                    },
                )
            )

            self.assertTrue(result.is_error)
            self.assertEqual(len(result.content), 1)
            text = result.content[0].text

            self.assertIn("Error (version_conflict)", text)
            self.assertIn("Current version is 7", text)
            self.assertIn("you tried to update version 5", text)
            self.assertIn("version=7", text)

    def test_handle_update_fault_naming_a_version_page_propagates(self):
        """A Fault is no longer classified by its text here (Trac
        /trac_mcp_server #185): it propagates to the dispatcher."""
        fault = xmlrpc.client.Fault(
            1,
            "WIKI_MODIFY privileges are required to perform this "
            "operation on VersionNotes. You don't have the required "
            "permissions.",
        )
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = fault

            with self.assertRaises(xmlrpc.client.Fault) as ctx:
                asyncio.run(
                    _handle_update(
                        self.mock_client,
                        {
                            "page_name": "VersionNotes",
                            "content": "# Updated",
                            "version": 1,
                        },
                    )
                )

            self.assertIs(ctx.exception, fault)

    def test_wiki_update_fault_naming_a_version_page_is_permission_denied(
        self,
    ):
        """End to end through the dispatcher: the same Fault is a
        permission_denied, not a version_conflict (#185)."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = xmlrpc.client.Fault(
                1,
                "WIKI_MODIFY privileges are required to perform this "
                "operation on VersionNotes. You don't have the "
                "required permissions.",
            )

            result = asyncio.run(
                ToolRegistry(WIKI_WRITE_SPECS).call_tool(
                    "wiki_update",
                    {
                        "page_name": "VersionNotes",
                        "content": "# Updated",
                        "version": 1,
                    },
                    self.mock_client,
                )
            )

            self.assertTrue(result.is_error)
            text = result.content[0].text
            self.assertIn("Error (permission_denied)", text)
            self.assertNotIn("version_conflict", text)

    def test_handle_update_not_modified_is_an_unchanged_success(self):
        """Ticket #174: identical content stores nothing -- not an error."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = WikiPageNotModified(
                "Page not modified (content identical)", "TestPage", 5
            )

            result = asyncio.run(
                _handle_update(
                    self.mock_client,
                    {
                        "page_name": "TestPage",
                        "content": "# Same",
                        "version": 5,
                    },
                )
            )

            self.assertFalse(result.is_error)
            text = result.content[0].text
            self.assertEqual(
                text.splitlines()[0],
                "Wiki page 'TestPage' unchanged: content identical to "
                "version 5. Trac stored nothing.",
            )

    def test_handle_update_not_modified_prefers_the_reread_version(
        self,
    ):
        """Identical content stored as v6 by someone else while the
        caller passed v5: the result says 6 (ticket #174 review)."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = WikiPageNotModified(
                "Page not modified (content identical)",
                "TestPage",
                5,
                6,
            )

            result = asyncio.run(
                _handle_update(
                    self.mock_client,
                    {
                        "page_name": "TestPage",
                        "content": "# Same",
                        "version": 5,
                    },
                )
            )

            self.assertFalse(result.is_error)
            self.assertEqual(
                result.content[0].text.splitlines()[0],
                "Wiki page 'TestPage' unchanged: content identical to "
                "version 6. Trac stored nothing.",
            )

    def test_handle_update_not_modified_both_versions_unknown(self):
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = WikiPageNotModified(
                "Page not modified (content identical)",
                "TestPage",
                None,
                None,
            )

            result = asyncio.run(
                _handle_update(
                    self.mock_client,
                    {
                        "page_name": "TestPage",
                        "content": "# Same",
                        "version": 5,
                    },
                )
            )

            self.assertFalse(result.is_error)
            self.assertEqual(
                result.content[0].text.splitlines()[0],
                "Wiki page 'TestPage' unchanged: content identical to "
                "the stored page (version unknown). Trac stored "
                "nothing.",
            )

    def test_handle_update_not_modified_keeps_the_gate_lines(self):
        gate_note = "Link gate: OFF (test note)"
        with (
            patch(
                "trac_mcp_server.mcp.tools.wiki_write.run_sync"
            ) as mock_run_sync,
            patch(
                "trac_mcp_server.mcp.tools.wiki_write.gate_or_refuse",
                return_value=(None, [gate_note]),
            ),
        ):
            mock_run_sync.side_effect = WikiPageNotModified(
                "Page not modified (content identical)", "TestPage", 5
            )

            result = asyncio.run(
                _handle_update(
                    self.mock_client,
                    {
                        "page_name": "TestPage",
                        "content": "# Same",
                        "version": 5,
                    },
                )
            )

            self.assertFalse(result.is_error)
            lines = result.content[0].text.splitlines()
            self.assertIn(gate_note, lines[1:])

    def test_handle_update_plain_not_modified_fault_reraises(self):
        """Ticket #174: a bare "Page not modified" Fault is no version
        conflict any more, so the handler no longer claims one."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = xmlrpc.client.Fault(
                1, "Page not modified"
            )

            with self.assertRaises(xmlrpc.client.Fault):
                asyncio.run(
                    _handle_update(
                        self.mock_client,
                        {
                            "page_name": "TestPage",
                            "content": "# Updated",
                            "version": 5,
                        },
                    )
                )

    def test_handle_update_wiki_page_conflict(self):
        """A stale version refused by the client precheck (ticket #120)."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = WikiPageConflict(
                "stale", "TestPage", 5, 7
            )

            result = asyncio.run(
                _handle_update(
                    self.mock_client,
                    {
                        "page_name": "TestPage",
                        "content": "# Updated",
                        "version": 5,
                    },
                )
            )

            self.assertTrue(result.is_error)
            text = result.content[0].text
            self.assertIn("Error (version_conflict)", text)
            self.assertIn("Current version is 7", text)
            self.assertIn("you tried to update version 5", text)
            self.assertIn("version=7", text)

    def test_handle_update_wiki_page_conflict_page_missing(self):
        """current_version None: the page does not exist."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = WikiPageConflict(
                "gone", "TestPage", 5, None
            )

            result = asyncio.run(
                _handle_update(
                    self.mock_client,
                    {
                        "page_name": "TestPage",
                        "content": "# Updated",
                        "version": 5,
                    },
                )
            )

            self.assertTrue(result.is_error)
            text = result.content[0].text
            self.assertIn("Error (version_conflict)", text)
            self.assertIn("does not exist", text)
            self.assertIn("wiki_create", text)
            self.assertNotIn("Current version is", text)


class TestWriteReadbackAfterStore:
    """wiki_create / wiki_update when putPage stored the page but the
    read-back after it faulted (Trac /trac_mcp_server #140): the result
    must say the page was stored, not come back as an error."""

    @staticmethod
    def _client(page_exists: bool):
        from trac_mcp_server.core.client import TracClient

        client = TracClient(
            Config(trac_url="http://test", username="u", password="p")
        )
        calls: list[str] = []

        def _rpc(namespace, method, *args):
            calls.append(method)
            if method == "putPageIfVersion":
                raise _NO_PLUGIN
            if method == "putPage":
                return True
            if method == "getPageInfo" and "putPage" in calls[:-1]:
                raise xmlrpc.client.Fault(1, "Internal error")
            if method == "getPageInfo" and page_exists:
                return {"name": "P", "version": 5}
            if method == "getPage" and page_exists:
                return "old"
            raise xmlrpc.client.Fault(1, "Page P does not exist")

        return client, calls, _rpc

    @pytest.mark.parametrize(
        "tool, args, exists, verb",
        [
            (
                "wiki_create",
                {"page_name": "P", "content": "x"},
                False,
                "Created",
            ),
            (
                "wiki_update",
                {"page_name": "P", "content": "x", "version": 5},
                True,
                "Updated",
            ),
        ],
    )
    async def test_stored_readback_failure_is_not_an_error(
        self, tool, args, exists, verb
    ):
        client, calls, rpc = self._client(exists)
        with (
            patch.object(client, "_rpc_request", side_effect=rpc),
            patch(
                "trac_mcp_server.mcp.tools.wiki_write.gate_or_refuse",
                return_value=(None, []),
            ),
        ):
            result = await ToolRegistry(WIKI_WRITE_SPECS).call_tool(
                tool, args, client
            )

        assert not result.is_error
        text = result.content[0].text
        assert f"{verb} wiki page 'P' (version unknown)" in text
        assert "WAS stored" in text
        assert "Internal error" in text
        assert calls.count("putPage") == 1


class TestUpdatePossibleOverwrite:
    """wiki_update when the read-back version is not version + 1 (Trac
    /trac_mcp_server #130). A real TracClient with only ``_rpc_request``
    mocked: the precheck sees ``precheck``, putPage returns True, and
    the read-back sees ``readback``."""

    @staticmethod
    async def _update(precheck, readback, version):
        from trac_mcp_server.core.client import TracClient

        client = TracClient(
            Config(trac_url="http://test", username="u", password="p")
        )
        calls: list[str] = []

        def _rpc(namespace, method, *args):
            calls.append(method)
            if method == "putPageIfVersion":
                raise _NO_PLUGIN
            if method == "putPage":
                return True
            if method == "getPageInfo":
                seen = readback if "putPage" in calls[:-1] else precheck
                return {"name": "P", "version": seen}
            raise AssertionError(f"unexpected RPC {method}")

        with (
            patch.object(client, "_rpc_request", side_effect=_rpc),
            patch(
                "trac_mcp_server.mcp.tools.wiki_write.gate_or_refuse",
                return_value=(None, []),
            ),
        ):
            result = await ToolRegistry(WIKI_WRITE_SPECS).call_tool(
                "wiki_update",
                {"page_name": "P", "content": "x", "version": version},
                client,
            )
        return result, calls

    async def test_skipped_version_warns(self):
        result, calls = await self._update(
            precheck=3, readback=5, version=3
        )

        # Still a success: the page was stored.
        assert not result.is_error
        text = result.content[0].text
        assert "Updated wiki page 'P' to version 5" in text
        assert "possible overwrite" in text
        assert (
            "Version 4 was most likely written by someone else" in text
        )
        assert (
            "wiki_diff(page_name='P', from_version=3, to_version=4)"
            in text
        )
        assert calls.count("putPage") == 1

    async def test_several_skipped_versions_are_named(self):
        result, _ = await self._update(
            precheck=3, readback=7, version=3
        )

        text = result.content[0].text
        assert "Versions 4-6 were most likely written" in text
        assert "from_version=3, to_version=6" in text

    async def test_float_version_is_worded_as_an_integer(self):
        # A JSON-schema "integer" admits 3.0; it equals the int precheck
        # and so reaches the flag. The warning must still say 3, not 3.0.
        result, _ = await self._update(
            precheck=3, readback=5, version=3.0
        )

        assert not result.is_error
        text = result.content[0].text
        assert "Updated wiki page 'P' to version 5" in text
        assert (
            "based on version 3, so it should have stored version 4"
            in text
        )
        assert "from_version=3, to_version=4" in text
        assert "3.0" not in text
        assert "nothing was dropped" in text

    async def test_uncontended_update_stays_quiet(self):
        result, _ = await self._update(
            precheck=3, readback=4, version=3
        )

        assert not result.is_error
        text = result.content[0].text
        assert text == "Updated wiki page 'P' to version 4"
        assert "overwrite" not in text.lower()


class TestUpdateThroughConditionalPut:
    """wiki_update where the server has the tracrpc_comment plugin's
    wiki.putPageIfVersion (Trac /trac_mcp_server #129). A real TracClient
    with only ``_rpc_request`` mocked: the tool's existing handlers must
    cover the plugin path with no new error path."""

    @staticmethod
    async def _update(put_outcome, readback=4):
        from trac_mcp_server.core.client import TracClient

        client = TracClient(
            Config(trac_url="http://test", username="u", password="p")
        )
        calls: list[str] = []

        def _rpc(namespace, method, *args):
            calls.append(method)
            if method == "putPageIfVersion":
                if isinstance(put_outcome, BaseException):
                    raise put_outcome
                return put_outcome
            if method == "getPageInfo" and "putPageIfVersion" in calls:
                return {"name": "P", "version": readback}
            raise AssertionError(f"unexpected RPC {method}")

        with (
            patch.object(client, "_rpc_request", side_effect=_rpc),
            patch(
                "trac_mcp_server.mcp.tools.wiki_write.gate_or_refuse",
                return_value=(None, []),
            ),
        ):
            result = await ToolRegistry(WIKI_WRITE_SPECS).call_tool(
                "wiki_update",
                {"page_name": "P", "content": "x", "version": 3},
                client,
            )
        return result, calls

    async def test_stores_through_the_plugin(self):
        result, calls = await self._update(True)

        assert not result.is_error
        assert (
            result.content[0].text
            == "Updated wiki page 'P' to version 4"
        )
        assert calls == ["putPageIfVersion", "getPageInfo"]

    async def test_plugin_conflict_is_the_usual_version_conflict(self):
        result, calls = await self._update(
            xmlrpc.client.Fault(
                409,
                "'[wiki-version-conflict current_version=9] Version "
                'conflict on wiki page "P"\' while executing '
                "'wiki.putPageIfVersion()'",
            )
        )

        assert result.is_error
        text = result.content[0].text
        assert "Error (version_conflict)" in text
        assert (
            "Current version is 9, you tried to update version 3"
            in text
        )
        assert "retry update with version=9" in text
        # The conflict came with the current version: no extra read.
        assert calls == ["putPageIfVersion"]

    async def test_plugin_conflict_on_a_missing_page(self):
        result, _ = await self._update(
            xmlrpc.client.Fault(
                409,
                "'[wiki-version-conflict current_version=none] ...' "
                "while executing 'wiki.putPageIfVersion()'",
            )
        )

        assert result.is_error
        text = result.content[0].text
        assert "does not exist" in text
        assert "wiki_create" in text

    async def test_other_plugin_fault_is_not_called_a_version_conflict(
        self,
    ):
        """TracXMLRPC's wrapper names "wiki.putPageIfVersion()", and the
        tool's Fault handler reads any "version" as a conflict. The
        client unwraps it, so an unrelated fault stays unrelated."""
        result, calls = await self._update(
            xmlrpc.client.Fault(
                1,
                "'Invalid Wiki page name \"P\"' while executing "
                "'wiki.putPageIfVersion()'",
            )
        )

        assert result.is_error
        text = result.content[0].text
        assert "version_conflict" not in text
        assert "Invalid Wiki page name" in text
        assert calls == ["putPageIfVersion"]


class TestHandleDelete(unittest.TestCase):
    """Test _handle_delete handler."""

    def setUp(self):
        """Set up mock client."""
        self.mock_client = MagicMock()

    def test_handle_delete_success(self):
        """Test _handle_delete deletes page successfully."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            # Return page content for existence check, True for deletion
            mock_run_sync.return_value = True

            # Call handler
            result = asyncio.run(
                _handle_delete(
                    self.mock_client, {"page_name": "TestPage"}
                )
            )

            # Verify response
            from mcp.types import CallToolResult

            self.assertIsInstance(result, CallToolResult)
            self.assertEqual(len(result.content), 1)
            text = result.content[0].text

            self.assertIn("Deleted wiki page 'TestPage'", text)

            # Verify get_wiki_page (existence check) and delete_wiki_page were called
            self.assertEqual(mock_run_sync.call_count, 2)
            # First call: existence check with get_wiki_page
            first_call_args = mock_run_sync.call_args_list[0][0]
            self.assertEqual(first_call_args[1], "TestPage")
            # Second call: delete_wiki_page
            second_call_args = mock_run_sync.call_args_list[1][0]
            self.assertEqual(second_call_args[1], "TestPage")

    def test_handle_delete_missing_page_name(self):
        """Test _handle_delete returns error when page_name is missing."""
        result = asyncio.run(_handle_delete(self.mock_client, {}))

        self.assertTrue(result.is_error)
        self.assertEqual(len(result.content), 1)
        text = result.content[0].text

        self.assertIn("Error (validation_error)", text)
        self.assertIn("page_name is required", text)

    def test_handle_delete_page_not_found(self):
        """Test _handle_delete handles page not found error."""
        config = Config(
            trac_url="http://test", username="test", password="test"
        )
        mock_client = MagicMock()
        mock_client.config = config

        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            # Raise not found error
            mock_run_sync.side_effect = xmlrpc.client.Fault(
                404, "Page not found"
            )

            # Call through ToolRegistry to test error translation
            registry = ToolRegistry(WIKI_WRITE_SPECS)
            result = asyncio.run(
                registry.call_tool(
                    "wiki_delete",
                    {"page_name": "NonExistentPage"},
                    mock_client,
                )
            )

            # Verify error response
            self.assertTrue(result.is_error)
            self.assertEqual(len(result.content), 1)
            text = result.content[0].text

            self.assertIn("Error (not_found)", text)
            # Error message may say "not found" or "does not exist"
            self.assertTrue(
                "not found" in text.lower()
                or "does not exist" in text.lower()
            )

    def test_handle_delete_permission_denied(self):
        """Test _handle_delete handles permission denied error."""
        config = Config(
            trac_url="http://test", username="test", password="test"
        )
        mock_client = MagicMock()
        mock_client.config = config

        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            # Raise permission denied error
            mock_run_sync.side_effect = xmlrpc.client.Fault(
                403, "Permission denied"
            )

            # Call through ToolRegistry to test error translation
            registry = ToolRegistry(WIKI_WRITE_SPECS)
            result = asyncio.run(
                registry.call_tool(
                    "wiki_delete",
                    {"page_name": "ProtectedPage"},
                    mock_client,
                )
            )

            # Verify error response
            self.assertTrue(result.is_error)
            self.assertEqual(len(result.content), 1)
            text = result.content[0].text

            self.assertIn("Error (permission_denied)", text)
            self.assertIn("permission", text.lower())

    def test_handle_delete_real_not_found_shape_is_not_found(self):
        """Fault(404, 'Wiki page "X" does not exist') from the
        existence check is the not_found response (Trac #189)."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = xmlrpc.client.Fault(
                404, 'Wiki page "NoSuchPage" does not exist'
            )

            result = asyncio.run(
                _handle_delete(
                    self.mock_client, {"page_name": "NoSuchPage"}
                )
            )

            self.assertTrue(result.is_error)
            text = result.content[0].text
            self.assertIn("Error (not_found)", text)
            self.assertIn("Wiki page 'NoSuchPage' does not exist", text)
            self.assertEqual(mock_run_sync.call_count, 1)

    def test_handle_delete_code_1_invalid_name_is_not_not_found(self):
        """A code-1 fault whose quoted name contains 'Not Found' is no
        missing page: the existence check re-raises it and nothing is
        deleted (Trac #189)."""
        fault = xmlrpc.client.Fault(
            1,
            "'Invalid Wiki page name 'Not Found Notes'' while "
            "executing 'wiki.getPage()'",
        )
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = [fault, True]

            with self.assertRaises(xmlrpc.client.Fault) as ctx:
                asyncio.run(
                    _handle_delete(
                        self.mock_client,
                        {"page_name": "Not Found Notes"},
                    )
                )

            self.assertIs(ctx.exception, fault)
            self.assertEqual(mock_run_sync.call_count, 1)

    def test_wiki_delete_code_1_invalid_name_is_a_server_error(self):
        """End to end through the dispatcher: neither deleted nor
        not_found (Trac #189)."""
        with patch(
            "trac_mcp_server.mcp.tools.wiki_write.run_sync"
        ) as mock_run_sync:
            mock_run_sync.side_effect = [
                xmlrpc.client.Fault(
                    1,
                    "'Invalid Wiki page name 'Not Found Notes'' "
                    "while executing 'wiki.getPage()'",
                ),
                True,
            ]

            result = asyncio.run(
                ToolRegistry(WIKI_WRITE_SPECS).call_tool(
                    "wiki_delete",
                    {"page_name": "Not Found Notes"},
                    self.mock_client,
                )
            )

            self.assertTrue(result.is_error)
            text = result.content[0].text
            self.assertIn("Error (server_error)", text)
            self.assertNotIn("Deleted wiki page", text)
            self.assertEqual(mock_run_sync.call_count, 1)


class TestHandleWikiTool(unittest.TestCase):
    """Test wiki tool dispatch via ToolRegistry."""

    def test_unknown_tool(self):
        """Test ToolRegistry raises ValueError for unknown tool."""
        mock_client = MagicMock()

        registry = ToolRegistry(WIKI_WRITE_SPECS)

        # ToolRegistry raises ValueError for unregistered tool names
        with self.assertRaises(ValueError):
            asyncio.run(
                registry.call_tool("wiki_unknown", {}, mock_client)
            )


# ---------------------------------------------------------------------------
# Live: /trac_test (ticket #120)
# ---------------------------------------------------------------------------


@pytest.mark.live
class TestWikiUpdateStaleVersionLive:
    """Requires --run-live and TRAC_URL/USERNAME/PASSWORD. Writes one
    Scratch/ page on /trac_test and deletes it afterwards.

    The offline tests mock the transport, which is how the original
    defect shipped: Trac ignores the `version` attr of wiki.putPage, so
    only a real server shows whether a stale update is actually refused.
    """

    def test_stale_version_is_refused_and_the_store_is_unchanged(self):
        import os
        import uuid

        from tests.live_helpers import TEST_INSTANCE, trac_test_registry
        from trac_mcp_server.core.client import TracClient

        default_config = Config(
            trac_url=os.environ["TRAC_URL"],
            username=os.environ["TRAC_USERNAME"],
            password=os.environ["TRAC_PASSWORD"],
            insecure=os.environ.get("TRAC_INSECURE", "").lower()
            in ("1", "true", "yes"),
        )
        client = TracClient(
            trac_test_registry(default_config).resolve(TEST_INSTANCE)
        )

        page = f"Scratch/Ticket120StaleVersion{uuid.uuid4().hex[:8]}"
        v1 = "Ticket 120 stale version scratch, first revision.\n"
        v2 = "Ticket 120 stale version scratch, second revision.\n"
        stale = "Ticket 120 stale version scratch, must never land.\n"
        client.put_wiki_page(page, v1, "v1")
        try:
            first = asyncio.run(
                _handle_update(
                    client,
                    {"page_name": page, "content": v2, "version": 1},
                )
            )
            assert not first.is_error, first.content[0].text
            assert client.get_wiki_page_info(page)["version"] == 2

            result = asyncio.run(
                _handle_update(
                    client,
                    {"page_name": page, "content": stale, "version": 1},
                )
            )

            assert result.is_error, result.content[0].text
            text = result.content[0].text
            assert "version_conflict" in text
            assert "Current version is 2" in text
            # The half that matters: the refusal must not be an error
            # response over a write that landed anyway.
            assert client.get_wiki_page_info(page)["version"] == 2
            assert client.get_wiki_page(page) == v2
        finally:
            client.delete_wiki_page(page)


# ---------------------------------------------------------------------------
# Live: /trac_test (ticket #154)
# ---------------------------------------------------------------------------


@pytest.mark.live
class TestWikiSearchLive:
    """Requires --run-live and TRAC_URL/USERNAME/PASSWORD. Writes three
    Scratch/ pages on /trac_test and deletes them afterwards.

    The offline tests run the search against a fake wiki; only a real
    server shows that the cache sees a page created, edited and deleted
    through ``wiki.putPage``/``wiki.deletePage`` (what ``getAllPages``,
    ``getRecentChanges`` and ``system.multicall`` really return).
    """

    def test_search_follows_create_edit_and_delete(self):
        import os
        import random
        import string

        from tests.live_helpers import (
            TEST_INSTANCE,
            cleanup,
            trac_test_registry,
        )
        from trac_mcp_server.core.client import TracClient

        default_config = Config(
            trac_url=os.environ["TRAC_URL"],
            username=os.environ["TRAC_USERNAME"],
            password=os.environ["TRAC_PASSWORD"],
            insecure=os.environ.get("TRAC_INSECURE", "").lower()
            in ("1", "true", "yes"),
        )
        client = TracClient(
            trac_test_registry(default_config).resolve(TEST_INSTANCE)
        )

        # One-token nonsense words, unique to this run. Letters only: the
        # tokenizer also indexes the parts of a name split at digits and
        # case changes, and a part such as "12" would match other pages.
        run = "".join(random.choices(string.ascii_lowercase, k=10))
        shared = f"zqshared{run}"
        scope = f"Scratch/Ticket154Search{run}/"
        pages = {
            f"{scope}A": f"= A =\n{shared} zqalpha{run} original text\n",
            f"{scope}B": f"{shared} zqbeta{run} second page\n",
            f"{scope}C": f"zqgamma{run} no shared word here\n",
        }

        def found(query, prefix=scope):
            return [
                h["name"]
                for h in client.search_wiki_pages(query, prefix)
            ]

        try:
            for name, text in pages.items():
                client.put_wiki_page(name, text, "ticket 154 live test")

            # Created pages are found, scoped by prefix, and ranked
            assert sorted(found(shared)) == [f"{scope}A", f"{scope}B"]
            assert found(f"zqgamma{run}") == [f"{scope}C"]
            [hit] = [
                h
                for h in client.search_wiki_pages(
                    f"zqalpha{run}", scope
                )
                if h["name"] == f"{scope}A"
            ]
            assert hit["score"] > 0
            assert hit["snippet"] in pages[f"{scope}A"]

            # The same through the handler, unscoped: the page is in the
            # whole wiki's ranking, not only under its prefix.
            result = asyncio.run(
                _handle_search(
                    client, {"query": f"zqalpha{run}", "limit": 50}
                )
            )
            assert not result.is_error, result.content[0].text
            assert f"**{scope}A**" in result.content[0].text

            # An edit: the new text is found and the old text is not
            edited = f"= A =\n{shared} zqdelta{run} edited text\n"
            client.put_wiki_page(
                f"{scope}A", edited, "ticket 154 live test, edit"
            )
            assert found(f"zqdelta{run}") == [f"{scope}A"]
            assert found(f"zqalpha{run}") == []
            assert sorted(found(shared)) == [f"{scope}A", f"{scope}B"]

            # A deletion: the page is gone from the results
            client.delete_wiki_page(f"{scope}B")
            assert found(shared) == [f"{scope}A"]
            assert found(f"zqbeta{run}") == []
        finally:
            for name in pages:
                # B is already deleted, or a page never made: not found
                # is silent, anything else warns.
                cleanup(
                    client.delete_wiki_page,
                    name,
                    what=f"wiki page {name}",
                )


if __name__ == "__main__":
    unittest.main()


class TestDecodeCursorValidation:
    """decode_cursor refuses a non-int or negative offset/total (#302)."""

    @staticmethod
    def _cursor(offset, total):
        return base64.b64encode(
            json.dumps({"offset": offset, "total": total}).encode()
        ).decode()

    def test_valid_cursor_round_trips(self):
        from trac_mcp_server.mcp.tools.wiki_read import decode_cursor

        assert decode_cursor(self._cursor(5, 20)) == (5, 20)
        assert decode_cursor(self._cursor(0, 0)) == (0, 0)

    @pytest.mark.parametrize("bad", [-1, "5", True, 1.5, None, [1]])
    @pytest.mark.parametrize("which", ["offset", "total"])
    def test_bad_value_is_invalid_cursor(self, bad, which):
        from trac_mcp_server.mcp.tools.wiki_read import decode_cursor

        vals = {"offset": 1, "total": 5}
        vals[which] = bad
        with pytest.raises(ValueError, match="Invalid cursor"):
            decode_cursor(self._cursor(vals["offset"], vals["total"]))
