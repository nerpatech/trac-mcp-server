"""Wiki resource handlers for MCP server.

This module implements MCP resource handlers for exposing Trac wiki pages
as read-only resources via URI templates. Agents can discover pages via
the index resource and read individual pages by version. Content is
returned as stored -- TracWiki, byte-for-byte (ticket #69).
"""

import asyncio
import difflib
import xmlrpc.client
from typing import Any
from urllib.parse import unquote

import mcp.types as types
from pydantic_core import Url

from ...core.async_utils import run_sync, run_sync_limited
from ...core.client import TracClient
from ..tools.errors import classify_fault, format_timestamp

# XML-RPC's int is 32-bit signed: a larger version cannot be sent to Trac.
_MAX_VERSION = 2**31 - 1

# Concrete resources for list_resources(). The page URI is a template, not
# a resource: it is listed by list_resource_templates() below, so a client
# does not offer to read a page literally named "{page_name}".
WIKI_RESOURCES = [
    types.Resource(
        uri="trac://wiki/_index",  # pyright: ignore[reportArgumentType]  # MCP AnyUrl/Url type mismatch
        name="Wiki Page Index",
        description=(
            "List all wiki pages in a hierarchical tree structure. "
            "Use this to discover available pages before reading them."
        ),
        mime_type="text/plain",
    ),
]

# Resource templates for list_resource_templates()
WIKI_RESOURCE_TEMPLATES = [
    types.ResourceTemplate(
        uri_template="trac://wiki/{page_name}",
        name="Wiki Page",
        description=(
            "Read a wiki page by name, as stored: TracWiki, "
            "byte-for-byte. "
            "Query param: version=N (specific version). "
            "Example: trac://wiki/WikiStart?version=5"
        ),
        mime_type="text/plain",
    ),
]


async def handle_list_wiki_resources() -> list[types.Resource]:
    """List available wiki resources.

    Returns:
        List of Resource objects: the page index. The page itself is a
        template, see ``handle_list_wiki_resource_templates``.
    """
    return WIKI_RESOURCES


async def handle_list_wiki_resource_templates() -> list[
    types.ResourceTemplate
]:
    """List available wiki resource templates.

    Returns:
        List of ResourceTemplate objects: the wiki page URI template.
    """
    return WIKI_RESOURCE_TEMPLATES


async def handle_read_wiki_resource(
    uri: Url, client: TracClient
) -> str:
    """Read a wiki resource by URI.

    Args:
        uri: Resource URI (e.g., trac://wiki/WikiStart, trac://wiki/_index)
        client: Pre-configured TracClient instance

    Returns:
        Formatted page content with metadata, or error message.

    URI Formats:
        - trac://wiki/_index - List all pages as hierarchical tree
        - trac://wiki/{page_name} - Read specific page
        - trac://wiki/{page_name}?version=5 - Specific version

    Content is returned as stored. ``?format=markdown`` was removed
    with the rest of the Markdown read path (ticket #69) and is
    reported as an error rather than ignored, so a stale caller is
    told instead of quietly handed something else.
    """
    # Parse URI path - remove trac://wiki/ prefix
    path = str(uri)
    if path.startswith("trac://wiki/"):
        path = path[len("trac://wiki/") :]

    # Split path and query string
    if "?" in path:
        path, query_string = path.split("?", 1)
    else:
        query_string = ""

    # URL-decode the page name
    page_name = unquote(path)

    # Parse query parameters
    params = _parse_query_params(query_string)
    output_format = params.get("format")
    if output_format is not None and output_format != "tracwiki":
        return (
            f"Error (validation_error): format={output_format!r} is no "
            "longer supported -- wiki resources return the stored "
            "TracWiki byte-for-byte.\n\nHint: drop the format query "
            "parameter. To convert the result to Markdown, use the "
            "trac-convert binary."
        )
    version_str = params.get("version")
    version = None
    if version_str is not None:
        # A whole number of 1 to XML-RPC's int maximum, ASCII digits
        # only: int() alone also takes " 2", "+3" and non-ASCII digits,
        # "0" or "-1" name no version, an empty value names none either,
        # and a longer one is refused on length first -- int() of a
        # 5000-digit string raises, and a value past 2**31-1 does not
        # fit an XML-RPC int.
        if (
            not (version_str.isascii() and version_str.isdigit())
            or len(version_str) > len(str(_MAX_VERSION))
            or not 1 <= int(version_str) <= _MAX_VERSION
        ):
            return (
                f"Error (validation_error): version={version_str[:40]!r} "
                "is not a version number -- it must be a whole number "
                f"from 1 to {_MAX_VERSION}.\n\nHint: use ?version=N "
                "with N from 1 up, or drop the version query parameter "
                "to read the latest version."
            )
        version = int(version_str)

    # Handle special _index path
    if page_name == "_index":
        return await _build_page_index(client)

    # Read page
    try:
        # Fetch content and metadata in parallel (bounded by semaphore)
        content, info = await asyncio.gather(
            run_sync_limited(client.get_wiki_page, page_name, version),
            run_sync_limited(
                client.get_wiki_page_info, page_name, version
            ),
        )

        # Format response with metadata
        return _format_page_response(page_name, content, info)

    except xmlrpc.client.Fault as e:
        match classify_fault(e, "wiki"):
            case "permission_denied":
                return f"Error (permission_denied): {e.faultString}"
            case "not_found" if version is None:
                return await _build_not_found_error(client, page_name)
            case "not_found":
                # A version is missing, or the page is: only the page's
                # own info tells which.
                try:
                    info = await run_sync_limited(
                        client.get_wiki_page_info, page_name
                    )
                except xmlrpc.client.Fault as probe_fault:
                    # Only a not-found probe says the page is missing;
                    # any other fault (a 403) says nothing about it, so
                    # report what Trac said to the read, not a guess.
                    if (
                        classify_fault(probe_fault, "wiki")
                        != "not_found"
                    ):
                        return f"Error (not_found): {e.faultString}"
                    info = None
                except Exception:
                    # A transport error likewise: no claim about the page.
                    return f"Error (not_found): {e.faultString}"
                if info and isinstance(info, dict):
                    return f"Error (invalid_version): Version {version} not found for page '{page_name}'.\n\nHint: Use trac://wiki/{page_name} to see the latest version."
                return await _build_not_found_error(client, page_name)
            case _:
                return f"Error (server_error): {e.faultString}"

    except Exception as e:
        return f"Error (server_error): {str(e)}"


def _parse_query_params(query_string: str) -> dict[str, str]:
    """Parse query string into parameter dict.

    Args:
        query_string: URL query string (without leading ?)

    Returns:
        Dict of parameter name -> value
    """
    if not query_string:
        return {}

    params = {}
    for part in query_string.split("&"):
        if "=" in part:
            key, value = part.split("=", 1)
            params[unquote(key)] = unquote(value)
    return params


async def _build_page_index(client: TracClient) -> str:
    """Build hierarchical page index.

    Args:
        client: TracClient instance

    Returns:
        Formatted tree structure of all wiki pages
    """
    pages = await run_sync(client.list_wiki_pages)
    tree = _format_page_tree(pages)
    return f"# Wiki Pages\n\n{tree}"


def _format_page_tree(pages: list[str]) -> str:
    """Format page list as hierarchical tree with box-drawing characters.

    Args:
        pages: List of page names (e.g., ["WikiStart", "Dev/Setup", "Dev/Testing"])

    Returns:
        Tree structure string with box-drawing connectors

    Example output:
        Dev
        |-- Setup
        `-- Testing
        WikiStart
    """
    if not pages:
        return ""

    # Build nested dict structure
    tree: dict[str, Any] = {}
    for page in sorted(pages):
        parts = page.split("/")
        current = tree
        for part in parts:
            if part not in current:
                current[part] = {}
            current = current[part]

    # Format tree recursively
    lines: list[str] = []
    _format_tree_node(tree, "", lines, is_root=True)
    return "\n".join(lines)


def _format_tree_node(
    node: dict[str, Any],
    prefix: str,
    lines: list[str],
    is_root: bool = False,
) -> None:
    """Recursively format tree node with box-drawing characters.

    Args:
        node: Dict representing tree node (children as nested dicts)
        prefix: Current line prefix for indentation
        lines: Output lines list (mutated)
        is_root: Whether this is the root node
    """
    keys = sorted(node.keys())

    for i, key in enumerate(keys):
        is_last_child = i == len(keys) - 1

        if is_root:
            # Root level - no connector
            lines.append(key)
            child_prefix = ""
        else:
            # Nested level - add connector
            connector = "`-- " if is_last_child else "|-- "
            lines.append(f"{prefix}{connector}{key}")
            # Continuation prefix for children
            child_prefix = prefix + (
                "    " if is_last_child else "|   "
            )

        # Recurse into children
        children = node[key]
        if children:
            _format_tree_node(children, child_prefix, lines)


def _format_page_response(
    page_name: str, content: str, info: dict[str, Any]
) -> str:
    """Format page response with metadata header.

    Args:
        page_name: Wiki page name
        content: Page content (already converted to Markdown if needed)
        info: Page metadata dict with author, version, lastModified

    Returns:
        Formatted response string
    """
    author = info.get("author", "unknown")
    version = info.get("version", "unknown")
    last_modified = info.get("lastModified")

    # Format timestamp
    modified_str = (
        format_timestamp(last_modified) if last_modified else "unknown"
    )

    return f"""# {page_name}

**Author:** {author}
**Version:** {version}
**Last Modified:** {modified_str}

---

{content}"""


async def _build_not_found_error(
    client: TracClient, page_name: str
) -> str:
    """Build not found error with similar page suggestions.

    Args:
        client: TracClient instance for fetching page list
        page_name: Requested page name that wasn't found

    Returns:
        Formatted error string with suggestions
    """
    try:
        all_pages = await run_sync(client.list_wiki_pages)
        similar = difflib.get_close_matches(
            page_name, all_pages, n=5, cutoff=0.6
        )

        if similar:
            suggestions = ", ".join(similar)
            return f"Error (not_found): Page '{page_name}' not found.\n\nSimilar pages: {suggestions}"
        else:
            return f"Error (not_found): Page '{page_name}' not found.\n\nUse trac://wiki/_index to see available pages."

    except Exception:
        # If we can't get suggestions, return basic error
        return f"Error (not_found): Page '{page_name}' not found."
