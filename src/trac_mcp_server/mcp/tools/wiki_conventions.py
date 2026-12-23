"""``wiki_conventions`` -- an instance's declared wiki style (ticket #123).

One read-only call that answers "how do I write a page here?": the style
the instance's ``WikiStart`` declares, that style page's body, and every
``PageTemplates/*`` page. Nothing is hardcoded -- neither an instance name
nor a style name. The declaration is a line of ``WikiStart``::

    '''Wiki style:''' [auto_pm:wiki:Rules/documentation/WikiStyleAgent agent]

whose link names the style page (on this instance, or on another one
through its InterTrac prefix) and whose label is the style's name.
"""

import asyncio
import json
import re
import xmlrpc.client
from dataclasses import dataclass
from urllib.parse import urlparse

import mcp.types as types

from ...converters.common import blank_code_fences
from ...core.async_utils import run_sync_limited
from ...core.client import TracClient
from ...instances import (
    IdentityRequiredError,
    InstanceNotAllowedError,
    UnknownInstanceError,
)
from .errors import classify_fault
from .instances import (
    OidcInstanceRefusedError,
    other_instance_client,
    own_intertrac_prefix,
)
from .registry import ToolSpec

_MARKER = "'''Wiki style:'''"

#: A valid declaration: the whole line, from column 0. The page may end
#: in a ``#anchor``, accepted and dropped; an ``@`` anywhere in the target
#: (a ``page@version`` link) is not accepted, so such a line is malformed.
_DECLARATION_RE = re.compile(
    r"^'''Wiki style:''' \[(?:(?P<prefix>[A-Za-z0-9_-]+):)?wiki:"
    r"(?P<page>[^\s\]#@]+)(?:#[^\s\]@]*)? (?P<label>[a-z]+)\]\s*$"
)

#: Labels that would be indistinguishable from the tool's own status
#: values in ``style``.
_RESERVED_LABELS = frozenset({"malformed", "undeclared"})

_TEMPLATE_PREFIX = "PageTemplates/"


@dataclass(frozen=True, slots=True)
class StyleDeclaration:
    """What ``WikiStart`` declares.

    ``style`` is the declared label, or ``"malformed"`` / ``"undeclared"``.
    ``prefix``/``page``/``label`` are set only when a style was parsed
    (``prefix`` is ``None`` for a same-instance link). ``lines`` are the
    marker lines found, in document order.
    """

    style: str
    prefix: str | None
    page: str | None
    label: str | None
    lines: tuple[str, ...]


def parse_style_declaration(text: str) -> StyleDeclaration:
    """Parse ``WikiStart``'s text into a :class:`StyleDeclaration`.

    A ``{{{ }}}`` block is blanked first, so a line quoted in a code block
    (valid or not) never counts. A marker line is any line whose
    ``lstrip()`` starts with ``'''Wiki style:'''``; one that fails the
    declaration regex (leading whitespace, missing label, trailing text)
    makes the whole declaration ``malformed``, as do valid lines that
    disagree. Identical duplicates are accepted.
    """
    # blank_code_fences keeps every character position and every "\n", so
    # the blanked and the original text split into the same lines. Split
    # on "\n" only: str.splitlines also breaks on \x0c,   and the
    # like, which blanking would turn into spaces and shift the pairing.
    scan = blank_code_fences(text).split("\n")
    original = text.split("\n")
    found = [
        original[i].rstrip("\r")
        for i, line in enumerate(scan)
        if line.lstrip().startswith(_MARKER)
    ]
    if not found:
        return StyleDeclaration("undeclared", None, None, None, ())

    matches = [_DECLARATION_RE.match(line) for line in found]
    lines = tuple(found)
    if any(m is None for m in matches):
        return StyleDeclaration("malformed", None, None, None, lines)
    parsed = {
        (m["prefix"], m["page"], m["label"]) for m in matches if m
    }
    if len(parsed) != 1:
        return StyleDeclaration("malformed", None, None, None, lines)
    ((prefix, page, label),) = parsed
    if label in _RESERVED_LABELS:
        return StyleDeclaration("malformed", None, None, None, lines)
    return StyleDeclaration(label, prefix, page, label, lines)


def _fault_reason(fault: xmlrpc.client.Fault) -> str:
    """Classify a fault with :func:`classify_fault`, the classifier
    ``translate_xmlrpc_error`` uses: by fault code first (404
    ``not_found``, 403 ``permission_denied``: Trac's PermissionError
    text, "WIKI_VIEW privileges are required ...", need not contain a
    keyword, and nor need a ResourceNotFound's), then by the text with
    quoted names removed (Trac #188). ``not_found`` and
    ``permission_denied`` are reported as such; anything else is
    ``error``."""
    reason = classify_fault(fault)
    if reason in ("not_found", "permission_denied"):
        return reason
    return "error"


def _own_instance_path(client: TracClient) -> str:
    return urlparse(client.config.trac_url).path.rstrip("/")


def _failure(exc: Exception) -> tuple[str, str]:
    """``(reason, message)`` for a failed page read: a Fault is classified
    by :func:`_fault_reason`, anything else is a plain ``error``."""
    if isinstance(exc, xmlrpc.client.Fault):
        return _fault_reason(exc), str(exc.faultString)
    return "error", str(exc)


async def _read_page(client: TracClient, name: str) -> tuple[str, int]:
    """A page's body as stored, and its version.

    The info is read first and the body is pinned to the version it names,
    so the two always match even if the page is saved in between. Trac
    answers ``getPageInfo`` with ``0`` rather than a fault for a missing
    page (#119); that is reported as the not-found fault it stands for.
    """
    info = await run_sync_limited(client.get_wiki_page_info, name)
    if not isinstance(info, dict):
        raise xmlrpc.client.Fault(404, f"Page {name} does not exist")
    version = int(info["version"])
    body = await run_sync_limited(client.get_wiki_page, name, version)
    return body, version


def _style_unavailable(
    path: str, page: str, reason: str, message: str
) -> dict:
    return {
        "instance": path,
        "name": page,
        "available": False,
        "reason": reason,
        "message": message,
    }


async def _read_style_page(
    client: TracClient, prefix: str | None, page: str
) -> dict:
    """The style page's record; a failure is reported, never raised."""
    own_prefix = (own_intertrac_prefix(client) or "").lower()
    if prefix is None or prefix.lower() == own_prefix:
        target = client
        path = _own_instance_path(client)
    else:
        # InterTrac prefixes are case-insensitive; the instance path is
        # the lower-cased prefix.
        path = "/" + prefix.lower()
        try:
            target = other_instance_client(client, path)
        except OidcInstanceRefusedError as exc:
            # Trac /trac_mcp_server #269: not served with the startup
            # credentials under OIDC per-user auth.
            return _style_unavailable(
                path, page, "permission_denied", str(exc)
            )
        except IdentityRequiredError as exc:
            # Trac /trac_mcp_server #268: reported like the other
            # refusals, never served with the default credentials.
            return _style_unavailable(
                path, page, "permission_denied", str(exc)
            )
        except InstanceNotAllowedError as exc:
            return _style_unavailable(
                path, page, "instance_not_allowed", str(exc)
            )
        except UnknownInstanceError as exc:
            return _style_unavailable(
                path, page, "unknown_instance", str(exc)
            )
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            return _style_unavailable(path, page, "error", str(exc))

    try:
        body, version = await _read_page(target, page)
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        return _style_unavailable(path, page, *_failure(exc))
    return {
        "instance": path,
        "name": page,
        "version": version,
        "body": body,
    }


async def _read_wikistart(client: TracClient) -> str:
    """WikiStart's text; ``""`` when the page does not exist."""
    try:
        return await run_sync_limited(client.get_wiki_page, "WikiStart")
    except xmlrpc.client.Fault as exc:
        if _fault_reason(exc) == "not_found":
            return ""
        raise


async def _read_template(client: TracClient, name: str) -> dict:
    """One template's record; a failed read is reported, never raised."""
    try:
        body, version = await _read_page(client, name)
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        reason, message = _failure(exc)
        return {
            "name": name,
            "available": False,
            "reason": reason,
            "message": message,
        }
    return {"name": name, "version": version, "body": body}


async def _read_templates(client: TracClient) -> list[dict]:
    names = sorted(
        n
        for n in await run_sync_limited(client.list_wiki_pages)
        if n.startswith(_TEMPLATE_PREFIX)
    )
    return list(
        await asyncio.gather(
            *(_read_template(client, n) for n in names)
        )
    )


async def _handle_conventions(
    client: TracClient, args: dict
) -> types.CallToolResult:
    """Handle wiki_conventions."""
    declaration = parse_style_declaration(await _read_wikistart(client))

    async def no_style_page() -> None:
        return None

    # Neither read raises for a per-page failure, so no return_exceptions.
    style_page, templates = await asyncio.gather(
        _read_style_page(client, declaration.prefix, declaration.page)
        if declaration.page is not None
        else no_style_page(),
        _read_templates(client),
    )

    result = {
        "style": declaration.style,
        "declaration_lines": list(declaration.lines),
        "style_page": style_page,
        "templates": templates,
    }
    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text",
                text=json.dumps(result, ensure_ascii=False, indent=2),
            )
        ],
        structured_content=result,
    )


WIKI_CONVENTIONS_TOOLS = [
    types.Tool(
        name="wiki_conventions",
        description=(
            "Get an instance's wiki conventions in one read-only call: the "
            "style its WikiStart declares (a line "
            "`'''Wiki style:''' [<prefix>:wiki:<StylePage> <name>]`, or "
            "`undeclared`/`malformed`), that style page's body as stored "
            "(read from the instance the link names, within the caller's "
            "allowed instances; reported unavailable with a reason rather "
            "than failing), and every PageTemplates/* page with its body. "
            "Bodies are TracWiki, byte-for-byte."
        ),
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
]

WIKI_CONVENTIONS_SPECS: list[ToolSpec] = [
    ToolSpec(
        tool=WIKI_CONVENTIONS_TOOLS[0],
        permissions=frozenset({"WIKI_VIEW"}),
        handler=_handle_conventions,
    ),
]
