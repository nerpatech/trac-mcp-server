"""MCP Server for Trac integration.

This module implements the Model Context Protocol server that enables
AI agents to interact with Trac via standardized tools and resources.

Transport: stdio (default, for Claude Desktop/Code integration) or
streamable HTTP (``--transport http``, for shared/remote deployments).
Protocol: JSON-RPC 2.0 over MCP

Note: Resources capability enables wiki page access via MCP resource protocol.
"""

import argparse
import asyncio
import functools
import logging
import sys
from collections.abc import Awaitable, Callable, Coroutine
from typing import TYPE_CHECKING, Annotated, Any, cast
from urllib.parse import parse_qs, urlsplit

import jsonschema
import mcp.server.stdio
import mcp.types as types
from mcp.server import (
    NotificationOptions,
    Server,
    ServerRequestContext,
    apply_extensions,
)
from mcp.server.models import InitializationOptions
from mcp.shared.exceptions import MCPError
from pydantic import AnyUrl, TypeAdapter, UrlConstraints
from pydantic_core import Url

from .. import __version__
from ..config_bootstrap import (
    bootstrap_server_config,
    resolve_logging_settings,
)
from ..config_schema import ServerConfig
from ..core.async_utils import run_local
from ..core.client import TracClient
from ..instances import (
    MISSING_REQUEST,
    IdentityRequiredError,
    InstanceNotAllowedError,
    InstanceRegistry,
    UnknownInstanceError,
    current_request,
    load_declared_instances,
)
from ..instances import caller_identity as _caller_identity
from ..logger import setup_logging, startup_note
from ..version import (
    cli_version,
    format_server_version,
    release_sha,
)
from . import restart
from .errors import StartupError
from .http_app import run_http
from .lifespan import server_lifespan
from .oidc import OidcClientCache, extract_bearer_token
from .protocol_gate import serve_stdio
from .resources.wiki import (
    handle_list_wiki_resource_templates,
    handle_list_wiki_resources,
    handle_read_wiki_resource,
)
from .skills import skills_extension
from .tools import (
    ALL_SPECS,
    RESTART_HOLD_SPECS,
    ToolRegistry,
    build_error_response,
    load_permissions_file,
)
from .tools.errors import IDENTITY_REQUIRED_ACTION
from .tools.file_io import set_file_access
from .tools.instance_echo import annotate
from .tools.instances import set_instance_registry
from .tools.registry import (
    ToolSpec,
    with_instance_param,
    with_page_alias,
    with_strict_schema,
)
from .tools.write_gate import gate_enabled, write_gate_line

if TYPE_CHECKING:
    from starlette.requests import Request

logger = logging.getLogger(__name__)

_SERVER_VERSION = format_server_version(__version__, release_sha())
# The ``Server`` itself is built below, after the handlers it takes.

_RESTART_HOLD_NAMES = frozenset(
    spec.tool.name for spec in RESTART_HOLD_SPECS
)

# Global instance registry (initialized in lifespan)
_instances: InstanceRegistry | None = None

# Global registry instance (initialized in main)
_registry: ToolRegistry | None = None

# Per-user OIDC client cache (initialized in main() only when the http
# transport is configured with server_config.oidc_rpc_url). None means
# "OIDC per-user mode is not active" -- the normal InstanceRegistry path is
# used unconditionally in that case, same as before this mode existed.
_oidc_cache: OidcClientCache | None = None
# ---------------------------------------------------------------------------
# Ping tool (always available, no Trac permission required)
# ---------------------------------------------------------------------------


async def _handle_ping(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle ping tool -- test Trac connectivity."""
    try:
        # run_local, not run_sync (Trac /trac_mcp_server #275): the one
        # deliberate RPC outside TRAC_MAX_PARALLEL_REQUESTS. The
        # connectivity diagnostic must not queue behind the limit, or a
        # full queue reads as Trac being down.
        version = await run_local(client.validate_connection)
        # Ticket #153: the gate's state rides along -- one attribute
        # read, and the cheapest call a session makes.
        write_gate = gate_enabled(client)
        text = (
            "Trac MCP server connected successfully. "
            f"API version: {version}\n" + write_gate_line(write_gate)
        )
        # Claude Code shows structuredContent in preference to the text
        # block when a handler returns a dict (see instance_echo.py), so
        # the dict carries everything the text does.
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structured_content={
                "message": text,
                "api_version": version,
                "write_gate": write_gate,
            },
        )
    except Exception as e:
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=f"Trac connection failed: {e}. Check TRAC_URL, TRAC_USERNAME, TRAC_PASSWORD.",
                )
            ],
            is_error=True,
        )


PING_SPEC = ToolSpec(
    tool=types.Tool(
        name="ping",
        description="Test Trac MCP server connectivity and return API version",
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {},
            "required": [],
        },
    ),
    permissions=frozenset(),
    handler=_handle_ping,
)


# ---------------------------------------------------------------------------
# Global accessors (same pattern as _trac_client)
# ---------------------------------------------------------------------------


def get_instances() -> InstanceRegistry:
    """Get the global InstanceRegistry instance.

    Returns:
        InstanceRegistry instance

    Raises:
        RuntimeError: If the registry is not initialized
    """
    if _instances is None:
        raise RuntimeError(
            "InstanceRegistry not initialized. Server lifespan not started."
        )
    return _instances


def set_instances(instances: InstanceRegistry | None) -> None:
    """Set the global InstanceRegistry instance.

    Args:
        instances: InstanceRegistry instance to set, or None to clear
    """
    global _instances
    _instances = instances


def get_registry() -> ToolRegistry:
    """Get the global ToolRegistry instance.

    Returns:
        ToolRegistry instance

    Raises:
        RuntimeError: If registry is not initialized
    """
    if _registry is None:
        raise RuntimeError("ToolRegistry not initialized.")
    return _registry


def set_registry(registry: ToolRegistry | None) -> None:
    """Set the global ToolRegistry instance.

    Args:
        registry: ToolRegistry instance to set, or None to clear
    """
    global _registry
    _registry = registry


def set_oidc_cache(cache: OidcClientCache | None) -> None:
    """Set the global OIDC per-user client cache.

    Args:
        cache: OidcClientCache to set, or None to disable per-user OIDC
            auth (the default -- see module docstring in mcp/oidc.py).
    """
    global _oidc_cache
    _oidc_cache = cache


def oidc_token_rejected(token: str) -> bool:
    """Whether Trac answered 401 to ``token`` on an earlier request.

    Always False when OIDC per-user auth is not active. Read by
    ``OidcTokenRequiredMiddleware``, which answers such a token with 401
    itself (Trac /trac_mcp_server #205).
    """
    return _oidc_cache is not None and _oidc_cache.is_rejected(token)


async def _resolve_client(instance: str | None) -> TracClient:
    """Resolve the TracClient for the current tool/resource call.

    When OIDC per-user auth is active (``_oidc_cache`` set), this is the
    *only* path a call can use to reach Trac: it reads the caller's own
    token from the current request and never touches the InstanceRegistry
    or any shared identity. Otherwise, behavior is unchanged from before
    this mode existed: resolve via the InstanceRegistry.

    Raises:
        ValueError: If ``instance`` is used together with OIDC per-user
            auth (unsupported -- see module docstring in mcp/oidc.py), or
            if the caller's Authorization header is missing/malformed.
            Both are translated into a normal tool-error response by
            existing callers, exactly like an UnknownInstanceError from
            the InstanceRegistry path.
    """
    if _oidc_cache is not None:
        if instance not in (None, "default"):
            raise ValueError(
                "The 'instance' argument is not supported when OIDC "
                "per-user authentication is configured -- this deployment "
                "serves only its single configured Trac endpoint."
            )
        request = current_request.get()
        if request is MISSING_REQUEST:
            raise IdentityRequiredError(
                "This request's HTTP request is not available, so its "
                "access token cannot be read."
            )
        request = cast("Request | None", request)
        auth_header = (
            request.headers.get("authorization") if request else None
        )
        return _oidc_cache.get_client(extract_bearer_token(auth_header))

    return get_instances().get_client(
        instance, identity=_caller_identity()
    )


# ---------------------------------------------------------------------------
# MCP protocol handlers
# ---------------------------------------------------------------------------


async def handle_list_tools() -> list[types.Tool]:
    """List available Trac tools.

    Returns all registered (and permitted) tools from the ToolRegistry.
    """
    return get_registry().list_tools()


def _wiki_resources_served() -> bool:
    """Whether wiki resources are served: exactly when ``wiki_get`` is.

    ``trac://wiki/...`` reads the same pages as ``wiki_get``, so it goes
    through the same filters, and through the one ``ToolRegistry`` that
    applies them: a permissions file without WIKI_VIEW drops ``wiki_get``
    and so the resources; ``--read-only`` keeps both (a read stays);
    disabling ``wiki_get`` withdraws both (Trac /trac_mcp_server #273).
    """
    return get_registry().has_tool("wiki_get")


def _ticket_skill_served() -> bool:
    """Whether the ``trac-tickets`` skill is served: exactly when
    ``ticket_update`` is, because it tells the client how to write. So
    ``--read-only``, a permissions file without TICKET_MODIFY and
    ``disabled_tools`` naming it all withdraw it (Trac /trac_mcp_server
    #340).
    """
    return get_registry().has_tool("ticket_update")


async def handle_list_resources() -> list[types.Resource]:
    """List available Trac resources.

    Returns the wiki page index, or nothing when ``wiki_get`` is not
    served (see ``_wiki_resources_served``).
    """
    if not _wiki_resources_served():
        return []
    return await handle_list_wiki_resources()


async def handle_list_resource_templates() -> list[
    types.ResourceTemplate
]:
    """List available Trac resource templates.

    Returns the wiki page template, or nothing when ``wiki_get`` is not
    served (see ``_wiki_resources_served``).
    """
    if not _wiki_resources_served():
        return []
    return await handle_list_wiki_resource_templates()


async def handle_read_resource(uri: Url) -> str:
    """Read a Trac resource by URI.

    Supports:
    - trac://wiki/{page_name} - Read a wiki page as stored (TracWiki,
      byte-for-byte; there is no Markdown default)
    - trac://wiki/{page_name}?version=N - Read historical version
    - trac://wiki/{page_name}?instance=/project - Read from another instance
    - trac://wiki/_index - List all wiki pages with tree structure

    ``?format=tracwiki`` is accepted (it is what is returned anyway); any
    other ``format`` value is refused with a validation error, because the
    Markdown read path was removed with ticket #69. Wiki resources are
    served only when ``wiki_get`` is; otherwise a read is refused as an
    unknown resource type, the way a filtered-out tool is refused as an
    unknown tool.

    Args:
        uri: Resource URI (e.g., trac://wiki/WikiStart)

    Returns:
        Resource content as stored, or an ``Error (...)`` text

    Raises:
        ValueError: If URI scheme or path is not recognized, or the
            resource is not served
    """
    # Validate URI scheme
    if uri.scheme != "trac":
        raise ValueError(f"Unsupported URI scheme: {uri.scheme}")

    # Route by resource type (host portion of URI)
    if uri.host == "wiki" and _wiki_resources_served():
        instance = _instance_from_query(uri.query)
        try:
            client = await _resolve_client(instance)
        except IdentityRequiredError as e:
            return f"Error (permission_denied): {e}\n\nAction: {IDENTITY_REQUIRED_ACTION}"
        except ValueError as e:
            error_type = _instance_error_type(e)
            return f"Error ({error_type}): {e}\n\nAction: Call list_instances to see what is reachable."
        return await handle_read_wiki_resource(uri, client)

    raise ValueError(f"Unknown resource type: {uri.host}")


def _instance_error_type(error: ValueError) -> str:
    """Error type for a ``ValueError`` out of instance resolution.

    Ticket #110 added ``instance_not_allowed`` beside ``unknown_instance``;
    both dispatch sites (tool calls and resource reads) map through here.
    """
    if isinstance(error, InstanceNotAllowedError):
        return "instance_not_allowed"
    if isinstance(error, UnknownInstanceError):
        return "unknown_instance"
    return "validation_error"


def _instance_from_query(query: str | None) -> str | None:
    """Extract the ``instance`` query param from a resource URI, if present."""
    params = parse_qs(query or "")
    values = params.get("instance")
    return values[0] if values else None


async def handle_call_tool(
    name: str, arguments: dict | None
) -> types.CallToolResult:
    """Handle tool execution via ToolRegistry dispatch.

    Pops the optional ``instance`` argument before dispatch so no handler
    ever sees an unexpected key, and resolves it against the InstanceRegistry
    to pick which Trac project's client to use.

    A name the registry does not serve is answered ``unknown_tool`` before
    the instance is resolved. A restart-hold tool reaches no Trac, so no
    instance is resolved for it either.

    Annotates whatever comes back with the instance it actually reached, so
    the silent fallback to the server's default is visible from the response
    alone -- see ``tools.instance_echo`` and ticket #94.

    Args:
        name: The name of the tool to execute.
        arguments: Tool arguments (optional).

    Returns:
        CallToolResult with tool output content and optional isError flag.
    """
    result = await _dispatch_tool(name, arguments)
    # Read after the call, so a notice written while it ran is on it. With
    # OIDC the text stays parseable, as below for the instance echo.
    return restart.add_notice(result, text_block=_oidc_cache is None)


async def _dispatch_tool(
    name: str, arguments: dict | None
) -> types.CallToolResult:
    """``handle_call_tool`` without the restart notice."""
    args = dict(arguments or {})
    instance = args.pop("instance", None)
    # A tool the registry does not serve (hidden by a filter, or no such
    # name) does not exist for this caller, whatever `instance` says: asking
    # first would answer a hidden tool with an instance error. Nothing is
    # reached, so this exit carries no instance annotation.
    registry = get_registry()
    if not registry.has_tool(name):
        return build_error_response(
            "unknown_tool",
            f"Unknown tool: {name}",
            "Use list_tools to see available tools.",
        )
    if name in _RESTART_HOLD_NAMES:
        # No client to resolve, but the caller is still checked (#268).
        try:
            _caller_identity()
        except IdentityRequiredError as e:
            return build_error_response(
                "permission_denied", str(e), IDENTITY_REQUIRED_ACTION
            )
        return await registry.call_tool(
            name,
            args,
            None,  # pyright: ignore[reportArgumentType]  # no Trac call
        )
    client: TracClient | None
    try:
        client = await _resolve_client(instance)
    except InstanceNotAllowedError as e:
        # Ticket #110: a caller scoped away from the DEFAULT instance must
        # still be able to ask what it may reach -- the refusal below tells
        # it to do exactly that. list_instances takes the client when it
        # has one and the registry otherwise, so it runs with none; every
        # other tool, and an explicit out-of-scope `instance`, is still
        # refused.
        if name != "list_instances" or instance is not None:
            return build_error_response(
                _instance_error_type(e),
                str(e),
                "Call list_instances to see what is reachable.",
            )
        client = None
    except IdentityRequiredError as e:
        # Trac /trac_mcp_server #268: never the default credentials. Not
        # a ValueError, so it is not read as an instance-resolution error.
        return build_error_response(
            "permission_denied", str(e), IDENTITY_REQUIRED_ACTION
        )
    except ValueError as e:
        corrective_action = (
            "Set the 'Authorization: Bearer <token>' header to your own "
            "Trac OIDC access token."
            if _oidc_cache is not None
            else "Call list_instances to see what is reachable."
        )
        return build_error_response(
            _instance_error_type(e),
            str(e),
            corrective_action,
        )

    # Resolution happened above; from here every exit is a call that reached a
    # real instance, so every exit is annotated with which one (ticket #94).
    # The unknown_instance branch is not: nothing was reached to report.
    url = getattr(getattr(client, "config", None), "trac_url", None)
    explicit = instance is not None

    result = await registry.call_tool(
        name,
        args,
        client,  # pyright: ignore[reportArgumentType]  # None only for list_instances (#110)
    )
    # With OIDC per-user auth there is exactly one instance and no
    # `instance` argument, so the echo carries no information -- and as a
    # trailing text block it turns a JSON result into JSON plus a line,
    # which code that parses the result text cannot read.
    if _oidc_cache is not None:
        return result
    return annotate(result, url, explicit)


# ---------------------------------------------------------------------------
# SDK adapters
#
# ``Server`` takes one ``(ctx, params)`` callable per method and returns
# what it is given. These adapters give the handlers above the behaviour a
# client saw from mcp 1.x's decorators (Trac /trac_mcp_server #343): tool
# arguments checked against the advertised schema, a handler's exception
# turned into a tool error result or a JSON-RPC error, and the plain
# return values wrapped in result models.
# ---------------------------------------------------------------------------


# The URI type mcp 1.x validated ``resources/read`` with: same
# normalisation, and an invalid URI is still "Invalid request parameters".
_RESOURCE_URI = TypeAdapter(
    Annotated[AnyUrl, UrlConstraints(host_required=False)]
)


def _wire_error(error: Exception) -> MCPError:
    """The JSON-RPC error mcp 1.x answered for a handler's exception."""
    return MCPError(code=0, message=str(error))


def _tool_error(message: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message)],
        is_error=True,
    )


def _served_input_schema(name: str) -> dict | None:
    """The input schema of ``name`` as served, or None for a tool this
    registry does not serve: ``handle_call_tool`` answers that one
    ``unknown_tool``, and validating first would reveal a hidden tool."""
    for tool in get_registry().list_tools():
        if tool.name == name:
            return tool.input_schema
    return None


# Marks the lifespan state ``_run_stdio`` serves with. Anything without
# the mark is taken for HTTP, so a missing request object fails closed.
_STDIO_STATE = "trac_stdio"


def _in_request_context(
    handler: Callable[[ServerRequestContext, Any], Awaitable[Any]],
) -> Callable[[ServerRequestContext, Any], Awaitable[Any]]:
    """Make this request's HTTP request current while ``handler`` runs.

    Every adapter below is registered through this: ``caller_identity``
    and the OIDC client lookup read what it sets. It is the only place
    that sets ``current_request``; see the comment there.
    """

    @functools.wraps(handler)
    async def wrapped(ctx: ServerRequestContext, params: Any) -> Any:
        request: Any = ctx.request
        state = ctx.lifespan_context
        if request is None and not (
            isinstance(state, dict) and state.get(_STDIO_STATE)
        ):
            request = MISSING_REQUEST
        token = current_request.set(request)
        try:
            return await handler(ctx, params)
        finally:
            current_request.reset(token)

    wrapped.sets_current_request = True  # pyright: ignore[reportAttributeAccessIssue]
    return wrapped


# asyncio holds only weak references to tasks, and ``_run_stdio`` waits
# for these.
_running_calls: set[asyncio.Task] = set()


async def _run_to_the_end(
    ctx: ServerRequestContext,
    name: str,
    call: Coroutine[Any, Any, types.CallToolResult],
) -> types.CallToolResult:
    """``call``, not cancelled when the connection closes under it, so a
    batch is not left half stored. ``notifications/cancelled`` stops it.

    On 2026-07-28 over HTTP a client cancels by closing the response
    stream, which cannot be told from a lost connection, so such a call
    runs to its end too."""
    task = asyncio.ensure_future(call)
    _running_calls.add(task)
    task.add_done_callback(_running_calls.discard)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # The SDK sets this before cancelling for that notification only.
        # No public accessor; test_call_outlives_connection.py pins it.
        if ctx.session._request_outbound.cancel_requested.is_set():  # pyright: ignore[reportAttributeAccessIssue]
            task.cancel()
        elif not task.done():
            logger.info(
                "The client of a running %s call went away; "
                "the call runs to its end",
                name,
            )
        raise


async def _on_call_tool(
    ctx: ServerRequestContext, params: types.CallToolRequestParams
) -> types.CallToolResult:
    arguments = params.arguments or {}
    try:
        schema = _served_input_schema(params.name)
        if schema is not None:
            try:
                jsonschema.validate(instance=arguments, schema=schema)
            except jsonschema.ValidationError as e:
                # The text is part of the protocol with the CLI, which
                # recognises an older daemon by it.
                return _tool_error(
                    f"Input validation error: {e.message}"
                )
        return await _run_to_the_end(
            ctx, params.name, handle_call_tool(params.name, arguments)
        )
    except Exception as e:
        return _tool_error(str(e))


async def _on_list_tools(
    ctx: ServerRequestContext,
    params: types.PaginatedRequestParams | None,
) -> types.ListToolsResult:
    try:
        return types.ListToolsResult(tools=await handle_list_tools())
    except Exception as e:
        raise _wire_error(e) from e


async def _on_list_resources(
    ctx: ServerRequestContext,
    params: types.PaginatedRequestParams | None,
) -> types.ListResourcesResult:
    try:
        return types.ListResourcesResult(
            resources=await handle_list_resources()
        )
    except Exception as e:
        raise _wire_error(e) from e


async def _on_list_resource_templates(
    ctx: ServerRequestContext,
    params: types.PaginatedRequestParams | None,
) -> types.ListResourceTemplatesResult:
    try:
        return types.ListResourceTemplatesResult(
            resource_templates=await handle_list_resource_templates()
        )
    except Exception as e:
        raise _wire_error(e) from e


async def _on_read_resource(
    ctx: ServerRequestContext, params: types.ReadResourceRequestParams
) -> types.ReadResourceResult:
    # Outside the ``try``: a pydantic error here is INVALID_PARAMS.
    uri = _RESOURCE_URI.validate_python(params.uri)
    try:
        # AnyUrl has the ``scheme``/``host``/``query``/``str()`` of the
        # ``Url`` the handler is typed with.
        text = await handle_read_resource(cast("Url", uri))
    except Exception as e:
        raise _wire_error(e) from e
    return types.ReadResourceResult(
        contents=[
            types.TextResourceContents(
                uri=str(uri), text=text, mime_type="text/plain"
            )
        ]
    )


server = Server(
    "trac-mcp-server",
    version=_SERVER_VERSION,
    # Else the SDK's 2026-07-28 HTTP path runs the whole ``tools/list``
    # handler before each call that has arguments.
    get_tool_input_schema=_served_input_schema,
    on_list_tools=_in_request_context(_on_list_tools),
    on_call_tool=_in_request_context(_on_call_tool),
    on_list_resources=_in_request_context(_on_list_resources),
    on_list_resource_templates=_in_request_context(
        _on_list_resource_templates
    ),
    on_read_resource=_in_request_context(_on_read_resource),
)
# Its handlers reach no Trac client, so they are not registered through
# ``_in_request_context``.
apply_extensions(server, [skills_extension(_ticket_skill_served)])


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------


def log_startup_settings(
    server_config: ServerConfig, write_gate: bool
) -> None:
    """Log whether 2026-07-28 is served (Trac /trac_mcp_server #344) and
    the write gate's state (ticket #153).

    The Trac config that carries ``write_gate`` is only loaded by the
    lifespan, which is why this line is written once that has run. The
    ``file_access`` line is not here: it needs no Trac config and stays
    in ``main()`` straight after ``set_file_access``, so it reaches the
    journal even when lifespan validation fails. At WARNING when the
    gate is off, so a switch left set after a test stands out in the
    journal instead of reading like every other startup.
    """
    logger.info(
        "modern_protocol=%s: 2026-07-28 %s served",
        "on" if server_config.modern_protocol else "off",
        "is" if server_config.modern_protocol else "is not",
    )
    if write_gate:
        logger.info("write_gate=on")
    else:
        logger.warning("write_gate=off")


def _startup_note(
    message: str, *args, level: int = logging.INFO
) -> None:
    """Log a startup line for this module's logger, printing it on stderr
    unless the logger already does (see ``logger.startup_note``)."""
    startup_note(logger, message, *args, level=level)


def advertised_specs(
    server_config: ServerConfig, declared_names: list[str]
) -> list[ToolSpec]:
    """Every tool spec main() serves, with the schema transforms applied:
    the page alias, the ``instance`` parameter (unless OIDC per-user auth
    is on) and the strict schema, in that order. With ``restart_holds_dir``
    set, the hold tools join before the strict schema: they take no
    ``instance``.

    main() builds its registry from this; tests that hold the advertised
    schemas call it too, so a transform added here reaches them (#313).
    """
    specs = with_page_alias([PING_SPEC] + ALL_SPECS)
    # With OIDC per-user auth every call goes to the one configured endpoint
    # and _resolve_client rejects any other instance; advertising the
    # argument only invites calls that are bound to fail.
    if not (
        server_config.transport == "http" and server_config.oidc_rpc_url
    ):
        specs = with_instance_param(specs, declared_names)
    if server_config.restart_holds_dir:
        specs = specs + RESTART_HOLD_SPECS
    return with_strict_schema(specs)


def build_registry(
    all_specs: list[ToolSpec],
    allowed_permissions: frozenset[str] | None,
    server_config: ServerConfig,
    permissions_file: str | None = None,
) -> ToolRegistry:
    """The registry main() serves: the permissions, read-only and
    disabled-tools filters over all_specs.

    Each active filter gets its own stderr line with the count that filter
    alone lets through; a final line gives the combined result.
    """
    total = len(all_specs)
    names = {spec.tool.name for spec in all_specs}
    configured = frozenset(server_config.disabled_tools)
    disabled = configured & names
    unknown = configured - names
    registry = ToolRegistry(
        all_specs,
        allowed_permissions,
        read_only=server_config.read_only,
        disabled_tools=disabled,
    )
    logger.info(
        "Registered %d tools (of %d total)",
        registry.tool_count(),
        total,
    )

    if allowed_permissions is not None:
        _startup_note(
            "Permissions file: %s (%d of %d tools pass)",
            permissions_file,
            ToolRegistry(all_specs, allowed_permissions).tool_count(),
            total,
        )
    if server_config.read_only:
        _startup_note(
            "Read-only mode: %d of %d tools pass",
            ToolRegistry(all_specs, read_only=True).tool_count(),
            total,
        )
    if disabled:
        _startup_note("Disabled tools: %s", ", ".join(sorted(disabled)))
    if unknown:
        _startup_note(
            "Disabled tools not found (ignored): %s",
            ", ".join(sorted(unknown)),
            level=logging.WARNING,
        )
    if "list_instances" in disabled:
        _startup_note(
            "list_instances is disabled, but error messages still tell "
            "callers to call it; they get unknown_tool",
            level=logging.WARNING,
        )
    if (
        allowed_permissions is not None
        or server_config.read_only
        or disabled
    ):
        _startup_note(
            "Tools enabled: %d of %d", registry.tool_count(), total
        )
    return registry


async def main(config_overrides: dict | None = None):
    """Run the MCP server with the configured transport.

    Resolves the server (transport) config, sets up logging appropriately
    for that transport, validates Trac connection via lifespan manager, and
    starts serving -- stdio (default) or streamable HTTP.

    Args:
        config_overrides: Optional dict with config values to override (url,
            username, password, insecure, log_file, transport, host, port,
            path, allow_unauthenticated, file_access)
    """
    # Extract log file override if provided
    log_file = (
        config_overrides.get("log_file") if config_overrides else None
    )

    try:
        server_config = bootstrap_server_config(config_overrides)
    except ValueError as e:
        sys.stderr.write(f"ERROR: Server configuration error: {e}\n")
        raise StartupError(f"Server configuration error: {e}") from e

    # Debug, level and file come from env and YAML as well as --log-file.
    # This runs after bootstrap_server_config, which loads the .env.
    try:
        logging_settings = resolve_logging_settings(log_file)
    except ValueError as e:
        sys.stderr.write(f"ERROR: Logging configuration error: {e}\n")
        raise StartupError(f"Logging configuration error: {e}") from e

    # Setup logging: MCP mode for stdio (file only, never stdout, since
    # stdio_server() uses stdout for JSON-RPC); stderr+file for http.
    # CRITICAL: This must be called BEFORE stdio_server context
    # to prevent any stdout contamination during protocol negotiation
    try:
        setup_logging(
            mode="mcp"
            if server_config.transport == "stdio"
            else "http",
            debug=logging_settings.debug,
            level=logging_settings.level,
            log_file=logging_settings.log_file,
        )
    except OSError as e:
        reason = e.strerror or str(e)
        sys.stderr.write(
            f"ERROR: Cannot open log file {e.filename}: {reason}\n"
        )
        raise StartupError(
            f"Cannot open log file {e.filename}: {reason}"
        ) from e

    # Build ToolRegistry with optional permission filtering
    permissions_file = (
        config_overrides.get("permissions_file")
        if config_overrides
        else None
    )
    allowed_permissions = None
    if permissions_file:
        try:
            allowed_permissions = load_permissions_file(
                permissions_file
            )
        except OSError as e:
            reason = e.strerror or str(e)
            where = f" ({e.filename})" if e.filename else ""
            sys.stderr.write(
                f"ERROR: Permissions file error: {reason}{where}\n"
            )
            raise StartupError(
                f"Permissions file error: {reason}{where}"
            ) from e
        except ValueError as e:
            # Bad content, and a file that is not valid UTF-8
            # (UnicodeDecodeError is a ValueError).
            sys.stderr.write(f"ERROR: Permissions file error: {e}\n")
            raise StartupError(f"Permissions file error: {e}") from e
        logger.info(
            "Loaded %d permissions from %s",
            len(allowed_permissions),
            permissions_file,
        )

    # Declared-instance names are needed for the `instance` schema
    # description; this is a cheap, side-effect-free re-parse of the same
    # YAML the lifespan will load momentarily (no live connection required).
    try:
        declared_names = sorted(load_declared_instances())
    except ValueError as e:
        sys.stderr.write(f"ERROR: Instances configuration error: {e}\n")
        raise StartupError(f"Instances configuration error: {e}") from e
    all_specs = advertised_specs(server_config, declared_names)
    registry = build_registry(
        all_specs, allowed_permissions, server_config, permissions_file
    )
    set_registry(registry)
    # bootstrap_server_config() always resolves file_access (by transport
    # when unset); the `or` only satisfies the Optional field type.
    set_file_access(
        server_config.file_access or "off",
        server_config.max_inline_bytes,
    )
    logger.info(
        "file_access=%s, max_inline_bytes=%d",
        server_config.file_access,
        server_config.max_inline_bytes,
    )
    restart.configure(
        server_config.restart_holds_dir,
        server_config.restart_notice_file,
    )
    logger.info(
        "restart_holds_dir=%s, restart_notice_file=%s",
        server_config.restart_holds_dir,
        server_config.restart_notice_file,
    )
    for warning in restart.startup_warnings(
        server_config.restart_holds_dir,
        server_config.restart_notice_file,
    ):
        _startup_note(warning, level=logging.WARNING)

    # Use lifespan manager for startup validation with config overrides.
    # NOTE: We call set_instances() directly here rather than in the lifespan
    # to avoid the Python __main__ module duplication bug. When this file
    # is run via `python -m trac_mcp_server.mcp.server`, the module is
    # loaded as __main__, but `from . import server` in lifespan.py would
    # re-import it as trac_mcp_server.mcp.server (a separate copy),
    # causing set_instances() to modify the wrong module's _instances.
    async with server_lifespan(
        config_overrides=config_overrides
    ) as ctx:
        set_instances(ctx["instances"])
        set_instance_registry(ctx["instances"])
        # The registry's (startup config) value. list_instances reports the
        # calling client's, which is built from the same config.
        log_startup_settings(server_config, ctx["instances"].write_gate)
        oidc_rpc_url = (
            server_config.oidc_rpc_url
            if server_config.transport == "http"
            else None
        )
        if oidc_rpc_url:
            logger.info(
                "OIDC per-user auth active: requests must carry their own "
                "'Authorization: Bearer <token>'; no shared identity is "
                "used for tool calls."
            )
            if (
                server_config.oidc_allow_insecure_http
                and urlsplit(oidc_rpc_url).scheme == "http"
            ):
                logger.warning(
                    "TRAC_MCP_OIDC_RPC_URL uses plain http: users' access "
                    "tokens travel unencrypted to %s.",
                    oidc_rpc_url,
                )
            set_oidc_cache(OidcClientCache(ctx["config"], oidc_rpc_url))
        try:
            if server_config.transport == "stdio":
                await _run_stdio(modern=server_config.modern_protocol)
            else:
                await run_http(server, server_config)
        finally:
            set_instances(None)
            set_instance_registry(None)
            set_registry(None)
            set_oidc_cache(None)
            set_file_access("off")
            restart.configure(None, None)


async def _run_stdio(modern: bool = False) -> None:
    """Serve the MCP protocol over stdio JSON-RPC."""
    async with mcp.server.stdio.stdio_server() as (
        read_stream,
        write_stream,
    ):
        init_options = InitializationOptions(
            server_name="trac-mcp-server",
            server_version=_SERVER_VERSION,
            capabilities=server.get_capabilities(
                notification_options=NotificationOptions(),
                experimental_capabilities={},
            ),
        )
        # Not ``server.run``: see ``protocol_gate``.
        await serve_stdio(
            server,
            read_stream,
            write_stream,
            init_options,
            {_STDIO_STATE: True},
            modern=modern,
        )
        # Calls still running at EOF; the process must not end under them.
        if _running_calls:
            await asyncio.wait(set(_running_calls))


def build_parser() -> argparse.ArgumentParser:
    """Build the ``trac-mcp-server`` CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Trac MCP Server - Model Context Protocol server for Trac integration",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Run with default config (from .env or config.yaml)
  trac-mcp-server

  # Override Trac URL
  trac-mcp-server --url https://trac.example.com

  # Override all connection settings
  trac-mcp-server --url https://trac.example.com --username admin --password secret

  # Use with insecure SSL (development only)
  trac-mcp-server --url http://localhost:8000 --insecure

  # Custom log file location
  trac-mcp-server --log-file /var/log/trac-mcp-server.log

  # Restrict tools by Trac permissions
  trac-mcp-server --permissions-file /etc/trac-mcp/read-only.permissions

  # Serve over streamable HTTP instead of stdio
  TRAC_MCP_AUTH_TOKEN=devtoken trac-mcp-server --transport http --port 8080

Note: The default stdio transport uses stdout for JSON-RPC communication with
MCP clients -- all user-facing messages are written to stderr, and stdin/stdout
must not be piped manually. This does not apply to --transport http.
        """,
    )

    parser.add_argument(
        "--url",
        help="Override Trac instance URL (takes precedence over TRAC_URL env var and config files)",
    )
    parser.add_argument(
        "--username",
        help="Override Trac username (takes precedence over TRAC_USERNAME env var and config files)",
    )
    parser.add_argument(
        "--password",
        help="Override Trac password (takes precedence over TRAC_PASSWORD env var and config files)"
        " (visible in process list -- prefer TRAC_PASSWORD env var for security)",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Skip SSL certificate verification (use only for development)",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help="Log file path (default: the LOG_FILE env var, else the "
        "logging.file config setting, else "
        "$XDG_STATE_HOME/trac-mcp-server/server.log, or "
        "~/.local/state/trac-mcp-server/server.log, for stdio and no "
        "file for http; pass an empty string to disable the file)",
    )
    parser.add_argument(
        "--permissions-file",
        help="Path to permissions file restricting available tools. "
        "Format: one Trac permission per line (e.g., TICKET_VIEW), # for comments. "
        "If not specified, all tools are available.",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        help="MCP transport to serve (default: stdio; also settable via "
        "TRAC_MCP_TRANSPORT env var or config.yaml server.transport)",
    )
    parser.add_argument(
        "--host",
        help="Bind host for --transport http (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        help="Bind port for --transport http (default: 8080)",
    )
    parser.add_argument(
        "--path",
        help="URL path the MCP endpoint is mounted at for --transport http "
        "(default: /mcp)",
    )
    parser.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="Allow --transport http to bind a non-loopback host without an "
        "auth token. Dangerous -- exposes Trac credentials to the network. "
        "Prefer setting TRAC_MCP_AUTH_TOKEN instead.",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Expose only tools marked read-only (readOnlyHint), on every "
        "transport. Also hides ticket_attachment_get, wiki_attachment_get "
        "and wiki_file_pull, which can write a local file. Also settable "
        "via TRAC_MCP_READ_ONLY env var or config.yaml server.read_only. "
        "Combinable with --permissions-file.",
    )
    parser.add_argument(
        "--file-access",
        choices=["local", "off"],
        help="Whether the file tools may read and write this process's "
        "filesystem through file_path/output_path arguments (default: "
        "local for stdio, off for http; also settable via "
        "TRAC_MCP_FILE_ACCESS or config.yaml server.file_access)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"trac-mcp-server version {cli_version()}",
    )

    return parser


def config_overrides_from_args(args: argparse.Namespace) -> dict:
    """Build the config overrides dict from parsed CLI arguments."""
    config_overrides: dict = {}
    if args.url:
        config_overrides["url"] = args.url
    if args.username:
        config_overrides["username"] = args.username
    if args.password:
        config_overrides["password"] = args.password
    if args.insecure:
        config_overrides["insecure"] = True
    if args.log_file is not None:
        # "" is meaningful: it disables the log file
        config_overrides["log_file"] = args.log_file
    if args.permissions_file:
        config_overrides["permissions_file"] = args.permissions_file
    if args.transport:
        config_overrides["transport"] = args.transport
    if args.host:
        config_overrides["host"] = args.host
    if args.port is not None:
        config_overrides["port"] = args.port
    if args.path:
        config_overrides["path"] = args.path
    if args.allow_unauthenticated:
        config_overrides["allow_unauthenticated"] = True
    if args.read_only:
        config_overrides["read_only"] = True
    if args.file_access:
        config_overrides["file_access"] = args.file_access
    return config_overrides


def run() -> None:
    """Entry point that handles errors gracefully and parses CLI arguments."""
    args = build_parser().parse_args()

    # Build config overrides dict from CLI args
    config_overrides = config_overrides_from_args(args)

    # Log config overrides to stderr (before stdio transport starts)
    if config_overrides:
        override_keys = [
            k for k in config_overrides.keys() if k != "password"
        ]
        print(
            f"Config overrides from CLI: {', '.join(override_keys)}",
            file=sys.stderr,
        )

    try:
        asyncio.run(
            main(
                config_overrides=config_overrides
                if config_overrides
                else None
            )
        )
    except StartupError:
        # Already printed to stderr where it was raised. Any other
        # RuntimeError is a bug and keeps its traceback.
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(0)


if __name__ == "__main__":
    run()
