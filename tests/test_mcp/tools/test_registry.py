"""Tests for ToolSpec, ToolRegistry, and load_permissions_file.

Covers:
- ToolSpec creation, immutability, and hashable permissions
- ToolRegistry filtering (no filter, permission filter, empty permissions)
- ToolRegistry list_tools, tool_count, call_tool
- load_permissions_file parsing, validation, and error cases
"""

import asyncio
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import mcp.types as types

from trac_mcp_server.mcp.server import PING_SPEC
from trac_mcp_server.mcp.tools import ALL_SPECS
from trac_mcp_server.mcp.tools.registry import (
    ToolRegistry,
    ToolSpec,
    load_permissions_file,
    with_page_alias,
    with_strict_schema,
)


def _make_spec(
    name: str,
    permissions: frozenset[str] | None = None,
    handler=None,
    read_only_hint: bool | None = None,
) -> ToolSpec:
    """Helper to create a ToolSpec for testing.

    read_only_hint mirrors Tool.annotations.readOnlyHint. Left as None
    (the default) produces a spec with no annotations at all -- exercises
    the "missing signal" case, distinct from an explicit readOnlyHint=False.
    """
    if permissions is None:
        permissions = frozenset()
    if handler is None:

        async def handler(client, args):
            return types.CallToolResult(
                content=[
                    types.TextContent(type="text", text=f"ok:{name}")
                ]
            )

    annotations = (
        types.ToolAnnotations(read_only_hint=read_only_hint)
        if read_only_hint is not None
        else None
    )

    return ToolSpec(
        tool=types.Tool(
            name=name,
            description=f"Test tool {name}",
            input_schema={
                "type": "object",
                "properties": {},
                "required": [],
            },
            annotations=annotations,
        ),
        permissions=permissions,
        handler=handler,
    )


class TestToolSpec(unittest.TestCase):
    """Test ToolSpec dataclass."""

    def test_creation(self):
        """ToolSpec can be created with required fields."""
        spec = _make_spec("test_tool", frozenset({"TICKET_VIEW"}))
        self.assertEqual(spec.tool.name, "test_tool")
        self.assertEqual(spec.permissions, frozenset({"TICKET_VIEW"}))
        self.assertIsNotNone(spec.handler)

    def test_frozen(self):
        """ToolSpec is immutable (frozen dataclass)."""
        spec = _make_spec("test_tool")
        with self.assertRaises(AttributeError):
            spec.permissions = frozenset({"NEW"})

    def test_empty_permissions(self):
        """ToolSpec with empty frozenset means no permission required."""
        spec = _make_spec("always_available", frozenset())
        self.assertEqual(spec.permissions, frozenset())
        self.assertEqual(len(spec.permissions), 0)


class TestToolRegistry(unittest.TestCase):
    """Test ToolRegistry class."""

    def setUp(self):
        self.specs = [
            _make_spec("ping", frozenset()),
            _make_spec("get_server_time", frozenset()),
            _make_spec("ticket_search", frozenset({"TICKET_VIEW"})),
            _make_spec("ticket_create", frozenset({"TICKET_CREATE"})),
            _make_spec(
                "ticket_batch_create",
                frozenset({"TICKET_CREATE", "TICKET_BATCH_MODIFY"}),
            ),
            _make_spec("wiki_get", frozenset({"WIKI_VIEW"})),
            _make_spec("wiki_create", frozenset({"WIKI_CREATE"})),
            _make_spec("milestone_list", frozenset({"MILESTONE_VIEW"})),
            _make_spec("detect_format", frozenset()),
        ]

    def test_no_filter_all_tools_registered(self):
        """With None permissions, all specs are included."""
        registry = ToolRegistry(self.specs)
        self.assertEqual(registry.tool_count(), 9)

    def test_filter_by_permissions(self):
        """Only tools with matching or empty permissions are included."""
        registry = ToolRegistry(
            self.specs, frozenset({"TICKET_VIEW", "WIKI_VIEW"})
        )
        names = [t.name for t in registry.list_tools()]
        # Permission-free tools always included
        self.assertIn("ping", names)
        self.assertIn("get_server_time", names)
        self.assertIn("detect_format", names)
        # Granted permissions
        self.assertIn("ticket_search", names)
        self.assertIn("wiki_get", names)
        # Not granted
        self.assertNotIn("ticket_create", names)
        self.assertNotIn("wiki_create", names)
        self.assertNotIn("milestone_list", names)
        # Multi-permission: TICKET_CREATE not in allowed, so excluded
        self.assertNotIn("ticket_batch_create", names)

    def test_empty_permissions_always_included(self):
        """Specs with empty permissions pass any filter."""
        registry = ToolRegistry(self.specs, frozenset({"TICKET_VIEW"}))
        names = [t.name for t in registry.list_tools()]
        self.assertIn("ping", names)
        self.assertIn("get_server_time", names)
        self.assertIn("detect_format", names)

    def test_subset_check(self):
        """Multi-permission spec included only when ALL permissions are in allowed set."""
        # Only TICKET_CREATE granted, but TICKET_BATCH_MODIFY also needed
        registry = ToolRegistry(
            self.specs, frozenset({"TICKET_CREATE"})
        )
        names = [t.name for t in registry.list_tools()]
        self.assertNotIn("ticket_batch_create", names)
        self.assertIn("ticket_create", names)

        # Both granted
        registry2 = ToolRegistry(
            self.specs,
            frozenset({"TICKET_CREATE", "TICKET_BATCH_MODIFY"}),
        )
        names2 = [t.name for t in registry2.list_tools()]
        self.assertIn("ticket_batch_create", names2)

    def test_list_tools_returns_tool_objects(self):
        """list_tools() returns list of types.Tool."""
        registry = ToolRegistry(self.specs)
        tools = registry.list_tools()
        self.assertIsInstance(tools, list)
        for tool in tools:
            self.assertIsInstance(tool, types.Tool)

    def test_handler_value_error_is_validation_error_with_trac_hint(
        self,
    ):
        """A ValueError from a handler stays validation_error; the hint
        says a valid-looking call may have hit a bad Trac reply (#302)."""

        async def boom(client, args):
            raise ValueError("bad thing")

        registry = ToolRegistry(
            [_make_spec("t_boom", frozenset(), boom)]
        )
        result = asyncio.run(
            registry.call_tool("t_boom", {}, MagicMock())
        )
        text = result.content[0].text
        self.assertTrue(result.is_error)
        self.assertIn("validation_error", text)
        self.assertIn("bad thing", text)
        self.assertIn(
            "Check parameter values and retry; if they are valid, the "
            "error came from Trac's reply and is worth reporting.",
            text,
        )

    def test_call_tool_dispatches_to_handler(self):
        """call_tool() invokes the spec's handler with (client, args)."""
        calls = []

        async def mock_handler(client, args):
            calls.append((client, args))
            return types.CallToolResult(
                content=[
                    types.TextContent(type="text", text="dispatched")
                ]
            )

        spec = _make_spec("test_dispatch", frozenset(), mock_handler)
        registry = ToolRegistry([spec])
        mock_client = MagicMock()

        result = asyncio.run(
            registry.call_tool(
                "test_dispatch", {"key": "val"}, mock_client
            )
        )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], mock_client)
        self.assertEqual(calls[0][1], {"key": "val"})
        self.assertEqual(result.content[0].text, "dispatched")

    def test_call_tool_none_arguments(self):
        """call_tool() converts None arguments to empty dict."""
        calls = []

        async def mock_handler(client, args):
            calls.append(args)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="ok")]
            )

        spec = _make_spec("test_none_args", frozenset(), mock_handler)
        registry = ToolRegistry([spec])

        asyncio.run(
            registry.call_tool("test_none_args", None, MagicMock())
        )

        self.assertEqual(calls[0], {})

    def test_call_tool_normalizes_page_alias(self):
        """call_tool()'s normalizer fills page_name from page for
        wiki_* tools, in isolation from the MCP SDK's own jsonschema
        validation pass. `_make_spec`'s synthetic schema (empty
        properties/required) accepts anything, so this only proves the
        normalizer itself works -- it does not prove an aliased call
        survives the real schema the SDK validates against first; see
        ``test_wiki_get_page_alias_survives_real_schema_validation``
        (ticket #97) for that.
        """
        calls = []

        async def mock_handler(client, args):
            calls.append(args)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="ok")]
            )

        spec = _make_spec("wiki_get", frozenset(), mock_handler)
        registry = ToolRegistry([spec])

        asyncio.run(
            registry.call_tool(
                "wiki_get", {"page": "Index"}, MagicMock()
            )
        )

        self.assertEqual(
            calls[0], {"page": "Index", "page_name": "Index"}
        )

    def test_wiki_get_page_alias_survives_real_schema_validation(self):
        """Ticket #97: the MCP SDK validates call arguments against a
        tool's real advertised inputSchema *before* dispatch ever
        reaches ``call_tool()``'s normalizer. Reproduce that ordering
        directly with jsonschema against wiki_get's actual schema,
        rather than the synthetic empty-schema spec `_make_spec` builds
        (which accepts anything and so cannot show this failure).
        """
        import jsonschema

        plain_spec = next(
            s for s in ALL_SPECS if s.tool.name == "wiki_get"
        )
        # Reproduces the originally-reported bug: page_name is required
        # and page isn't an accepted property at all, so the real
        # pre-fix schema rejects a page-only call before the alias
        # normalizer ever runs.
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(
                instance={"page": "Index"},
                schema=plain_spec.tool.input_schema,
            )

        # with_page_alias is what server.py applies to every real spec
        # before building the registry -- confirm the *aliased* schema
        # both survives validation and the call still normalizes.
        aliased_spec = next(
            s
            for s in with_page_alias(ALL_SPECS)
            if s.tool.name == "wiki_get"
        )
        jsonschema.validate(
            instance={"page": "Index"},
            schema=aliased_spec.tool.input_schema,
        )

        calls = []

        async def capture_handler(client, args):
            calls.append(args)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="ok")]
            )

        spec = ToolSpec(
            tool=aliased_spec.tool,
            permissions=aliased_spec.permissions,
            handler=capture_handler,
        )
        registry = ToolRegistry([spec])
        asyncio.run(
            registry.call_tool(
                "wiki_get", {"page": "Index"}, MagicMock()
            )
        )
        self.assertEqual(
            calls[0], {"page": "Index", "page_name": "Index"}
        )

    def test_call_tool_refuses_a_differing_page_alias(self):
        """Trac #313: page_name and page that disagree are refused, not
        resolved in page_name's favour -- the caller meant one page and
        the server cannot tell which."""
        calls = []

        async def mock_handler(client, args):
            calls.append(args)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="ok")]
            )

        spec = _make_spec("wiki_get", frozenset(), mock_handler)
        registry = ToolRegistry([spec])

        result = asyncio.run(
            registry.call_tool(
                "wiki_get",
                {"page": "Wrong", "page_name": "Right"},
                MagicMock(),
            )
        )

        self.assertTrue(result.is_error)
        self.assertEqual(calls, [])

    def test_call_tool_alias_not_applied_outside_wiki(self):
        """The page alias is scoped to wiki_* tools only."""
        calls = []

        async def mock_handler(client, args):
            calls.append(args)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="ok")]
            )

        spec = _make_spec("ticket_search", frozenset(), mock_handler)
        registry = ToolRegistry([spec])

        asyncio.run(
            registry.call_tool(
                "ticket_search", {"page": "Index"}, MagicMock()
            )
        )

        self.assertNotIn("page_name", calls[0])

    def test_call_tool_unknown_raises(self):
        """Calling unknown tool raises ValueError."""
        registry = ToolRegistry(self.specs)
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(
                registry.call_tool("nonexistent", {}, MagicMock())
            )
        self.assertIn("Unknown tool", str(ctx.exception))

    def test_call_tool_filtered_out_raises(self):
        """Tool filtered by permissions raises ValueError when called."""
        registry = ToolRegistry(self.specs, frozenset({"TICKET_VIEW"}))
        # ticket_create requires TICKET_CREATE, not granted
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(
                registry.call_tool("ticket_create", {}, MagicMock())
            )
        self.assertIn("Unknown tool", str(ctx.exception))


class TestToolRegistryReadOnlyFilter(unittest.TestCase):
    """Test ToolRegistry's read_only filter -- orthogonal to and
    combinable with the permissions filter above."""

    def setUp(self):
        self.specs = [
            _make_spec("ticket_search", read_only_hint=True),
            _make_spec("ticket_create", read_only_hint=False),
            _make_spec("wiki_get", read_only_hint=True),
            _make_spec("wiki_delete", read_only_hint=False),
            _make_spec("no_annotations_at_all"),  # read_only_hint=None
        ]

    def test_read_only_false_includes_everything(self):
        """Default (read_only=False) is unaffected -- pure regression
        guard against the new parameter changing existing behavior."""
        registry = ToolRegistry(self.specs)
        self.assertEqual(registry.tool_count(), 5)

    def test_read_only_true_excludes_write_tools(self):
        registry = ToolRegistry(self.specs, read_only=True)
        names = [t.name for t in registry.list_tools()]
        self.assertIn("ticket_search", names)
        self.assertIn("wiki_get", names)
        self.assertNotIn("ticket_create", names)
        self.assertNotIn("wiki_delete", names)

    def test_read_only_true_excludes_tools_with_no_annotations(self):
        """Missing readOnlyHint is treated as NOT read-only -- the safe
        default when the signal is absent is to exclude, never to
        accidentally admit a write tool through a gap in annotations."""
        registry = ToolRegistry(self.specs, read_only=True)
        names = [t.name for t in registry.list_tools()]
        self.assertNotIn("no_annotations_at_all", names)

    def test_read_only_combines_with_permissions_filter(self):
        """A tool must pass BOTH filters when both are active."""
        specs = [
            _make_spec(
                "ticket_search",
                frozenset({"TICKET_VIEW"}),
                read_only_hint=True,
            ),
            _make_spec(
                "wiki_get",
                frozenset({"WIKI_VIEW"}),
                read_only_hint=True,
            ),
        ]
        # read-only, but WIKI_VIEW not granted -> wiki_get still excluded
        registry = ToolRegistry(
            specs, frozenset({"TICKET_VIEW"}), read_only=True
        )
        names = [t.name for t in registry.list_tools()]
        self.assertIn("ticket_search", names)
        self.assertNotIn("wiki_get", names)

    def test_call_tool_read_only_filtered_out_raises(self):
        """A write tool excluded by read_only=True can't be dispatched by
        name either -- same "unknown tool" path as permission filtering,
        so there's no separate bypass to worry about."""
        registry = ToolRegistry(self.specs, read_only=True)
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(
                registry.call_tool("ticket_create", {}, MagicMock())
            )
        self.assertIn("Unknown tool", str(ctx.exception))


class TestToolRegistryDisabledTools(unittest.TestCase):
    """Test ToolRegistry's disabled_tools filter (by tool name)."""

    def setUp(self):
        self.specs = [
            _make_spec("ticket_search", read_only_hint=True),
            _make_spec("ticket_render_check", read_only_hint=True),
            _make_spec("ticket_create", read_only_hint=False),
        ]

    def test_default_disables_nothing(self):
        self.assertEqual(ToolRegistry(self.specs).tool_count(), 3)

    def test_disabled_tool_is_not_listed(self):
        registry = ToolRegistry(
            self.specs,
            disabled_tools=frozenset({"ticket_render_check"}),
        )
        names = [t.name for t in registry.list_tools()]
        self.assertEqual(names, ["ticket_search", "ticket_create"])

    def test_combines_with_read_only(self):
        registry = ToolRegistry(
            self.specs,
            read_only=True,
            disabled_tools=frozenset({"ticket_render_check"}),
        )
        names = [t.name for t in registry.list_tools()]
        self.assertEqual(names, ["ticket_search"])

    def test_unknown_name_is_ignored(self):
        registry = ToolRegistry(
            self.specs, disabled_tools=frozenset({"no_such_tool"})
        )
        self.assertEqual(registry.tool_count(), 3)

    def test_call_disabled_tool_raises(self):
        registry = ToolRegistry(
            self.specs,
            disabled_tools=frozenset({"ticket_render_check"}),
        )
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(
                registry.call_tool(
                    "ticket_render_check", {}, MagicMock()
                )
            )
        self.assertIn("Unknown tool", str(ctx.exception))


class TestLoadPermissionsFile(unittest.TestCase):
    """Test load_permissions_file function."""

    def test_load_valid_file(self, tmp_path=None):
        """Loads valid permissions file with comments and blanks."""
        import tempfile

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".permissions", delete=False
        ) as f:
            f.write("# Read-only permissions\n")
            f.write("TICKET_VIEW\n")
            f.write("\n")
            f.write("WIKI_VIEW\n")
            f.write("# Another comment\n")
            f.write("MILESTONE_VIEW\n")
            path = f.name

        try:
            result = load_permissions_file(path)
            self.assertEqual(
                result,
                frozenset(
                    {"TICKET_VIEW", "WIKI_VIEW", "MILESTONE_VIEW"}
                ),
            )
        finally:
            Path(path).unlink()

    def test_load_file_not_found(self):
        """FileNotFoundError for nonexistent file."""
        with self.assertRaises(FileNotFoundError):
            load_permissions_file("/nonexistent/path.permissions")

    def test_load_empty_file(self):
        """ValueError for file with no permissions."""
        import tempfile

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".permissions", delete=False
        ) as f:
            f.write("# Only comments\n")
            f.write("\n")
            path = f.name

        try:
            with self.assertRaises(ValueError) as ctx:
                load_permissions_file(path)
            self.assertIn("No permissions found", str(ctx.exception))
        finally:
            Path(path).unlink()

    def test_load_invalid_permission(self):
        """ValueError for lowercase or invalid format."""
        import tempfile

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".permissions", delete=False
        ) as f:
            f.write("TICKET_VIEW\n")
            f.write("lowercase_bad\n")
            path = f.name

        try:
            with self.assertRaises(ValueError) as ctx:
                load_permissions_file(path)
            self.assertIn("Invalid permission", str(ctx.exception))
            self.assertIn("lowercase_bad", str(ctx.exception))
        finally:
            Path(path).unlink()

    def test_comments_and_blanks_ignored(self):
        """Comments and blank lines do not appear in result."""
        import tempfile

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".permissions", delete=False
        ) as f:
            f.write("# Comment\n")
            f.write("\n")
            f.write("  \n")
            f.write("TICKET_VIEW\n")
            f.write("  # Indented comment\n")
            path = f.name

        try:
            result = load_permissions_file(path)
            self.assertEqual(result, frozenset({"TICKET_VIEW"}))
        finally:
            Path(path).unlink()

    def test_duplicate_permissions_deduplicated(self):
        """Duplicate entries are deduplicated."""
        import tempfile

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".permissions", delete=False
        ) as f:
            f.write("TICKET_VIEW\n")
            f.write("TICKET_VIEW\n")
            f.write("WIKI_VIEW\n")
            path = f.name

        try:
            result = load_permissions_file(path)
            self.assertEqual(
                result, frozenset({"TICKET_VIEW", "WIKI_VIEW"})
            )
        finally:
            Path(path).unlink()


class TestPageKeyRequiredServerSide(unittest.TestCase):
    """Trac #313: the advertised schema no longer says "one of page_name /
    page" (no top-level ``anyOf``), so the server enforces it.

    Each call is first validated with jsonschema against the tool's real
    advertised schema -- the pass the MCP SDK makes before dispatch -- and
    then dispatched through ``ToolRegistry.call_tool`` over the real aliased
    ``wiki_get`` spec with a capturing handler.
    """

    def setUp(self):
        self.calls = []

        async def capture_handler(client, args):
            self.calls.append(args)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="ok")]
            )

        aliased = next(
            s
            for s in with_strict_schema(with_page_alias(ALL_SPECS))
            if s.tool.name == "wiki_get"
        )
        self.schema = aliased.tool.input_schema
        self.registry = ToolRegistry(
            [
                ToolSpec(
                    tool=aliased.tool,
                    permissions=aliased.permissions,
                    handler=capture_handler,
                )
            ]
        )

    def _call(self, arguments):
        import jsonschema

        jsonschema.validate(instance=arguments, schema=self.schema)
        return asyncio.run(
            self.registry.call_tool("wiki_get", arguments, MagicMock())
        )

    def _error_text(self, result):
        self.assertTrue(result.is_error)
        return result.content[0].text

    def test_page_only_call_is_dispatched(self):
        result = self._call({"page": "Index"})
        self.assertFalse(result.is_error)
        self.assertEqual(
            self.calls, [{"page": "Index", "page_name": "Index"}]
        )

    def test_page_name_only_call_is_dispatched(self):
        result = self._call({"page_name": "Index"})
        self.assertFalse(result.is_error)
        self.assertEqual(self.calls, [{"page_name": "Index"}])

    def test_neither_key_is_refused_naming_both(self):
        text = self._error_text(self._call({"version": 2}))
        self.assertTrue(text.startswith("Error (validation_error): "))
        self.assertIn("page_name", text)
        self.assertIn("'page'", text)
        self.assertEqual(
            text,
            "Error (validation_error): wiki_get needs a wiki page: "
            "provide exactly one of 'page_name' or 'page' (page is an "
            "alias for page_name). Neither was given.\n\n"
            "Action: Pass page_name (or its alias page) and retry.",
        )
        self.assertEqual(self.calls, [])

    def test_differing_keys_are_refused(self):
        text = self._error_text(
            self._call({"page_name": "Index", "page": "Other"})
        )
        self.assertTrue(text.startswith("Error (validation_error): "))
        self.assertIn("page_name='Index'", text)
        self.assertIn("page='Other'", text)
        self.assertEqual(
            text,
            "Error (validation_error): page_name and page are the same "
            "parameter (page is an alias), but they differ: "
            "page_name='Index', page='Other'. Provide exactly one of "
            "them.\n\n"
            "Action: Pass page_name (or its alias page), not both, and "
            "retry.",
        )
        self.assertEqual(self.calls, [])

    def test_equal_keys_are_dispatched(self):
        result = self._call({"page_name": "Index", "page": "Index"})
        self.assertFalse(result.is_error)
        self.assertEqual(
            self.calls, [{"page_name": "Index", "page": "Index"}]
        )

    def test_a_wiki_tool_without_a_page_is_not_held_to_it(self):
        """wiki_search takes no page at all: a call without one is not
        refused."""

        async def ok_handler(client, args):
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="ok")]
            )

        spec = next(
            s
            for s in with_strict_schema(with_page_alias(ALL_SPECS))
            if s.tool.name == "wiki_search"
        )
        registry = ToolRegistry(
            [
                ToolSpec(
                    tool=spec.tool,
                    permissions=spec.permissions,
                    handler=ok_handler,
                )
            ]
        )
        result = asyncio.run(
            registry.call_tool(
                "wiki_search", {"query": "x"}, MagicMock()
            )
        )
        self.assertFalse(result.is_error)

    def test_every_aliased_tool_says_one_of_the_two_is_required(self):
        """The schema cannot say it any more, so the description does:
        every tool that took the alias opens with the constraint line."""
        aliased = [
            s
            for s in with_page_alias(ALL_SPECS)
            if "page" in (s.tool.input_schema.get("properties") or {})
        ]
        self.assertEqual(len(aliased), 13)
        for spec in aliased:
            with self.subTest(tool=spec.tool.name):
                self.assertTrue(
                    (spec.tool.description or "").startswith(
                        "Input constraint: Provide exactly one of "
                        "page_name or page (page is an alias for "
                        "page_name).\n\n"
                    )
                )


class TestAllToolsCarryReadOnlyHint(unittest.TestCase):
    """Regression test for ticket #23.

    Every registered tool must declare ``annotations.readOnlyHint``
    explicitly. Without it, Claude Code plan mode can't prove a tool is
    read-only from the MCP listing alone, so it prompts for confirmation
    on every call even when the caller's permission allowlist already
    covers it -- defeating plan mode for exactly the read-only research
    tools (ticket_get, wiki_get, ...) it's most wanted for.
    """

    def test_every_tool_declares_read_only_hint(self):
        missing = [
            spec.tool.name
            for spec in [PING_SPEC] + ALL_SPECS
            if spec.tool.annotations is None
            or spec.tool.annotations.read_only_hint is None
        ]
        self.assertEqual(
            missing,
            [],
            f"Tools missing annotations.readOnlyHint: {missing}",
        )

    def test_read_only_hint_matches_write_tool_naming(self):
        """Sanity-check the hint direction, not just its presence.

        A tool named *_create/_update/_delete/_edit/_reply must be
        readOnlyHint=False; every other registered tool must be
        readOnlyHint=True. Catches an annotation copy-pasted onto the wrong
        tool.

        ``_edit`` and ``_reply`` joined the list with the comment tools
        (ticket #96). They are write verbs, so extending the convention keeps
        this a rule about naming; adding those two tools to the exception set
        below would instead have turned it into a list of things the rule
        does not apply to.
        """
        write_suffixes = (
            "_create",
            "_update",
            "_delete",
            "_edit",
            "_reply",
        )
        for spec in [PING_SPEC] + ALL_SPECS:
            name = spec.tool.name
            assert spec.tool.annotations is not None, name
            read_only = spec.tool.annotations.read_only_hint
            if name.endswith(write_suffixes) or name in {
                "ticket_attachment_put",
                "ticket_attachment_get",
                "wiki_attachment_put",
                "wiki_attachment_get",
                "wiki_file_push",
                "wiki_file_pull",
            }:
                self.assertFalse(
                    read_only, f"{name} should be readOnlyHint=False"
                )
            else:
                self.assertTrue(
                    read_only, f"{name} should be readOnlyHint=True"
                )


class TestStoredReadbackFailedIsNeverARetryableError(unittest.TestCase):
    """Trac /trac_mcp_server #140 review: a handler that lets
    WikiPageStoredReadbackFailed escape must not be told "retry later"
    (server_error) for a page that was stored -- a retry writes it twice."""

    def test_an_escaping_stored_readback_failure_says_do_not_retry(
        self,
    ):
        from trac_mcp_server.core.client import (
            WikiPageStoredReadbackFailed,
        )

        async def handler(client, args):
            raise WikiPageStoredReadbackFailed(
                "Page 'P' was stored, but reading back its new version failed",
                "P",
                "http://x/wiki/P",
                None,
            )

        spec = ToolSpec(
            tool=types.Tool(
                name="wiki_probe",
                description="probe",
                input_schema={"type": "object"},
            ),
            permissions=frozenset(),
            handler=handler,
        )
        result = asyncio.run(
            ToolRegistry([spec]).call_tool(
                "wiki_probe", {}, MagicMock()
            )
        )
        text = result.content[0].text
        self.assertNotIn("server_error", text)
        self.assertNotIn("retry later", text)
        self.assertIn("stored_readback_failed", text)
        self.assertIn("WAS stored", text)


if __name__ == "__main__":
    unittest.main()
