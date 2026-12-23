"""``list_instances`` MCP tool -- discover reachable Trac instances.

Surfaces both the configured (named + default) instances and, optionally,
other projects visible on the same Trac host via ``scrape_project_index``.
"""

import logging
from urllib.parse import urlparse

import mcp.types as types

from ...core.async_utils import run_local
from ...core.client import TracClient
from ...core.scope import ScopedSession
from ...detection.web_scraper import scrape_project_index
from ...instances import (
    IdentityRequiredError,
    InstanceNotAllowedError,
    InstanceRegistry,
    UnknownInstanceError,
    caller_identity,
)
from .errors import IDENTITY_REQUIRED_ACTION, build_error_response
from .registry import ToolSpec

logger = logging.getLogger(__name__)

# (connect, read) seconds for the discovery scrape: a best-effort page
# fetch, not an RPC call, so not the configurable (up to 300 s) rpc_timeout.
_SCRAPE_TIMEOUT = (10, 10)


def _unscoped_copy(session: ScopedSession) -> ScopedSession:
    """A session for the same origin and credentials as ``session`` but
    with no allowlist, for the one fetch of the host's project index."""
    # ``own_url`` is a prepared URL, typed ``str | None`` by requests but
    # always set from the client's trac_url.
    own_url = session.own_url
    if own_url is None:
        raise ValueError("the client session has no own URL")
    copy = ScopedSession(own_url, None)
    copy.auth = session.auth
    copy.verify = session.verify
    copy.cert = session.cert
    copy.proxies = dict(session.proxies)
    copy.trust_env = session.trust_env
    return copy


INSTANCE_TOOLS = [
    types.Tool(
        name="list_instances",
        description=(
            "List Trac instances reachable from this server: named instances "
            "from configuration, and (when discover=true) other projects "
            "visible on the same Trac host's project index. Use the returned "
            "path (e.g. '/project') as the 'instance' argument on any other "
            "tool to target that project."
        ),
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "discover": {
                    "type": "boolean",
                    "description": (
                        "Scrape the Trac host's project index for other "
                        "reachable projects (default: true)."
                    ),
                    "default": True,
                },
            },
            "required": [],
        },
    )
]

# Module-level accessor mirroring server.py's get_client()/set_client()
# pattern. A direct `tools -> server` import would be circular, since
# server.py imports INSTANCE_SPECS from this module.
_registry_ref: InstanceRegistry | None = None


def set_instance_registry(registry: InstanceRegistry | None) -> None:
    """Install the InstanceRegistry the list_instances handler reads from."""
    global _registry_ref
    _registry_ref = registry


def get_instance_registry() -> InstanceRegistry | None:
    """The installed InstanceRegistry, or ``None`` before startup wires
    one in. Ticket #86's other tool modules read it through here rather
    than through ``server.py`` for the same reason ``_registry_ref``
    exists at all: a direct ``tools -> server`` import would be
    circular, since ``server.py`` imports tool specs from this package."""
    return _registry_ref


class OidcInstanceRefusedError(Exception):
    """Another instance was asked for under OIDC per-user authentication."""


def other_instance_client(caller: TracClient, path: str) -> TracClient:
    """A client for the instance at ``path``, acting as this caller
    (Trac /trac_mcp_server #269).

    Under OIDC per-user auth, ``caller_identity()`` is ``None``, so the
    registry would answer with the startup credentials -- a service
    account when ``TRAC_USERNAME``/``TRAC_PASSWORD`` are set -- and the
    caller would read another instance as that account. ``server.py``'s
    ``_resolve_client`` and ``list_instances`` refuse another instance in
    that mode; this is the same refusal for a tool that reaches into one
    itself. ``caller`` is the client the call itself runs with: its
    ``config.bearer_token`` is what marks the mode.

    Raises:
        OidcInstanceRefusedError: ``caller`` carries a bearer token.
        UnknownInstanceError: no registry is installed yet, or none matches.
        IdentityRequiredError, InstanceNotAllowedError: as the registry's
            ``get_client`` raises them.
    """
    if caller.config.bearer_token:
        raise OidcInstanceRefusedError(
            "Another instance is not available when OIDC per-user "
            "authentication is configured -- this deployment serves "
            "only its single configured Trac endpoint."
        )
    registry = get_instance_registry()
    if registry is None:
        raise UnknownInstanceError("Instance registry not initialized.")
    return registry.get_client(path, identity=caller_identity())


def local_intertrac_bases() -> frozenset[str]:
    """InterTrac dispatcher bases -- one per configured instance -- that
    are ours, for ``preview.checks``'s ``missing_intertrac_realm`` check
    (ticket #86). One helper rather than three call sites each reading
    the registry and stripping trailing slashes their own way -- the
    project's own "not a check re-implemented per handler" rule
    (``write_gate.py``'s module docstring) applies just as much to the
    piece that FEEDS a check as to the check itself.

    Empty before the registry is wired in (mirrors ``describe()``'s own
    None guard in ``_handle_list_instances``) -- the check simply does
    not fire, which is the status quo this ticket is about, not a new
    failure mode.
    """
    registry = _registry_ref
    if registry is None:
        return frozenset()
    return frozenset(
        entry["url"].rstrip("/") for entry in registry.describe()
    )


def own_intertrac_prefix(client: TracClient) -> str | None:
    """The InterTrac prefix OTHER instances would use to reach the one
    ``client`` is talking to right now, for ``preview.checks``'s
    ``self_intertrac_prefix`` check (ticket #105).

    Unlike ``local_intertrac_bases``, this is per-``client``, not
    per-registry: which instance a call is writing to depends on the
    ``instance`` argument that resolved ``client`` (`Reference/mcp/
    TracMcpMultiInstance`), and every configured prefix on this host
    already equals its instance's own URL path segment (confirmed
    against `Reference/trac/InterTrac`'s list -- `/trac_mcp_server` is
    prefix ``trac_mcp_server``, etc.), so the path segment IS the
    prefix rather than merely resembling it.

    ``None`` when ``client.config`` carries no usable ``trac_url`` --
    a ``Config`` a test constructs by hand, or a bare ``MagicMock``
    whose auto-created ``trac_url`` attribute is not a string at all
    (``urlparse`` raises ``TypeError`` on one, not the ``AttributeError``
    a ``getattr`` default would catch) -- and the check this feeds
    simply does not fire, the same convention ``local_intertrac_bases``
    follows when the registry isn't wired in.
    """
    trac_url = getattr(client.config, "trac_url", None)
    if not isinstance(trac_url, str) or not trac_url:
        return None
    path = urlparse(trac_url).path.rstrip("/")
    if not path:
        return None
    return path.rsplit("/", 1)[-1] or None


def _host_root(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _single_endpoint_result(
    url: str, write_gate: bool
) -> types.CallToolResult:
    """list_instances under OIDC per-user auth: no registry, no outbound call."""
    # Imported here: write_gate imports this module at load time.
    from .write_gate import write_gate_line

    structured: dict = {
        "configured": [
            {
                "name": "default",
                "url": url,
                "is_default": True,
                "credentials": "per-user",
            }
        ],
        "default": url,
        "write_gate": write_gate,
    }
    text = "\n".join(
        [
            f"Default instance: {url}",
            write_gate_line(write_gate),
            "",
            "Configured:",
            f"  default: {url} (default)",
            "",
            "This server uses OIDC per-user auth: it reaches only this "
            "endpoint, and project discovery is off.",
        ]
    )
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=structured,
    )


async def _handle_list_instances(
    client: TracClient | None, args: dict
) -> types.CallToolResult:
    """Handle list_instances tool -- describe configured + discovered instances."""
    # Imported here: write_gate imports this module at load time.
    from .write_gate import gate_enabled, write_gate_line

    registry = _registry_ref

    # OIDC per-user auth: the registry and its default config hold the shared
    # service account, if one is configured at all, and no caller may act as
    # it. The caller's bearer token cannot stand in for the scrape's Basic
    # credentials either, so there is no discovery, only the one endpoint.
    if client is not None and client.config.bearer_token:
        return _single_endpoint_result(
            client.config.trac_url, gate_enabled(client)
        )

    # Everything below needs the registry: no registry, nothing to list.
    if registry is None:
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text="Error (server_error): Instance registry not "
                    "initialized.",
                )
            ],
            is_error=True,
        )

    # Ticket #153: the write gate's kill switch is a per-daemon setting
    # every routed instance inherits (ticket #117), and nothing else a
    # session can reach reports it -- the env file is root 600. The rule:
    # the client this call runs with, else the registry. The client's
    # config is the one every write of the call goes through (under OIDC
    # per-user auth that is the caller's own client, built by
    # OidcClientCache from the startup config). A caller scoped away from
    # the default instance reaches this handler with no client at all; it
    # gets the registry's value, read from the same startup config.
    write_gate = (
        gate_enabled(client)
        if client is not None
        else registry.write_gate
    )

    discover = args.get("discover", True)
    try:
        identity = caller_identity()
    except IdentityRequiredError as e:
        # Trac /trac_mcp_server #268: never list or scrape as the
        # default account for an unauthenticated request.
        return build_error_response(
            "permission_denied", str(e), IDENTITY_REQUIRED_ACTION
        )
    configured = registry.describe()

    # Ticket #110: a scoped caller sees only what it may reach, and the
    # output never names an instance outside that scope. `None` = no scope.
    allowed = registry.allowed_urls(identity)
    if allowed is not None:
        configured = [
            e for e in configured if e["url"].rstrip("/") in allowed
        ]

    # Gap 5 (ticket #102 review): the discovery scrape below authenticates
    # as the caller's own identity, not whichever identity happened to
    # start this process -- describe() itself stays identity-agnostic
    # (it never includes credentials, only URLs and names).
    try:
        default_config = registry.resolve(None, identity)
    except InstanceNotAllowedError:
        # The default instance is outside this caller's scope. Report it
        # as unavailable rather than failing the whole listing, and skip
        # discovery: it needs the default host and the caller's creds.
        default_config = None

    structured: dict = {
        "configured": configured,
        "default": default_config.trac_url if default_config else None,
        "write_gate": write_gate,
    }
    if allowed is not None:
        structured["allowed"] = sorted(allowed)

    lines = [
        f"Default instance: {default_config.trac_url}"
        if default_config
        else "Default instance: unavailable to this caller",
        write_gate_line(write_gate),
    ]
    if allowed is not None:
        lines.extend(["", "Allowed:"])
        lines.extend(f"  {url}" for url in sorted(allowed))
    lines.extend(["", "Configured:"])
    for entry in configured:
        marker = " (default)" if entry["is_default"] else ""
        lines.append(f"  {entry['name']}: {entry['url']}{marker}")

    if discover and default_config is not None:
        host_root = _host_root(default_config.trac_url)
        # Trac /trac_mcp_server #274: fetched with the caller's own client
        # (its credentials and TLS settings, the same resolved config as
        # above), off the event loop, bounded. Best effort, so the read
        # timeout is short and not the RPC one.
        scrape_client = registry.get_client(None, identity=identity)

        def scrape() -> list[dict]:
            # Read inside the worker: a client's sessions are
            # thread-local, so the loop thread's one session must not be
            # shared by every concurrent call's worker.
            session = scrape_client.session
            if isinstance(session, ScopedSession) and (
                session.scope is not None
            ):
                # The host root is outside a scoped caller's allowlist,
                # so its session refuses it. The index is the host's own
                # page, on the origin the caller's credentials already
                # go to: fetch it with a session for the same origin and
                # no scope (so credentials still stay on that origin,
                # redirects included), and let the `allowed` filter below
                # keep only what the caller may reach.
                unscoped = _unscoped_copy(session)
                try:
                    return scrape_project_index(
                        host_root, unscoped, _SCRAPE_TIMEOUT
                    )
                finally:
                    unscoped.close()
            return scrape_project_index(
                host_root, session, _SCRAPE_TIMEOUT
            )

        discovered = await run_local(scrape)
        if allowed is not None:
            discovered = [
                e for e in discovered if e["url"].rstrip("/") in allowed
            ]
        if discovered:
            configured_urls = {
                entry["url"].rstrip("/") for entry in configured
            }
            for entry in discovered:
                entry["configured"] = (
                    entry["url"].rstrip("/") in configured_urls
                )
            structured["discovered"] = discovered

            lines.append("")
            lines.append("Discovered on host:")
            for entry in discovered:
                flag = " [configured]" if entry["configured"] else ""
                lines.append(
                    f"  {entry['path']}: {entry['title']}{flag}"
                )

    return types.CallToolResult(
        content=[types.TextContent(type="text", text="\n".join(lines))],
        structured_content=structured,
    )


INSTANCE_SPECS: list[ToolSpec] = [
    ToolSpec(
        tool=INSTANCE_TOOLS[0],
        permissions=frozenset(),
        handler=_handle_list_instances,
    ),
]
