"""Shared config-bootstrap helper. Returns (Config, sources) with no side
effects on stderr/stdout. Callers own their own logging and error translation.

This module contains the single public function ``bootstrap_config()`` which
encapsulates the six-step configuration-loading sequence previously inlined in
``mcp/lifespan.py``. Both the MCP server lifespan and the ``trac-convert`` CLI
call this helper to resolve the layered config precedence without duplicating
logic.
"""

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import dotenv.main
from dotenv import load_dotenv

from .config import (
    Config,
    get_bool_env,
    load_config,
    validate_server_config,
)
from .config_loader import (
    discover_config_files,
    load_hierarchical_config,
)
from .config_schema import BOOL_FALSE as _BOOL_FALSE
from .config_schema import BOOL_TRUE as _BOOL_TRUE
from .config_schema import (
    ServerConfig,
    build_config,
    parse_strict_bool,
)
from .instances import load_identities
from .link_rewrites import LinkRewrites, validate_link_rewrites
from .logger import LOG_LEVEL_ALIASES, LOG_LEVEL_NAMES

logger = logging.getLogger(__name__)


def _dotenv_disabled() -> bool:
    """``PYTHON_DOTENV_DISABLED``, read as python-dotenv reads it."""
    check = getattr(dotenv.main, "_load_dotenv_disabled", None)
    if check is not None:
        return bool(check())
    value = os.environ.get("PYTHON_DOTENV_DISABLED")
    return value is not None and value.casefold() in {
        "1",
        "true",
        "t",
        "yes",
        "y",
    }


def _find_dotenv_bounded(start: Path) -> Path | None:
    """The nearest ``.env`` from ``start`` upward, checking each directory
    and then stopping after the first one that holds a ``.git`` (a
    directory, or the file of a linked worktree) or is the home directory
    (resolved; skipped if it cannot be). Above either, a file belongs to
    another project or to a parent tree nobody chose (``/tmp``, say), the
    way ``find_mcp_json`` bounds its search (Trac /trac_mcp_server #278).

    On POSIX a ``.env`` that another user owns, or that group or others
    can write, is not loaded: a warning names it and the search stops, so
    a planted file is neither read nor stepped over for one further up.
    """
    try:
        home_dir: Path | None = Path.home().resolve()
    except (RuntimeError, OSError):
        home_dir = None
    for directory in [start, *start.parents]:
        candidate = directory / ".env"
        if candidate.is_file():
            if os.name == "posix":
                st = candidate.stat()
                reason = None
                if st.st_uid != os.getuid():
                    reason = "it is not owned by the current user"
                elif st.st_mode & 0o022:
                    reason = "it is writable by group or others"
                if reason is not None:
                    logger.warning("Ignoring %s: %s", candidate, reason)
                    return None
            return candidate
        if os.path.lexists(directory / ".git"):
            return None
        if home_dir is not None:
            try:
                if directory.resolve() == home_dir:
                    return None
            except (RuntimeError, OSError):
                pass
    return None


def _load_dotenv_from_cwd() -> None:
    """Load the nearest ``.env``, searched from the working directory up
    to the first ``.git`` or the home directory (``_find_dotenv_bounded``).

    A bare ``load_dotenv()`` calls ``find_dotenv()`` with ``usecwd=False``,
    which walks up from the *calling module's* directory instead: an
    editable install then read the checkout's ``.env`` wherever it was
    started, and a site-packages install never found a project's
    (Trac /trac_mcp_server #276). ``find_dotenv(usecwd=True)`` would fix
    the start but walks to ``/``, so it would load a ``.env`` planted in
    a shared parent. ``PYTHON_DOTENV_DISABLED`` is honoured here, before
    the working directory is touched: this walk does not go through
    ``dotenv.main.find_dotenv``, which the offline test run patches as
    its fallback switch.
    """
    if _dotenv_disabled():
        return
    path = _find_dotenv_bounded(Path(os.getcwd()))
    if path is not None:
        load_dotenv(path)


def bootstrap_config(
    cli_overrides: dict[str, Any] | None = None,
    *,
    oidc_rpc_url_from_yaml: bool = False,
) -> tuple[Config, list[str]]:
    """Load configuration with CLI > env > YAML > defaults precedence.

    Performs the six-step bootstrap sequence:

    1. ``_load_dotenv_from_cwd()`` — loads the nearest ``.env`` (searched
       from the working directory up to the first ``.git`` or home) so env vars are available
       before any reads (idempotent; safe to call multiple times).
    2. ``discover_config_files()`` — finds YAML config files in precedence
       order; if any exist, loads and merges them via
       ``load_hierarchical_config()`` / ``build_config()``, then extracts
       non-None trac-section values as ``yaml_fallbacks``.
    3. ``load_config(...)`` — resolves final values with precedence:
       CLI > env var / .env > YAML fallbacks > built-in defaults.
    4. Builds a ``sources`` list describing which layers contributed.

    Accepted ``cli_overrides`` keys:
        - ``url`` (str | None): Trac URL override.
        - ``username`` (str | None): Trac username override.
        - ``password`` (str | None): Trac password override.
        - ``insecure`` (bool): Skip SSL verification (default: False).
        - ``debug`` (bool): Enable debug logging (default: False).

    Args:
        cli_overrides: Optional dict with CLI-sourced values. Keys missing
            from the dict fall through to env vars / YAML / defaults.
            Pass ``None`` or ``{}`` when no CLI overrides are present;
            both are treated identically (no "CLI arguments" source label).
        oidc_rpc_url_from_yaml: Set by the server's startup path only
            (``mcp/lifespan.py``). The OIDC RPC URL that relaxes the
            username/password requirement is then resolved as
            ``bootstrap_server_config()`` resolves it: the
            ``TRAC_MCP_OIDC_RPC_URL`` env var, else YAML
            ``server.oidc_rpc_url`` (Trac /trac_mcp_server #269). The
            default is for the CLI (``cli/convert.py``), which has no OIDC
            path: only the env var counts, as it always did, so a
            YAML-only ``server.oidc_rpc_url`` leaves its credential
            requirement in force.

    Returns:
        A two-tuple ``(config, sources)`` where:
        - ``config``: A validated :class:`~trac_mcp_server.config.Config`
          instance ready for use with :class:`TracClient`.
        - ``sources``: A list of human-readable source labels in the order
          they contributed (e.g. ``["config file: /path/to/config.yaml",
          "CLI arguments", "environment variables"]``).

    Raises:
        ValueError: If required fields (``url``, ``username``, ``password``)
            are missing after checking all sources. Callers must translate:
            ``StartupError`` (after printing the message to stderr) for
            the MCP server lifespan, ``EXIT_TRAC`` (exit code 4) for the
            CLI. Do NOT catch this error here.
    """
    # Step 1: Load .env early so ${VAR} interpolation in YAML can use them
    _load_dotenv_from_cwd()

    # Step 2: Load YAML config if present, extract trac section as fallbacks
    yaml_fallbacks: dict[str, Any] | None = None
    yaml_oidc_rpc_url: str | None = None
    sources: list[str] = []
    config_files = discover_config_files()

    if config_files:
        raw = load_hierarchical_config()
        unified = build_config(raw)
        yaml_fallbacks = {
            k: v
            for k, v in unified.trac.model_dump().items()
            if v is not None
        }
        # Ticket #213: the export section is not a trac setting, but
        # load_config takes every YAML fallback through this one dict.
        if unified.export.link_rewrites:
            yaml_fallbacks["link_rewrites"] = list(
                unified.export.link_rewrites
            )
        yaml_oidc_rpc_url = unified.server.oidc_rpc_url
        sources.append(f"config file: {config_files[0]}")

    # Step 3: Single call to load_config with all sources merged
    overrides = cli_overrides or {}
    # Only the server path passes the resolved value (see the argument's
    # docstring); otherwise load_config reads the env var itself.
    oidc_kwargs: dict[str, Any] = {}
    if oidc_rpc_url_from_yaml:
        oidc_kwargs["oidc_rpc_url"] = (
            os.getenv("TRAC_MCP_OIDC_RPC_URL") or yaml_oidc_rpc_url
        )
    config = load_config(
        url=overrides.get("url"),
        username=overrides.get("username"),
        password=overrides.get("password"),
        insecure=overrides.get("insecure", False),
        debug=overrides.get("debug", False),
        yaml_fallbacks=yaml_fallbacks,
        **oidc_kwargs,
    )

    # Step 4-6: Build source labels
    if overrides:
        sources.append("CLI arguments")
    sources.append("environment variables")

    return config, sources


def load_local_link_rewrites() -> LinkRewrites | None:
    """Read ``export.link_rewrites`` -- and nothing else -- from the
    workstation's config files (Trac /trac_mcp_server #213).

    For ``trac-mcp wiki-pull``, which has no other use for a config file:
    it finds the files the way every other command does
    (``discover_config_files``), merges them (``load_hierarchical_config``)
    and validates only the ``export`` section, so an unrelated broken
    section never stops a pull. ``.env`` is loaded first, as
    ``bootstrap_config`` does, so a ``${VAR}`` in a rule resolves the
    same here as for the daemon and ``trac-convert``. The
    ``TRAC_MCP_LINK_REWRITES`` variable is not read: only the file's key
    is.

    Returns:
        The rules, or ``None`` when no config file has the key (so the
        caller sends no map and the daemon's applies). A present empty
        list gives ``()``: no rewriting.

    Raises:
        ValueError: a config file cannot be read or parsed, its
            ``export`` section is not a mapping, or a rule is invalid.
    """
    _load_dotenv_from_cwd()
    try:
        raw = load_hierarchical_config()
    except Exception as e:
        # A YAML error spans several lines; the CLI reports one.
        detail = " ".join(str(e).split())
        raise ValueError(
            f"cannot read the config file: {detail}"
        ) from e
    export = raw.get("export")
    if export is None:
        return None
    if not isinstance(export, dict):
        raise ValueError(
            "the config file's 'export' section must be a mapping, "
            f"not {type(export).__name__}"
        )
    if export.get("link_rewrites") is None:
        return None
    try:
        return validate_link_rewrites(
            export["link_rewrites"], "export.link_rewrites"
        )
    except ValueError as e:
        raise ValueError(f"invalid config file: {e}") from e


def bootstrap_server_config(
    cli_overrides: dict[str, Any] | None = None,
) -> ServerConfig:
    """Load MCP server (transport) configuration.

    Mirrors ``bootstrap_config()``'s bootstrap sequence -- ``.env``, then
    the YAML ``server:`` section as fallbacks -- but resolves the process
    settings that govern *how the server is exposed* (transport, bind
    address, auth) rather than how it talks to Trac. Precedence per field:
    CLI > env var (``TRAC_MCP_*``) > YAML ``server:`` section > default.

    Accepted ``cli_overrides`` keys: ``transport``, ``host``, ``port``,
    ``path``, ``allow_unauthenticated``, ``read_only``, ``file_access``.
    ``auth_token`` is intentionally not accepted here -- it must come from
    ``TRAC_MCP_AUTH_TOKEN`` or the YAML ``server:`` section, never a CLI
    flag, so it never appears in the process list. ``identities`` (ticket
    #102) is likewise never a CLI override, and unlike ``auth_token`` it is
    not a YAML setting either -- it always comes from
    ``instances.load_identities()``, which reads the file named by
    ``TRAC_IDENTITIES``.

    ``TRAC_MCP_READ_ONLY`` (or ``--read-only``) restricts the tool list to
    the tools marked ``Tool.annotations.readOnlyHint``, on every transport.
    Its value is true/false, 1/0, yes/no or on/off; anything else raises
    ``ValueError``, an empty value counts as unset.

    ``TRAC_MCP_MODERN_PROTOCOL`` (or YAML ``server.modern_protocol``)
    allows protocol 2026-07-28; off by default, parsed like
    ``TRAC_MCP_READ_ONLY``.

    ``TRAC_MCP_DISABLED_TOOLS`` (comma-separated tool names, or YAML
    ``server.disabled_tools``) drops individual tools from the tool list,
    e.g. ``ticket_comment_history`` when the Trac server lacks the plugin
    it needs. A set value replaces the YAML list; an empty one counts as
    unset.

    ``TRAC_MCP_RESTART_HOLDS_DIR`` and ``TRAC_MCP_RESTART_NOTICE_FILE``
    (or YAML ``server.restart_holds_dir``/``restart_notice_file``) name
    absolute paths; an empty or blank value counts as unset. The notice
    file may not lie inside the holds directory, and the holds directory
    is refused together with OIDC per-user auth.

    ``TRAC_MCP_ALLOWED_HOSTS``/``TRAC_MCP_ALLOWED_ORIGINS`` (comma-separated,
    e.g. ``trac-mcp:8080,trac-mcp:*``) set the DNS-rebinding-protection
    allow-list that is accepted besides loopback and the configured bind
    address -- needed whenever a client reaches this server by a name other
    than what it's bound to, such as a docker-compose service name. A set
    value replaces the YAML ``allowed_hosts``/``allowed_origins`` list; an
    empty value counts as unset, like every other ``TRAC_MCP_*`` string.

    Args:
        cli_overrides: Optional dict with CLI-sourced values.

    Returns:
        A validated :class:`~trac_mcp_server.config_schema.ServerConfig`.

    Raises:
        ValueError: If a numeric override is out of range, ``transport``
            is neither ``stdio`` nor ``http``, ``file_access`` is neither
            ``local`` nor ``off``, a restart path is refused, or an
            unauthenticated http transport would bind a non-loopback
            host.
    """
    _load_dotenv_from_cwd()

    yaml_server: dict[str, Any] = {}
    config_files = discover_config_files()
    if config_files:
        raw = load_hierarchical_config()
        unified = build_config(raw)
        yaml_server = {
            k: v
            for k, v in unified.server.model_dump().items()
            if v is not None
        }

    overrides = cli_overrides or {}

    transport = (
        overrides.get("transport")
        or os.getenv("TRAC_MCP_TRANSPORT")
        or yaml_server.get("transport", "stdio")
    )
    if transport not in ("stdio", "http"):
        raise ValueError(
            f"Invalid transport '{transport}': must be 'stdio' or 'http'"
        )

    host = (
        overrides.get("host")
        or os.getenv("TRAC_MCP_HOST")
        or yaml_server.get("host", "127.0.0.1")
    )
    path = (
        overrides.get("path")
        or os.getenv("TRAC_MCP_PATH")
        or yaml_server.get("path", "/mcp")
    )

    port_override = overrides.get("port")
    port_raw = (
        port_override
        if port_override is not None
        else os.getenv("TRAC_MCP_PORT")
    )
    # An empty or blank TRAC_MCP_PORT counts as unset, so
    # ``${TRAC_MCP_PORT:-}`` in a compose file keeps the YAML port.
    # (The CLI override is an int or None and never blank.)
    if isinstance(port_raw, str) and not port_raw.strip():
        port_raw = None
    if port_raw is not None:
        try:
            port = int(port_raw)
        except ValueError:
            raise ValueError(
                f"Invalid port '{port_raw}': must be a number between 1 and 65535"
            ) from None
        if not (1 <= port <= 65535):
            raise ValueError(
                f"Invalid port '{port_raw}': must be a number between 1 and 65535"
            )
    else:
        port = int(yaml_server.get("port", 8080))

    auth_token = os.getenv("TRAC_MCP_AUTH_TOKEN") or yaml_server.get(
        "auth_token"
    )

    oidc_rpc_url = os.getenv(
        "TRAC_MCP_OIDC_RPC_URL"
    ) or yaml_server.get("oidc_rpc_url")

    insecure_env = os.getenv("TRAC_MCP_OIDC_ALLOW_INSECURE_HTTP")
    oidc_allow_insecure_http = (
        insecure_env.strip().lower() in ("true", "1", "yes", "on")
        if insecure_env is not None
        else bool(yaml_server.get("oidc_allow_insecure_http", False))
    )

    allow_unauthenticated = bool(
        overrides.get("allow_unauthenticated", False)
    ) or bool(yaml_server.get("allow_unauthenticated", False))

    # Strict, because a misread value would expose every write tool: an
    # unrecognised value is refused rather than taken as "false", and an
    # empty one counts as unset, so ``${TRAC_MCP_READ_ONLY:-}`` in a
    # compose file keeps the YAML setting.
    read_only_env = os.getenv("TRAC_MCP_READ_ONLY", "").strip().lower()
    if read_only_env and read_only_env not in _BOOL_TRUE | _BOOL_FALSE:
        raise ValueError(
            f"Invalid TRAC_MCP_READ_ONLY: {os.getenv('TRAC_MCP_READ_ONLY')!r}"
            " (expected true/false, 1/0, yes/no or on/off)"
        )
    if overrides.get("read_only"):
        read_only = True
    elif read_only_env:
        read_only = read_only_env in _BOOL_TRUE
    else:
        read_only = bool(yaml_server.get("read_only", False))

    modern_env = parse_strict_bool(
        "TRAC_MCP_MODERN_PROTOCOL",
        os.getenv("TRAC_MCP_MODERN_PROTOCOL", ""),
    )
    modern_protocol = (
        yaml_server.get("modern_protocol", False)
        if modern_env is None
        else modern_env
    )

    def _parse_csv_env(key: str) -> list[str] | None:
        """Comma-separated env var -> list, or None if unset or blank.

        Blank entries (from a trailing comma or stray whitespace) are
        dropped rather than turning into an empty-string entry that
        could never match a tool name or a Host/Origin header. A value
        with no entry at all counts as unset, so ``${VAR:-}`` in a
        compose file keeps the YAML list.
        """
        items = [item.strip() for item in os.getenv(key, "").split(",")]
        return [item for item in items if item] or None

    disabled_tools = _parse_csv_env("TRAC_MCP_DISABLED_TOOLS")
    if disabled_tools is None:
        # YAML names are normalised like env entries, so " ticket_delete"
        # still matches the tool.
        disabled_tools = [
            str(name).strip()
            for name in yaml_server.get("disabled_tools", [])
            if str(name).strip()
        ]

    allowed_hosts_env = _parse_csv_env("TRAC_MCP_ALLOWED_HOSTS")
    allowed_hosts = (
        allowed_hosts_env
        if allowed_hosts_env is not None
        else list(yaml_server.get("allowed_hosts", []))
    )

    allowed_origins_env = _parse_csv_env("TRAC_MCP_ALLOWED_ORIGINS")
    allowed_origins = (
        allowed_origins_env
        if allowed_origins_env is not None
        else list(yaml_server.get("allowed_origins", []))
    )

    # Ticket #111: an http server does not share its caller's filesystem,
    # so a path argument names a file on the wrong machine -- and, unless
    # something confines it, any file this process can read or write.
    # Default it off there; stdio runs on the caller's own machine.
    file_access = (
        overrides.get("file_access")
        or os.getenv("TRAC_MCP_FILE_ACCESS")
        or yaml_server.get("file_access")
        or ("local" if transport == "stdio" else "off")
    )
    if file_access not in ("local", "off"):
        raise ValueError(
            f"Invalid file_access '{file_access}': must be 'local' or 'off'"
        )

    # Empty or blank counts as unset (``${VAR:-}`` in a compose file);
    # a value from either source must be positive.
    inline_raw = os.getenv("TRAC_MCP_MAX_INLINE_BYTES")
    if inline_raw is not None and inline_raw.strip():
        try:
            max_inline_bytes = int(inline_raw)
        except ValueError:
            raise ValueError(
                f"Invalid TRAC_MCP_MAX_INLINE_BYTES '{inline_raw}': "
                "must be a positive number of bytes"
            ) from None
        inline_name, inline_shown = (
            "TRAC_MCP_MAX_INLINE_BYTES",
            inline_raw,
        )
    else:
        max_inline_bytes = int(
            yaml_server.get("max_inline_bytes", 5 * 1024 * 1024)
        )
        inline_name, inline_shown = (
            "max_inline_bytes",
            str(max_inline_bytes),
        )
    if max_inline_bytes <= 0:
        raise ValueError(
            f"Invalid {inline_name} '{inline_shown}': "
            "must be a positive number of bytes"
        )

    # Ticket #102: loaded once here, env-var only (see docstring) -- never
    # merged with yaml_server, so an identities file can't be declared in
    # config.yaml only to be silently ignored at runtime.
    identities = load_identities()

    restart_holds_dir, restart_notice_file = _restart_paths(yaml_server)
    if restart_holds_dir and transport == "http" and oidc_rpc_url:
        raise ValueError(
            "restart_holds_dir cannot be used with oidc_rpc_url: the "
            "hold tools make no Trac call, so the caller's token would "
            "not have been checked by anyone"
        )

    server_config = ServerConfig(
        transport=transport,
        host=host,
        port=port,
        path=path,
        auth_token=auth_token,
        oidc_rpc_url=oidc_rpc_url,
        oidc_allow_insecure_http=oidc_allow_insecure_http,
        allow_unauthenticated=allow_unauthenticated,
        read_only=read_only,
        modern_protocol=modern_protocol,
        disabled_tools=disabled_tools,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
        file_access=file_access,
        max_inline_bytes=max_inline_bytes,
        identities=identities,
        restart_holds_dir=restart_holds_dir,
        restart_notice_file=restart_notice_file,
    )

    validate_server_config(server_config)

    return server_config


def _restart_paths(
    yaml_server: dict[str, Any],
) -> tuple[str | None, str | None]:
    """``(restart_holds_dir, restart_notice_file)``, env over YAML, each
    absolute or None (Trac /trac_mcp_server #367)."""
    paths: list[str | None] = []
    for name in ("restart_holds_dir", "restart_notice_file"):
        value = (
            os.getenv(f"TRAC_MCP_{name.upper()}", "").strip()
            or str(yaml_server.get(name) or "").strip()
        )
        if value and not os.path.isabs(value):
            raise ValueError(
                f"Invalid {name} '{value}': must be an absolute path"
            )
        paths.append(value or None)
    holds, notice = paths
    if holds and notice:
        # As written and with links resolved.
        for resolve in (os.path.normpath, os.path.realpath):
            directory = resolve(holds)
            if (
                os.path.commonpath([directory, resolve(notice)])
                == directory
            ):
                raise ValueError(
                    f"Invalid restart_notice_file '{notice}': it must "
                    "not be inside restart_holds_dir, which this server "
                    "writes"
                )
    return holds, notice


@dataclass(frozen=True)
class LoggingSettings:
    """What ``resolve_logging_settings`` found, ready for ``setup_logging``.

    ``level`` and ``log_file`` are None when no source sets them, which
    means "the mode default" (WARNING and the per-user state file for
    stdio). ``log_file`` may be ``""``, meaning "no file".
    """

    debug: bool
    level: str | None
    log_file: str | None


def resolve_logging_settings(
    log_file_override: str | None,
) -> LoggingSettings:
    """Resolve the logging settings the server hands to ``setup_logging``
    (Trac /trac_mcp_server #277).

    Environment beats the config file, so the level is the first of:

    1. ``TRAC_DEBUG`` true (read as ``load_config`` reads it): DEBUG.
    2. The ``LOG_LEVEL`` env var, if set and not blank.
    3. YAML ``trac.debug`` true: DEBUG. An explicit ``TRAC_DEBUG=false``
       turns this off, and by itself picks no level.
    4. YAML ``logging.level``, if the file sets it to a non-blank value.
    5. None: the mode default (WARNING for stdio, INFO for http).

    ``debug`` is True for 1 and 3. ``level`` is the name from 2 or 4
    (``WARN`` and ``FATAL`` become WARNING and CRITICAL), reported even
    when ``debug`` is True, where ``setup_logging`` lets DEBUG win. The
    ``logging`` mapping is read raw, not through ``LoggingConfig``, so
    that model's ``INFO`` default does not count as the file setting a
    level and override stdio's WARNING default.

    - ``log_file``: ``log_file_override`` (``--log-file``) if not None,
      else the ``LOG_FILE`` env var if set (even empty), else YAML
      ``logging.file`` if the file sets it, else None. ``~`` is expanded
      in whichever is taken; a relative path stays relative to the
      working directory. An empty or blank value means no file;
      ``setup_logging`` applies that.

    Call it after ``bootstrap_server_config``, which loads the ``.env``
    first; this loads it too (idempotent), so it also works alone.

    Raises:
        ValueError: ``LOG_LEVEL`` or YAML ``logging.level`` is not one of
            DEBUG, INFO, WARNING, WARN, ERROR, CRITICAL, FATAL; the
            message names the source.
    """
    _load_dotenv_from_cwd()

    yaml_debug = False
    yaml_logging: dict[str, Any] = {}
    if discover_config_files():
        raw = load_hierarchical_config()
        yaml_debug = build_config(raw).trac.debug
        section = raw.get("logging")
        if isinstance(section, dict):
            yaml_logging = section

    env_debug = get_bool_env("TRAC_DEBUG")
    env_level = os.environ.get("LOG_LEVEL")
    yaml_level = yaml_logging.get("level")

    level: str | None = None
    if env_level is not None and env_level.strip():
        level = _check_level("LOG_LEVEL", env_level)
    elif yaml_level is not None and str(yaml_level).strip():
        level = _check_level("logging.level", str(yaml_level))

    if env_debug is not None:
        # An explicit env value decides; false also disables YAML debug.
        debug = env_debug
    elif env_level is not None and env_level.strip():
        # LOG_LEVEL is the environment naming a level; it beats YAML debug.
        debug = False
    else:
        debug = bool(yaml_debug)

    if log_file_override is not None:
        log_file: str | None = log_file_override
    elif "LOG_FILE" in os.environ:
        log_file = os.environ["LOG_FILE"]
    elif yaml_logging.get("file") is not None:
        log_file = str(yaml_logging["file"])
    else:
        log_file = None
    if log_file:
        log_file = os.path.expanduser(log_file)

    return LoggingSettings(debug=debug, level=level, log_file=log_file)


def _check_level(source: str, value: str) -> str:
    name = value.strip().upper()
    if name not in LOG_LEVEL_NAMES:
        raise ValueError(
            f"Invalid log level {value!r} from {source}: must be one of "
            + ", ".join(LOG_LEVEL_NAMES)
        )
    return LOG_LEVEL_ALIASES.get(name, name)
