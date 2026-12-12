"""Unified configuration schema for trac_mcp_server.

Defines Pydantic models for the unified config structure with dedicated
sections for Trac connection and logging. Includes adapter function for
backward compatibility with existing Config dataclass.

Usage:
    from trac_mcp_server.config_schema import (
        UnifiedConfig, build_config, to_legacy_config,
    )

    raw = load_hierarchical_config()
    unified = build_config(raw)
    legacy = to_legacy_config(unified, cli_overrides={"url": "https://..."})
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, field_validator

from .link_rewrites import as_entries, validate_link_rewrites

if TYPE_CHECKING:
    from .config import Config

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Section models
# ---------------------------------------------------------------------------


class TracConfig(BaseModel):
    """Trac server connection settings.

    All fields are optional to support zero-config: env vars and CLI args
    can supply them at runtime instead.
    """

    url: str | None = Field(default=None, description="Trac server URL")
    username: str | None = Field(
        default=None, description="Trac username"
    )
    password: str | None = Field(
        default=None, description="Trac password"
    )
    insecure: bool = Field(
        default=False,
        description="Disable SSL verification (development only)",
    )
    debug: bool = Field(default=False, description="Enable debug mode")
    max_parallel_requests: int = Field(
        default=5,
        ge=1,
        le=100,
        description="Maximum concurrent requests to Trac instance (1-100)",
    )
    max_batch_size: int = Field(
        default=500,
        ge=1,
        le=10000,
        description="Maximum items per batch operation (1-10000)",
    )
    rpc_timeout: int = Field(
        default=60,
        ge=5,
        le=300,
        description="Read timeout in seconds for XML-RPC requests (5-300)",
    )
    write_gate: bool = Field(
        default=True,
        description=(
            "Run the link checks on every write and refuse a write "
            "carrying a broken link (ticket #64). Emergency off switch "
            "for the shared daemon; leave on."
        ),
    )

    model_config = {"frozen": True}


def require_credentials_pair(
    name: str, username: str | None, password: str | None, where: str
) -> None:
    """Refuse a declared instance that sets one credential without the other.

    Trac /trac_mcp_server #268: credentials are set as a pair. Both set, or
    neither (then the default's pair, or the caller's identity per #102,
    applies). One half is almost always an unset ``${VAR}`` (which
    interpolates to ``""``), and either half alone would be combined with
    the default account's other half and sent to that instance's host, so
    it is refused at load. Shared by the YAML ``instances:`` section and
    the ``TRAC_INSTANCES`` loader. Never put a password value in the
    message.

    Raises:
        ValueError: ``username`` is set and ``password`` is missing/empty,
            or ``password`` is set and ``username`` is missing/empty.
    """
    if username and not password:
        raise ValueError(
            f"Instance '{name}' in {where} sets a username but no "
            "password. An explicit username needs its own password: it "
            "is never paired with the default account's. A ${VAR} that "
            "is unset interpolates to empty and is the usual cause."
        )
    if password and not username:
        raise ValueError(
            f"Instance '{name}' in {where} sets a password but no "
            "username. An explicit password needs its own username: it "
            "is never paired with the default account's. A ${VAR} that "
            "is unset interpolates to empty and is the usual cause."
        )


class InstanceConfig(BaseModel):
    """A named additional Trac instance.

    An unset ``insecure`` inherits from the default ``trac`` section at
    resolution time (see ``instances.InstanceRegistry``). ``username`` and
    ``password`` are a pair: both set, or neither (then the default's
    pair, or the caller's identity, applies).
    """

    url: str = Field(
        description="Trac instance URL (absolute, or a path resolved against the default host)"
    )
    username: str | None = Field(
        default=None,
        description=(
            "Trac username. Set together with password, or leave both "
            "unset to use the default pair; one without the other is "
            "refused at load"
        ),
    )
    password: str | None = Field(
        default=None,
        description=(
            "Trac password. Set together with username, or leave both "
            "unset to use the default pair; one without the other is "
            "refused at load"
        ),
    )
    insecure: bool | None = Field(
        default=None,
        description="Disable SSL verification (inherits default if unset)",
    )

    model_config = {"frozen": True}


class ServerConfig(BaseModel):
    """MCP server process settings: transport, bind address, and auth.

    Distinct from ``TracConfig`` -- these govern how the server process
    itself is exposed to clients, not how it talks to Trac.
    """

    transport: Literal["stdio", "http"] = Field(
        default="stdio", description="MCP transport to serve"
    )
    host: str = Field(
        default="127.0.0.1",
        description="Bind host for the http transport",
    )
    port: int = Field(
        default=8080,
        ge=1,
        le=65535,
        description="Bind port for the http transport (1-65535)",
    )
    path: str = Field(
        default="/mcp",
        description="URL path the MCP endpoint is mounted at",
    )
    auth_token: str | None = Field(
        default=None,
        description=(
            "Static bearer token required for http transport requests. "
            "Mutually exclusive with oidc_rpc_url -- both are read off the "
            "same Authorization header for different purposes."
        ),
    )
    oidc_rpc_url: str | None = Field(
        default=None,
        description=(
            "Full XML-RPC URL of an OIDC-protected Trac endpoint (e.g. "
            "https://trac.example.com/trac-api/login/xmlrpc). When set, "
            "every http-transport request must carry its own "
            "'Authorization: Bearer <token>' header -- the caller's own "
            "OIDC access token, typically attached by an MCP client's own "
            "OAuth flow per server (e.g. LibreChat's oauth: config) -- "
            "forwarded verbatim to this URL. There is no fallback to a "
            "shared service-account identity: a request without a bearer "
            "token is rejected outright."
        ),
    )
    oidc_allow_insecure_http: bool = Field(
        default=False,
        description=(
            "Allow a plain http oidc_rpc_url on a non-loopback host, which "
            "sends every user's access token unencrypted. Without it, such "
            "a URL is refused at startup."
        ),
    )
    allow_unauthenticated: bool = Field(
        default=False,
        description="Allow binding a non-loopback host without an auth_token",
    )
    read_only: bool = Field(
        default=False,
        description=(
            "Expose only read-only tools (Tool.annotations.readOnlyHint), "
            "regardless of transport. A stricter, coarser alternative to "
            "--permissions-file's Trac-permission-based filtering -- "
            "combinable with it."
        ),
    )
    disabled_tools: list[str] = Field(
        default_factory=list,
        description=(
            "Tool names to leave out of the tool list entirely, e.g. tools "
            "that need a Trac plugin this server doesn't have. Combinable "
            "with read_only and --permissions-file."
        ),
    )
    allowed_hosts: list[str] = Field(
        default_factory=list,
        description="Extra Host header values to accept, beyond the loopback/host:port defaults",
    )
    allowed_origins: list[str] = Field(
        default_factory=list,
        description="Extra Origin header values to accept for DNS-rebinding protection",
    )
    file_access: Literal["local", "off"] | None = Field(
        default=None,
        description=(
            "Whether the path-taking tools (wiki_file_*, *_attachment_put/"
            "get) may read and write THIS process's filesystem (ticket "
            "#111). None resolves by transport at bootstrap: 'local' for "
            "stdio, where the server shares the caller's filesystem, "
            "'off' for http, where it does not."
        ),
    )
    max_inline_bytes: int = Field(
        default=5 * 1024 * 1024,
        ge=1,
        description=(
            "Largest payload a file tool returns inline (pulled page text "
            "or base64 attachment bytes) when no output path is given"
        ),
    )

    @field_validator("file_access", mode="before")
    @classmethod
    def _file_access_from_yaml_bool(cls, value: Any) -> Any:
        """YAML 1.1 reads an unquoted ``off``/``on`` as a boolean, so
        ``file_access: off`` arrives here as ``False``. Map it back rather
        than refusing to start on the documented spelling."""
        if value is False:
            return "off"
        if value is True:
            return "local"
        return value

    identities: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Bearer token -> instances.Identity, for per-caller Trac "
            "credential resolution (ticket #102). Values are typed as "
            "Any rather than instances.Identity to avoid a circular "
            "import (instances.py already imports from this module); "
            "load_identities() is the only producer and it always "
            "returns Identity instances. Loaded once at startup from "
            "TRAC_IDENTITIES, never from YAML or CLI -- see "
            "config_bootstrap.bootstrap_server_config()."
        ),
    )

    # The default error text echoes the offending input, which would print a
    # non-string auth_token (Trac /trac_mcp_server #282).
    model_config = {"frozen": True, "hide_input_in_errors": True}


class LoggingConfig(BaseModel):
    """Logging configuration.

    Attributes:
        level: Log level name (DEBUG, INFO, WARNING, ERROR, CRITICAL).
        file: Optional log file path.
    """

    level: str = Field(default="INFO", description="Log level")
    file: str | None = Field(default=None, description="Log file path")

    model_config = {"frozen": True}


class ExportConfig(BaseModel):
    """Settings of the HTML -> Markdown export (Trac /trac_mcp_server #213).

    Attributes:
        link_rewrites: ``{from, to}`` rules applied to every link target
            (``href``) of an exported page: a target starting with
            ``from`` has that prefix replaced by ``to``, the longest
            ``from`` first. Image sources are never rewritten, and an
            in-page anchor is written ``#frag`` and never mapped.
    """

    link_rewrites: list[dict[str, str]] = Field(
        default_factory=list,
        description=(
            "Link-rewrite rules for the Markdown export: a list of "
            "{from: <URL prefix>, to: <URL prefix>}"
        ),
    )

    @field_validator("link_rewrites", mode="before")
    @classmethod
    def _check_link_rewrites(cls, value: Any) -> Any:
        # The shared validator names the bad entry; it raises ValueError,
        # which pydantic reports as a ValidationError.
        if value is None:
            return []
        return as_entries(
            validate_link_rewrites(value, "export.link_rewrites")
        )

    model_config = {"frozen": True}


# ---------------------------------------------------------------------------
# Top-level unified config
# ---------------------------------------------------------------------------


class UnifiedConfig(BaseModel):
    """Top-level unified configuration.

    Aggregates all config sections. Every section has sensible defaults,
    so ``UnifiedConfig()`` (zero-config) is always valid.
    """

    trac: TracConfig = Field(default_factory=TracConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    instances: dict[str, InstanceConfig] = Field(default_factory=dict)
    export: ExportConfig = Field(default_factory=ExportConfig)

    @field_validator("instances")
    @classmethod
    def _check_instance_credentials(
        cls, value: dict[str, InstanceConfig]
    ) -> dict[str, InstanceConfig]:
        for name, inst in value.items():
            require_credentials_pair(
                name,
                inst.username,
                inst.password,
                "the 'instances' section",
            )
        return value

    # The default error text echoes the offending input, which here holds
    # every instance's password; hide it (Trac /trac_mcp_server #268).
    model_config = {"frozen": True, "hide_input_in_errors": True}


# ---------------------------------------------------------------------------
# Factory function
# ---------------------------------------------------------------------------


def build_config(raw_data: dict) -> UnifiedConfig:
    """Construct a ``UnifiedConfig`` from the raw dict returned by
    ``load_hierarchical_config()``.

    Handles missing sections gracefully — anything absent gets defaults.

    Args:
        raw_data: Merged configuration dictionary.

    Returns:
        Validated ``UnifiedConfig`` instance.
    """
    if not raw_data:
        return UnifiedConfig()

    return UnifiedConfig(**raw_data)


# ---------------------------------------------------------------------------
# Adapter: UnifiedConfig -> legacy Config dataclass
# ---------------------------------------------------------------------------


def to_legacy_config(
    unified: UnifiedConfig,
    cli_overrides: dict | None = None,
) -> Config:
    """Convert a ``UnifiedConfig`` into the existing ``Config`` dataclass,
    applying CLI overrides on top.

    The precedence applied here is:
        CLI override > unified config value > None

    CLI overrides dict keys: url, username, password, insecure, debug.

    Args:
        unified: The unified config produced by ``build_config()``.
        cli_overrides: Optional dict of CLI argument values.

    Returns:
        Legacy ``Config`` dataclass instance (NOT validated — caller
        should run ``validate_config()`` separately if needed).
    """
    # Import here to avoid circular imports (config.py imports config_schema)
    from .config import Config

    overrides = cli_overrides or {}

    return Config(
        trac_url=overrides.get("url") or unified.trac.url or "",
        username=overrides.get("username")
        or unified.trac.username
        or "",
        password=overrides.get("password")
        or unified.trac.password
        or "",
        insecure=overrides.get("insecure", False)
        or unified.trac.insecure,
        debug=overrides.get("debug", False) or unified.trac.debug,
        max_parallel_requests=unified.trac.max_parallel_requests,
        max_batch_size=unified.trac.max_batch_size,
        rpc_timeout=unified.trac.rpc_timeout,
    )
