"""ToolSpec and ToolRegistry for permission-based tool filtering.

This module provides a centralized registry for MCP tools that supports
filtering based on Trac permissions, enabling operators to restrict which
tools are exposed to AI agents.

Key concepts:
- ToolSpec: Immutable dataclass linking a Tool definition, required permissions,
  and an async handler with standardized signature (client, args) -> CallToolResult.
- ToolRegistry: Filters specs by allowed permissions at construction time,
  then provides list_tools() and call_tool() dispatch with error translation.
- load_permissions_file: Reads a simple text file of Trac permission names.
"""

import json
import logging
import xmlrpc.client
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import mcp.types as types

from ...core.client import (
    TracClient,
    WikiPageStoredReadbackFailed,
    WikiPageWriteOutcomeUnknown,
)
from ...core.scope import DestinationOutOfScope

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Immutable specification for a single MCP tool.

    Attributes:
        tool: The MCP Tool definition (name, description, inputSchema).
        permissions: Trac permissions required to use this tool.
            Empty frozenset means the tool is always available (no permission needed).
        handler: Async handler with signature (client, args) -> CallToolResult.
        argument_permissions: Optional. Maps an (argument name, value) pair
            to the permissions that value needs ON TOP OF ``permissions``.
            Default empty. Enforced by ToolRegistry only while a
            permissions file is active: a call whose argument (or, when
            omitted, its inputSchema ``default``) is such a value, and
            whose permissions the file does not grant, is refused with
            ``permission_denied`` before the handler runs. For a tool
            that is only partly a Trac render, e.g. ``wiki_file_pull``
            (Trac /trac_mcp_server #321).
    """

    tool: types.Tool
    permissions: frozenset[str]
    handler: Callable[
        [TracClient, dict], Awaitable[types.CallToolResult]
    ]
    argument_permissions: Mapping[
        tuple[str, object], frozenset[str]
    ] = field(default_factory=dict)


# (tool, argument, value) -> corrective action of the permission_denied
# refusal; any other pair gets the generic wording.
_ARGUMENT_REFUSAL_HINTS: dict[tuple[str, str, object], str] = {
    **{
        ("wiki_file_pull", "format", fmt): (
            "Pass format=tracwiki for the stored source; markdown and "
            "html are Trac's render and also need TICKET_VIEW."
        )
        for fmt in ("markdown", "html")
    },
    ("user_activity", "include_wiki", True): (
        "Pass include_wiki=false for the ticket activity alone; the "
        "wiki edits also need WIKI_VIEW."
    ),
}


def _is_read_only_tool(spec: ToolSpec) -> bool:
    """True if a spec's own Tool.annotations declare it read-only.

    Every ToolSpec in this codebase sets readOnlyHint explicitly (True for
    view/search/list/get, False for create/update/delete) -- reusing that
    existing, already-accurate signal means read-only mode needs no
    separate classification to maintain. A tool with no annotations, or an
    unset/falsy readOnlyHint, is treated as NOT read-only: the safe default
    when the signal is missing is to exclude, not to accidentally admit a
    write tool.
    """
    annotations = spec.tool.annotations
    return bool(annotations and annotations.read_only_hint)


class ToolRegistry:
    """Registry of ToolSpecs with optional permission- and read-only-based
    filtering.

    If allowed_permissions is None, all specs pass that filter (backward
    compat). Otherwise, a spec passes it only if:
    - its permissions set is empty (always available), or
    - its permissions are a subset of allowed_permissions.

    If read_only is True, a spec passes only if its own Tool.annotations
    say it's read-only (see _is_read_only_tool) -- independent of the
    permissions filter above, so both can be combined. A tool excluded
    this way isn't just hidden from list_tools(): calling it by name still
    dispatches through call_tool(), which raises the same "unknown tool"
    ValueError as a permissions-filtered-out tool, so there's no separate
    code path to keep this from being bypassed.

    disabled_tools names tools to drop outright, by Tool.name -- for a
    tool that can't work in a particular deployment (e.g. one that needs a
    Trac plugin the server doesn't have) and would otherwise only produce
    errors. A tool must pass all three filters, so their order doesn't
    matter; a disabled tool takes the same "unknown tool" dispatch path.
    """

    def __init__(
        self,
        specs: list[ToolSpec],
        allowed_permissions: frozenset[str] | None = None,
        read_only: bool = False,
        disabled_tools: frozenset[str] = frozenset(),
    ):
        self._specs: dict[str, ToolSpec] = {}
        # Tool name -> {(argument, value): permissions the allowed set
        # lacks}, only for pairs not covered; empty without a filter.
        self._uncovered: dict[
            str, dict[tuple[str, object], frozenset[str]]
        ] = {}
        for spec in specs:
            if spec.tool.name in disabled_tools:
                continue
            if read_only and not _is_read_only_tool(spec):
                continue
            if (
                allowed_permissions is not None
                and spec.permissions
                and not spec.permissions <= allowed_permissions
            ):
                continue
            self._specs[spec.tool.name] = spec
            if allowed_permissions is not None:
                missing = {
                    pair: needed - allowed_permissions
                    for pair, needed in spec.argument_permissions.items()
                    if not needed <= allowed_permissions
                }
                if missing:
                    self._uncovered[spec.tool.name] = missing

    def list_tools(self) -> list[types.Tool]:
        """Return list of types.Tool for all registered (permitted) specs."""
        return [spec.tool for spec in self._specs.values()]

    def tool_count(self) -> int:
        """Return number of registered tools."""
        return len(self._specs)

    def has_tool(self, name: str) -> bool:
        """Whether ``name`` is served: registered and past every filter."""
        return name in self._specs

    def _argument_permission_refusal(
        self, spec: ToolSpec, arguments: dict
    ) -> types.CallToolResult | None:
        """The permission_denied result for a call whose argument value
        needs a permission the permissions file lacks, or None.

        The value is the call's own, or the property's ``default`` in the
        tool's inputSchema when the call omits it. Runs before the
        handler, so no Trac call precedes the refusal.
        """
        uncovered = self._uncovered.get(spec.tool.name)
        if not uncovered:
            return None
        properties = (spec.tool.input_schema or {}).get(
            "properties"
        ) or {}
        for (arg, value), missing in uncovered.items():
            if arg in arguments:
                actual = arguments[arg]
            else:
                actual = (properties.get(arg) or {}).get("default")
            if actual != value:
                continue
            from .errors import build_error_response

            needs = ", ".join(sorted(missing))
            shown = (
                json.dumps(value) if isinstance(value, bool) else value
            )
            return build_error_response(
                "permission_denied",
                f"{spec.tool.name} {arg}={shown} needs {needs}, which "
                "this server's permissions file does not grant",
                _ARGUMENT_REFUSAL_HINTS.get(
                    (spec.tool.name, arg, value),
                    f"Pass another {arg}; {arg}={shown} also needs "
                    f"{needs}.",
                ),
            )
        return None

    async def call_tool(
        self,
        name: str,
        arguments: dict | None,
        client: TracClient,
    ) -> types.CallToolResult:
        """Dispatch tool call to registered handler.

        Provides centralized error handling for XML-RPC faults, validation
        errors, and unexpected exceptions, translating them into structured
        CallToolResult responses with corrective actions.

        Args:
            name: Tool name to invoke.
            arguments: Tool arguments (may be None).
            client: TracClient instance.

        Returns:
            CallToolResult from the handler.

        Raises:
            ValueError: If tool name is not registered (unknown or filtered out).
        """
        from .errors import build_error_response, translate_xmlrpc_error

        spec = self._specs.get(name)
        if spec is None:
            raise ValueError(f"Unknown tool: {name}")
        problem = _page_key_problem(
            name, arguments or {}, spec.tool.input_schema
        )
        if problem is not None:
            return build_error_response("validation_error", *problem)
        refusal = self._argument_permission_refusal(
            spec, arguments or {}
        )
        if refusal is not None:
            return refusal
        args = _normalize_arg_aliases(name, arguments or {})
        try:
            return await spec.handler(client, args)
        except xmlrpc.client.Fault as e:
            domain = _domain_from_tool_name(name)
            entity_name = _entity_name_from_args(name, args)
            logger.warning(
                "XML-RPC fault in %s: %s", name, e.faultString
            )
            return translate_xmlrpc_error(e, domain, entity_name)
        except DestinationOutOfScope as e:
            # Ticket #118: the session refused a request outside the
            # caller's allowlist -- the same refusal #110 gives up front,
            # so the same error type, wherever in a tool it surfaced.
            return build_error_response(
                "instance_not_allowed",
                str(e),
                "Call list_instances to see what is reachable.",
            )
        except WikiPageStoredReadbackFailed as e:
            # Trac /trac_mcp_server #140: every wiki write tool catches this
            # itself and reports the page as stored. A handler that lets it
            # escape must still not fall to server_error's "retry later" --
            # the page WAS stored, and a retry writes it twice.
            return build_error_response(
                "stored_readback_failed",
                f"{e} The page WAS stored.",
                f"Do not retry the write; check the page with "
                f"wiki_get(page_name='{e.page_name}').",
            )
        except WikiPageWriteOutcomeUnknown as e:
            # Trac /trac_mcp_server #354: not server_error's "retry
            # later" -- the page may be stored.
            logger.warning("Write outcome unknown in %s: %s", name, e)
            return build_error_response(
                "write_outcome_unknown",
                str(e),
                f"Read the page with "
                f"wiki_get(page_name='{e.page_name}') before writing "
                "again.",
            )
        except ValueError as e:
            return build_error_response(
                "validation_error",
                str(e),
                "Check parameter values and retry; if they are valid, "
                "the error came from Trac's reply and is worth "
                "reporting.",
            )
        except Exception as e:
            logger.exception("Unexpected error in tool %s", name)
            return build_error_response(
                "server_error",
                str(e),
                "Contact Trac administrator or retry later.",
            )


# Exact tool name -> {alias: canonical}. Checked before any prefix match,
# for an alias that only applies to one tool in a name-prefix family --
# e.g. `type` means `ticket_type` on `ticket_create`, but `ticket_update`
# already uses `type` as its own canonical key, so a `ticket_`-prefix
# entry would wrongly rewrite `ticket_update` calls too (ticket #97).
_ARG_ALIASES_EXACT: dict[str, dict[str, str]] = {
    "ticket_create": {"type": "ticket_type"},
}

# Prefix -> {alias: canonical}. Applied at dispatch so every handler and
# error-message helper only ever needs to know the canonical key.
_ARG_ALIASES: dict[str, dict[str, str]] = {
    "wiki_": {"page": "page_name"},
}


def _normalize_arg_aliases(name: str, args: dict) -> dict:
    """Fill in canonical argument keys from known aliases.

    Never overwrites an explicitly supplied canonical value; only fills it
    in when absent. E.g. a ``wiki_*`` call passing ``page`` instead of the
    documented ``page_name`` is normalized here, once, so handlers and
    ``_entity_name_from_args`` keep reading only ``page_name``.

    An exact tool-name match in ``_ARG_ALIASES_EXACT`` takes priority over
    a prefix match in ``_ARG_ALIASES`` -- the two are deliberately
    independent so a family-wide prefix alias (``wiki_``) and a one-tool
    exact alias (``ticket_create``) can coexist without the prefix rule
    firing on a sibling tool it shouldn't touch (``ticket_update``).
    """
    aliases = _ARG_ALIASES_EXACT.get(name)
    if aliases is None:
        for prefix, prefix_aliases in _ARG_ALIASES.items():
            if name.startswith(prefix):
                aliases = prefix_aliases
                break
    if not aliases:
        return args
    for alias, canonical in aliases.items():
        if alias in args and canonical not in args:
            args = {**args, canonical: args[alias]}
    return args


def _page_key_problem(
    name: str, args: dict, schema: dict[str, Any] | None
) -> tuple[str, str] | None:
    """Why a ``wiki_*`` call's page keys are unusable, as (message,
    corrective action), or None.

    The page alias (#97) means a tool that needs a page takes it as
    ``page_name`` or ``page``, and exactly one of the two must name it. The
    advertised schema cannot say so: a top-level ``anyOf`` makes the
    Anthropic API refuse every request that carries the tool (Trac #313),
    so ``with_page_alias`` leaves both keys optional and the rule is
    enforced here, before ``_normalize_arg_aliases`` fills one from the
    other:

    - both given and different: refused for any ``wiki_*`` tool -- the
      caller named two pages and the server cannot tell which was meant;
    - neither given: refused for a tool whose schema carries the ``page``
      alias, which ``with_page_alias`` adds only to tools that require
      ``page_name``. A ``wiki_*`` tool that takes no page is not touched.
    """
    if not name.startswith("wiki_"):
        return None
    has_name = "page_name" in args
    has_page = "page" in args
    if has_name and has_page:
        if args["page_name"] != args["page"]:
            return (
                "page_name and page are the same parameter (page is an "
                f"alias), but they differ: page_name={args['page_name']!r}, "
                f"page={args['page']!r}. Provide exactly one of them.",
                "Pass page_name (or its alias page), not both, and retry.",
            )
        return None
    properties = (schema or {}).get("properties") or {}
    if not (has_name or has_page) and "page" in properties:
        return (
            f"{name} needs a wiki page: provide exactly one of 'page_name' "
            "or 'page' (page is an alias for page_name). Neither was given.",
            "Pass page_name (or its alias page) and retry.",
        )
    return None


def _entity_name_from_args(name: str, args: dict) -> str | None:
    """Extract entity name from tool arguments for contextual error messages.

    Maps tool name prefixes to the relevant argument key so that
    ``translate_xmlrpc_error`` can produce messages like
    "find pages similar to 'MyPage'" instead of generic ones.
    """
    if name.startswith("wiki_"):
        return args.get("page_name")
    if name.startswith("milestone_"):
        return args.get("name")
    return None


def _domain_from_tool_name(name: str) -> str:
    """Derive error domain from tool name for corrective action messages.

    Maps tool names like 'ticket_search', 'wiki_get', 'milestone_list'
    to their error domain ('ticket', 'wiki', 'milestone').
    Falls back to 'ticket' for unrecognized patterns.
    """
    if name.startswith("wiki_"):
        return "wiki"
    if name.startswith("milestone_"):
        return "milestone"
    if name.startswith("ticket_"):
        return "ticket"
    return "ticket"


def with_instance_param(
    specs: list[ToolSpec], names: list[str]
) -> list[ToolSpec]:
    """Return new specs with an optional ``instance`` argument added.

    Applied unconditionally to every tool spec -- hiding the parameter
    behind config would defeat the point of making other Trac projects
    discoverable. Additive and optional: existing ``required`` lists are
    left untouched, so callers that never pass ``instance`` see identical
    behavior to before.

    Args:
        specs: Tool specs to augment.
        names: Configured (declared) instance names, for the description.

    Returns:
        New list of ToolSpec with the same permissions/handler but an
        updated inputSchema.
    """
    # Every result names the instance it reached, in `instance` /
    # `instance_source` (ticket #94), so the omitted case is stated rather
    # than guessed at. Said here because this description is the only place
    # a caller reads about the argument at all.
    echoed = (
        " Omitting it uses the server's default instance; the result says "
        "which instance answered, as instance/instance_source."
    )
    if names:
        description = (
            "Optional. Route this call to another configured Trac instance "
            f"instead of the default. Configured instances: {', '.join(names)}. "
            "Any other project on the same Trac host as the default instance "
            "is also reachable ad-hoc via its path, e.g. '/project'."
            + echoed
        )
    else:
        description = (
            "Optional. Route this call to another project on the same Trac "
            "host as the default instance, addressed by path, e.g. "
            "'/project'. No named instances are configured." + echoed
        )

    result = []
    for spec in specs:
        schema: dict[str, Any] = dict(
            spec.tool.input_schema
            or {"type": "object", "properties": {}, "required": []}
        )
        properties: dict[str, Any] = dict(
            schema.get("properties") or {}
        )
        properties["instance"] = {
            "type": "string",
            "description": description,
        }
        schema["properties"] = properties
        new_tool = spec.tool.model_copy(update={"input_schema": schema})
        result.append(
            ToolSpec(
                tool=new_tool,
                permissions=spec.permissions,
                handler=spec.handler,
                argument_permissions=spec.argument_permissions,
            )
        )
    return result


# Opens the description of every tool `with_page_alias` rewrites. A client
# used to derive an "Input constraint" line from the old top-level `anyOf`;
# with that gone (Trac #313) the server states it itself.
PAGE_KEY_CONSTRAINT = (
    "Input constraint: Provide exactly one of page_name or page "
    "(page is an alias for page_name).\n\n"
)


def with_page_alias(specs: list[ToolSpec]) -> list[ToolSpec]:
    """Let a `wiki_*` tool's schema accept `page` as well as `page_name`.

    The MCP SDK validates call arguments against a tool's advertised
    `inputSchema` *before* dispatch ever reaches `_normalize_arg_aliases`
    (ticket #97). A schema that lists `page_name` as `required` rejects a
    `page`-only call before the alias can ever run -- `_ARG_ALIASES`'
    `wiki_` entry was correct but unreachable. For every `wiki_*` spec
    whose schema requires `page_name`, adds an optional `page` property
    and drops `page_name` from `required`, so an aliased call survives
    validation.

    It adds no top-level `anyOf` for "one of the two" (Trac #313): the
    Anthropic API refuses every request carrying a tool whose schema has
    `anyOf`, `oneOf` or `allOf` at the top level. The rule is enforced by
    `_page_key_problem` at dispatch instead, and stated in the tool's
    description, which opens with `PAGE_KEY_CONSTRAINT`.

    Args:
        specs: Tool specs to augment.

    Returns:
        New list of ToolSpec with the same permissions/handler but an
        updated inputSchema.
    """
    result = []
    for spec in specs:
        schema = spec.tool.input_schema or {}
        properties = schema.get("properties") or {}
        required = schema.get("required") or []
        if (
            not spec.tool.name.startswith("wiki_")
            or "page_name" not in properties
            or "page_name" not in required
        ):
            result.append(spec)
            continue

        new_properties: dict[str, Any] = dict(properties)
        new_properties.setdefault(
            "page",
            {
                "type": "string",
                "description": "Alias for page_name.",
            },
        )
        new_schema: dict[str, Any] = dict(schema)
        new_schema["properties"] = new_properties
        new_schema["required"] = [
            r for r in required if r != "page_name"
        ]
        new_tool = spec.tool.model_copy(
            update={
                "input_schema": new_schema,
                "description": PAGE_KEY_CONSTRAINT
                + (spec.tool.description or ""),
            }
        )
        result.append(
            ToolSpec(
                tool=new_tool,
                permissions=spec.permissions,
                handler=spec.handler,
                argument_permissions=spec.argument_permissions,
            )
        )
    return result


def with_strict_schema(specs: list[ToolSpec]) -> list[ToolSpec]:
    """Set `additionalProperties: false` on every tool's inputSchema.

    No tool schema in this codebase sets this (ticket #97), so an
    argument name the schema doesn't define -- e.g. `type` passed to the
    old `ticket_create`, which only advertised `ticket_type` -- passes
    jsonschema validation and is silently dropped by the handler instead
    of erroring. Applied last in the schema post-processing pipeline, so
    it locks down the final property set rather than a partial one.

    Args:
        specs: Tool specs to augment.

    Returns:
        New list of ToolSpec with the same permissions/handler but an
        updated inputSchema.
    """
    result = []
    for spec in specs:
        schema: dict[str, Any] = dict(
            spec.tool.input_schema
            or {"type": "object", "properties": {}, "required": []}
        )
        schema["additionalProperties"] = False
        new_tool = spec.tool.model_copy(update={"input_schema": schema})
        result.append(
            ToolSpec(
                tool=new_tool,
                permissions=spec.permissions,
                handler=spec.handler,
                argument_permissions=spec.argument_permissions,
            )
        )
    return result


def load_permissions_file(path: str | Path) -> frozenset[str]:
    """Load permissions from a text file.

    Format: one permission per line, ``#`` for comments, blank lines ignored.

    Example file::

        # Read-only permissions
        TICKET_VIEW
        WIKI_VIEW
        MILESTONE_VIEW

    Args:
        path: Path to the permissions file.

    Returns:
        Frozenset of permission strings.

    Raises:
        FileNotFoundError: If the file does not exist.
        ValueError: If the file contains invalid permissions or is empty.
    """
    path = Path(path)
    permissions: set[str] = set()
    for line_num, line in enumerate(path.read_text().splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Validate: Trac permissions are UPPER_SNAKE_CASE
        if (
            not stripped.replace("_", "").isalpha()
            or not stripped.isupper()
        ):
            raise ValueError(
                f"Invalid permission '{stripped}' at line {line_num} in {path}. "
                "Expected UPPER_SNAKE_CASE (e.g., TICKET_VIEW)."
            )
        permissions.add(stripped)
    if not permissions:
        raise ValueError(
            f"No permissions found in {path}. File must contain at least one permission."
        )
    return frozenset(permissions)
