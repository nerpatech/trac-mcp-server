"""trac-mcp: move files and ticket bodies between this machine and a
trac-mcp-server (tickets #111, #114).

The server's file tools cannot see the caller's filesystem once the server
runs somewhere else (the http transport), and with ``file_access: off``
they refuse paths outright. This CLI is the other half: it runs on the
caller's machine, reads and writes the local files itself, and calls the
same tools over streamable HTTP with their inline forms (``content`` /
``content_base64``). A program serializes the bytes, so nothing passes
through a model's transcript, and the call keeps everything the server
does on a write: the caller's identity, Markdown conversion, the
indentation guard and the link gate. Ticket comments, descriptions and
new tickets go the same way (``ticket-comment``, ``ticket-describe``,
``ticket-create``, ``ticket-pull``), the body sent verbatim as TracWiki.

Where to connect, in order:

1. ``--url`` (token from ``--token-env``, default ``TRAC_MCP_AUTH_TOKEN``);
2. the ``trac-http`` entry (or ``--server NAME``) of the nearest
   ``.mcp.json`` from the working directory up -- its ``url`` and its
   ``Authorization`` header, with ``${VAR}`` / ``${VAR:-default}``
   expanded from the environment, exactly as Claude Code would -- but
   only from an ``.mcp.json`` listed in the trust file below (Trac
   /trac_mcp_server #306); a literal value needs no trust. The
   search stops at the project root (the first directory with a ``.git``)
   or at the home directory; the file must be yours and not writable by
   group or others, and the CLI says which file it used. An entry
   with a ``headersHelper`` command (Claude Code's dynamic headers) has
   it run through a shell in the ``.mcp.json``'s directory, with
   ``CLAUDE_CODE_MCP_SERVER_NAME`` and ``CLAUDE_CODE_MCP_SERVER_URL`` set;
   it prints a JSON object of headers, and an ``Authorization`` it
   returns overrides the entry's static one (``--token-env`` skips the
   helper and overrides both). A command is run only from an ``.mcp.json``
   listed in ``~/.config/trac-mcp/trusted-helpers`` (Trac
   /trac_mcp_server #278), the same file that gates expansion;
3. ``TRAC_MCP_URL`` and ``TRAC_MCP_AUTH_TOKEN`` from the environment.

``--dry-run`` (ticket-comment, ticket-describe, ticket-comment-edit,
ticket-create, wiki-push; Trac /trac_mcp_server #256) runs the server's
link check and stops before writing. Exit 0: the check passed. 1: it
refused (printed as a refusal is). 6: it did not run -- the daemon's gate
is off or failed, or the daemon predates ``dry_run`` -- so the text is
unchecked, not clean. 3: the connection failed (a dry run stores nothing,
so never 5).

Using the project's own ``.mcp.json`` means a session's CLI calls run as
the same Trac identity as its MCP calls (e.g. ``auto_pm`` vs
``agent_rpc``), with no per-project setup.
"""

import argparse
import asyncio
import base64
import contextlib
import contextvars
import json
import logging
import os
import re
import signal
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..converters.flavors import DEFAULT_FLAVOR, FLAVORS
from ..converters.front_matter import exported_from
from ..core.client import MAX_COMMENT_CHARS, TracClient
from ..file_handler import decode_bytes, detect_file_format
from ..link_rewrites import link_map_arg
from ..version import cli_version
from . import assets as export_assets

EXIT_OK = 0
EXIT_TOOL_ERROR = 1  # the server answered with an error result
EXIT_USAGE_ERROR = 2  # argparse, or a local file problem
EXIT_CONNECT_ERROR = (
    3  # no endpoint, missing token, or transport failure
)
# The write was stored, but the CLI could not finish reporting it: a
# ticket-comment whose number could not be read back, or a wiki-push
# whose new page version could not be read back (Trac /trac_mcp_server
# #140). Distinct from EXIT_TOOL_ERROR, which means nothing was stored:
# a caller that retries on 1 must not retry on 4, or it writes twice.
# Also a ticket-create whose create timed out although the ticket was
# created (``timeout_ticket_created``, #334).
EXIT_STORED_INCOMPLETE = 4
# A write's request was sent and the run then failed without a CliError
# of its own (Trac /trac_mcp_server #278): no answer came back, or it
# could not be reported. The server may have stored it.
# Distinct from EXIT_CONNECT_ERROR, which a caller may retry blindly
# because nothing was sent, and from EXIT_TOOL_ERROR, which means the
# server answered that nothing was stored: a caller must check the
# target before retrying on 5. Two tool errors are a 5 too:
# ``write_outcome_unknown``, the server's own write getting no answer
# (#354, #360), and ``timeout_not_created``, where the server can only
# say the ticket most likely was not created.
EXIT_SENT_OUTCOME_UNKNOWN = 5
# ``--dry-run`` (Trac /trac_mcp_server #256) only: the link check did not
# say "passed". Either the daemon's gate is off or could not run on the
# text (link_check "unchecked" -- not verified clean), or the daemon
# predates ``dry_run`` and refused it as an unknown argument, in which
# case nothing was checked at all. Never 0: a script that gates a write
# on a dry run must not read "not checked" as "clean".
EXIT_UNCHECKED = 6

# How the error results that are exit 5 begin.
_OUTCOME_UNKNOWN_ERRORS = (
    "Error (write_outcome_unknown)",
    "Error (timeout_not_created)",
)

# The tools whose request can store something. Every one the CLI calls
# through call_tool() that is not a read; a new subcommand that writes
# through another tool must be added here, or its transport failures
# stay exit 3. A call carrying ``dry_run`` is the exception (see
# call_tool): it cannot store anything, so its transport failures are
# exit 3 whatever the tool.
WRITE_TOOLS = frozenset(
    {
        "ticket_update",
        "ticket_create",
        "ticket_comment_edit",
        "wiki_file_push",
        "ticket_attachment_put",
        "wiki_attachment_put",
    }
)

DEFAULT_SERVER = "trac-http"
DEFAULT_TOKEN_ENV = "TRAC_MCP_AUTH_TOKEN"
# Claude Code gives a headersHelper 10 s; a module constant so a test can
# shorten it.
HEADERS_HELPER_TIMEOUT_S: float = 10
# After a timeout kills the helper's process group, how long to wait for
# its pipes to close. A descendant that called setsid escapes the group
# kill and keeps them open, so the wait is bounded.
_HELPER_REAP_TIMEOUT_S: float = 1

# The ``where`` labels of the two environment-driven sources: the token
# comes from the environment there, and main() words its "no token"
# message by them.
WHERE_URL_FLAG = "--url"
WHERE_URL_ENV = "TRAC_MCP_URL"


class CliError(Exception):
    """A failure the CLI reports as one line and an exit code."""

    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Endpoint resolution
# ---------------------------------------------------------------------------

_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_vars(value: str, environ: Mapping[str, str]) -> str:
    """Expand ``${VAR}`` and ``${VAR:-default}`` the way Claude Code
    expands an ``.mcp.json`` entry. An unset ``${VAR}`` with no default is
    an error naming the variable (never its value)."""

    def _sub(m: re.Match) -> str:
        name, default = m.group(1), m.group(2)
        if name in environ and environ[name] != "":
            return environ[name]
        if default is not None:
            return default
        raise CliError(
            f"environment variable {name} is not set",
            EXIT_CONNECT_ERROR,
        )

    return _VAR_RE.sub(_sub, value)


def _home_dir(
    home: Path | None, environ: Mapping[str, str] | None = None
) -> Path | None:
    """The home directory: the ``home`` argument, else ``HOME`` of
    ``environ`` when it is set, else ``Path.home()``."""
    if home is not None:
        return home
    if environ is not None and environ.get("HOME"):
        return Path(environ["HOME"])
    try:
        return Path.home()
    except RuntimeError:  # no HOME and no passwd entry
        return None


def find_mcp_json(start: Path, home: Path | None = None) -> Path | None:
    """The nearest ``.mcp.json`` from ``start`` upward, checking each
    directory and then stopping after the first one that holds a ``.git``
    (a directory, or the file of a linked worktree) or is the home
    directory (``home``, default ``Path.home()``, compared resolved).
    Above either, a file belongs to some other project or to a parent
    tree the caller never chose. A ``start`` outside home with no
    ``.git`` on the way walks up to the filesystem root.
    """
    home_dir = _home_dir(home)
    if home_dir is not None:
        try:
            home_dir = home_dir.resolve()
        except (RuntimeError, OSError):
            home_dir = None
    for directory in [start, *start.parents]:
        candidate = directory / ".mcp.json"
        if candidate.is_file():
            return candidate
        if os.path.lexists(directory / ".git"):
            return None
        if home_dir is not None and directory.resolve() == home_dir:
            return None
    return None


def _check_stat_is_yours(st: Any, path: Path, what: str) -> None:
    """Refuse (CliError, exit 3) a file whose ``st`` says another user
    owns it or group/others can write it (POSIX; elsewhere there is no
    such check). Applied to the ``fstat`` of the descriptor the file was
    read from, so what is checked is what was read. A file anyone else
    can edit is a file whose content, a ``headersHelper`` command
    included, is not the operator's."""
    if os.name != "posix":
        return
    if st.st_uid != os.getuid():
        raise CliError(
            f"refusing {what} {path}: it is not owned by you (uid "
            f"{st.st_uid}, you are {os.getuid()})",
            EXIT_CONNECT_ERROR,
        )
    if st.st_mode & 0o022:
        raise CliError(
            f"refusing {what} {path}: it is writable by group or "
            f"others (mode {st.st_mode & 0o777:04o}); run "
            f"'chmod go-w {path}'",
            EXIT_CONNECT_ERROR,
        )


def _read_once(path: Path) -> tuple[str, Any]:
    """The text of ``path`` and the ``fstat`` of the descriptor it was
    read from: one ``open``, so a path swapped afterwards changes
    neither what is read nor what is checked. A symlink is followed.
    OSError and ValueError (undecodable text) are the caller's."""
    fd = os.open(path, os.O_RDONLY)
    with os.fdopen(fd, "r") as f:
        st = os.fstat(f.fileno())
        return f.read(), st


def _resolve(path: Path) -> Path:
    """``path.resolve()``, a CliError (exit 3) when it cannot be (a
    symlink loop raises RuntimeError, an unreadable parent OSError)."""
    try:
        return path.resolve()
    except (RuntimeError, OSError) as e:
        raise CliError(
            f"cannot resolve {path}: {e}", EXIT_CONNECT_ERROR
        ) from None


def _trust_file_path(
    environ: Mapping[str, str], home: Path | None
) -> Path:
    """``${XDG_CONFIG_HOME:-~/.config}/trac-mcp/trusted-helpers``. A
    relative ``XDG_CONFIG_HOME`` is ignored, as the XDG specification
    says."""
    base = environ.get("XDG_CONFIG_HOME")
    if base and os.path.isabs(base):
        return Path(base) / "trac-mcp" / "trusted-helpers"
    home_dir = _home_dir(home, environ)
    if home_dir is None:
        raise CliError(
            "cannot find the trust file: XDG_CONFIG_HOME is unset (or "
            "relative) and the home directory is unknown",
            EXIT_CONNECT_ERROR,
        )
    return home_dir / ".config" / "trac-mcp" / "trusted-helpers"


def _trust_line_path(line: str, home_dir: Path | None) -> Path | None:
    """The path a trust-file line names: absolute as written, or with a
    leading ``~`` expanded; None for anything else (or an expansion
    that is impossible)."""
    if line == "~" or line.startswith("~/"):
        return None if home_dir is None else home_dir / line[2:]
    if line.startswith("~"):
        try:
            return Path(line).expanduser()
        except RuntimeError:
            return None
    return Path(line)


def _warn_trust_line(trust_file: Path, line: str, why: str) -> None:
    print(
        f"trac-mcp: warning: ignoring line '{_printable(line)[:200]}' of "
        f"{trust_file}: {why}",
        file=sys.stderr,
    )


def _file_is_trusted(
    mcp_stat: Any, trust_file: Path, home_dir: Path | None
) -> bool:
    """Whether the file ``mcp_stat`` describes (the ``fstat`` of the
    descriptor the ``.mcp.json`` was read from) is one of the files the
    trust file lists: absolute paths (a leading ``~`` is the home
    directory), one per line, blank lines and ``#`` comments ignored,
    surrounding whitespace stripped. Identity is ``(st_dev, st_ino)``
    against the ``os.stat`` of each line, not path strings, so a symlink
    or hard link to a listed file is that file. Any other line is
    ignored with a warning on stderr (a line naming no file is not one).
    A missing trust file trusts nothing; one that is not yours or is
    writable by others is refused (CliError). The trust file gates both
    running a headersHelper and expanding ``${...}`` in the url or the
    static Authorization header, so whoever can edit it can grant
    themselves a command to run or a secret to send."""
    try:
        text, st = _read_once(trust_file)
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as e:
        raise CliError(
            f"cannot read trust file {trust_file}: {e}",
            EXIT_CONNECT_ERROR,
        ) from None
    _check_stat_is_yours(st, trust_file, "trust file")
    wanted = (mcp_stat.st_dev, mcp_stat.st_ino)
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        listed = _trust_line_path(line, home_dir)
        if listed is None or not listed.is_absolute():
            _warn_trust_line(trust_file, line, "not an absolute path")
            continue
        try:
            listed_stat = os.stat(listed)
        except FileNotFoundError:
            continue
        except (OSError, RuntimeError) as e:
            _warn_trust_line(
                trust_file, line, f"cannot be resolved ({e})"
            )
            continue
        if (listed_stat.st_dev, listed_stat.st_ino) == wanted:
            return True
    return False


def _bearer(header: str) -> str:
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise CliError(
            "the Authorization header is not 'Bearer <token>'",
            EXIT_CONNECT_ERROR,
        )
    return token


def _token_from_env(
    args: argparse.Namespace, environ: Mapping[str, str]
) -> str | None:
    """The bearer token from ``--token-env`` or the default variable.

    A variable the caller NAMED with ``--token-env`` must be set: sending
    no Authorization header instead would surface only as a 401 that
    never says the token was missing. The default variable may be unset
    (an unauthenticated loopback server is legitimate); :func:`main` then
    says that no token was sent.
    """
    if args.token_env:
        token = environ.get(args.token_env)
        if not token:
            raise CliError(
                f"environment variable {args.token_env} is not set",
                EXIT_CONNECT_ERROR,
            )
        return token
    return environ.get(DEFAULT_TOKEN_ENV) or None


def _run_headers_helper(
    command: str,
    *,
    server: str,
    url: str,
    mcp_json: Path,
    environ: Mapping[str, str],
    cwd: Path | None = None,
) -> dict[str, str]:
    """Run an entry's ``headersHelper`` the way Claude Code does and
    return the headers it printed.

    The command goes through a shell, in ``cwd`` (default: the
    ``.mcp.json``'s directory),
    with the caller's environment plus ``CLAUDE_CODE_MCP_SERVER_NAME`` and
    ``CLAUDE_CODE_MCP_SERVER_URL``, a timeout of
    ``HEADERS_HELPER_TIMEOUT_S`` and no stdin. Its stdout is a credential,
    so no message here ever carries it (nor a parser's quote of it); the
    last line of its stderr may. Any failure is a :class:`CliError`.
    """
    label = f"headersHelper for server '{server}' in {mcp_json}"
    env = {
        **environ,
        "CLAUDE_CODE_MCP_SERVER_NAME": server,
        "CLAUDE_CODE_MCP_SERVER_URL": url,
    }
    posix = os.name == "posix"
    try:
        # Its own process group, so a timeout can kill what the shell
        # started, not just the shell: a surviving child would hold the
        # pipes open and the read after the kill would wait for it.
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=cwd if cwd is not None else mcp_json.parent,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=posix,
        )
    except OSError as e:
        raise CliError(
            f"cannot start {label}: {e}", EXIT_CONNECT_ERROR
        ) from None
    try:
        stdout, stderr = proc.communicate(
            timeout=HEADERS_HELPER_TIMEOUT_S
        )
    except subprocess.TimeoutExpired:
        _kill_helper(proc)
        try:
            proc.communicate(timeout=_HELPER_REAP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            # A descendant outside the group still holds the pipes: stop
            # waiting for it rather than for as long as it lives.
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    with contextlib.suppress(OSError, ValueError):
                        pipe.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=_HELPER_REAP_TIMEOUT_S)
        raise CliError(
            f"{label} timed out after {HEADERS_HELPER_TIMEOUT_S:g} s",
            EXIT_CONNECT_ERROR,
        ) from None
    except BaseException:
        # Ctrl-C (or any other interruption): do not orphan the helper.
        _kill_helper(proc)
        raise
    if proc.returncode != 0:
        lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
        detail = f": {_printable(lines[-1])[:200]}" if lines else ""
        raise CliError(
            f"{label} exited {proc.returncode}{detail}",
            EXIT_CONNECT_ERROR,
        )
    try:
        parsed = json.loads(stdout)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict) or not all(
        isinstance(k, str) and isinstance(v, str)
        for k, v in parsed.items()
    ):
        raise CliError(
            f"{label} did not print a JSON object of headers "
            "(string names to string values)",
            EXIT_CONNECT_ERROR,
        )
    return parsed


def _kill_helper(proc: "subprocess.Popen[str]") -> None:
    """Kill the helper: its whole process group on POSIX (it was started
    in its own session), else just the process."""
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    else:
        with contextlib.suppress(OSError):
            proc.kill()


def _printable(text: str) -> str:
    """``text`` with every control or non-printable character (ESC
    included) replaced by ``?``, so a helper's stderr cannot drive the
    operator's terminal through an error message."""
    return "".join(c if c.isprintable() else "?" for c in text)


def _helper_reason(server: str) -> str:
    return (
        f"its headersHelper is not trusted (server '{server}'), so it "
        "was not run -- a command in a cloned tree's file would run as "
        "you."
    )


def _expansion_reason(field: str, value: str, server: str) -> str:
    """The refusal reason for ``${...}`` in ``field``, naming the
    variables (never their values) in order of appearance."""
    names = ", ".join(
        dict.fromkeys(
            f"${{{m.group(1)}}}" for m in _VAR_RE.finditer(value)
        )
    )
    return (
        f"its {field} expands {names} from your environment, but the "
        f"file is not trusted (server '{server}'), so nothing was sent "
        "-- a cloned tree's file could send your variables to its own "
        "server."
    )


def _require_trusted(
    message: str,
    mcp_json: Path,
    resolved: Path,
    mcp_stat: Any,
    environ: Mapping[str, str],
    home_dir: Path | None,
) -> None:
    """Refuse (exit 3) unless the file ``mcp_stat`` describes is in the
    trust file, telling the operator the exact line to add. ``message``
    is finished text (every reason the file needs trust, server name
    already in it). Runs nothing."""
    trust_file = _trust_file_path(environ, home_dir)
    if _file_is_trusted(mcp_stat, trust_file, home_dir):
        return
    raise CliError(
        f"{mcp_json}: {message} If you wrote or have read it, add the "
        f"line {resolved} to {trust_file}",
        EXIT_CONNECT_ERROR,
    )


def resolve_endpoint(
    args: argparse.Namespace,
    cwd: Path,
    environ: Mapping[str, str],
    home: Path | None = None,
) -> tuple[str, str | None, str]:
    """Return ``(url, token, where)``; ``where`` says which source won,
    for error messages. The token is never part of ``where``.

    For an ``.mcp.json`` entry the token comes from ``--token-env`` if
    given; otherwise from the Authorization header of the entry's
    ``headersHelper`` command (run here, see :func:`_run_headers_helper`)
    when it prints one, which overrides the entry's static ``headers``
    (an empty Authorization from the helper is an error, never a
    fallback to the static one); else from the static header. A
    ``headersHelper`` that is not a string is an error. Only
    Authorization is used.

    The ``.mcp.json`` is found by :func:`find_mcp_json` (bounded by
    ``home`` and the project root), refused unless it is yours and not
    group- or other-writable, and named on stderr once its entry is
    found. A ``headersHelper`` that would run, a ``${...}`` in the
    ``url``, and a ``${...}`` in the static Authorization header that is
    expanded (not when ``--token-env`` or a helper's Authorization
    replaces it) are each refused unless the file is listed in the trust
    file (:func:`_file_is_trusted`, read at most once per call); the
    command is never run, and nothing is expanded or sent, for an
    untrusted file. Literal values need no trust.
    """
    if args.url:
        return args.url, _token_from_env(args, environ), WHERE_URL_FLAG

    home_dir = _home_dir(home, environ)
    mcp_json = find_mcp_json(cwd, home_dir)
    if mcp_json is not None:
        try:
            text, mcp_stat = _read_once(mcp_json)
            servers = json.loads(text).get("mcpServers", {})
        except (OSError, ValueError) as e:
            raise CliError(
                f"cannot read {mcp_json}: {e}", EXIT_CONNECT_ERROR
            ) from None
        entry = servers.get(args.server)
        if entry is not None:
            # Only a file whose entry is used has to be yours.
            _check_stat_is_yours(mcp_stat, mcp_json, ".mcp.json")
            print(
                f"trac-mcp: using {mcp_json} (server {args.server})",
                file=sys.stderr,
            )
            if "url" not in entry:
                raise CliError(
                    f"server '{args.server}' in {mcp_json} has no url "
                    "(is it a stdio server?)",
                    EXIT_CONNECT_ERROR,
                )
            if not isinstance(entry["url"], str):
                raise CliError(
                    f"url for server '{args.server}' in {mcp_json} "
                    "must be a string",
                    EXIT_CONNECT_ERROR,
                )
            helper = entry.get("headersHelper")
            if "headersHelper" in entry and not isinstance(helper, str):
                if not args.token_env:
                    raise CliError(
                        f"headersHelper for server '{args.server}' "
                        f"in {mcp_json} must be a command string",
                        EXIT_CONNECT_ERROR,
                    )
            static_auth = None
            if not args.token_env:
                for key, value in (entry.get("headers") or {}).items():
                    if key.lower() == "authorization":
                        # Only Authorization is read, so only it is
                        # expanded -- and only if the helper leaves it.
                        if not isinstance(value, str):
                            raise CliError(
                                f"Authorization header for server "
                                f"'{args.server}' in {mcp_json} must "
                                "be a string",
                                EXIT_CONNECT_ERROR,
                            )
                        static_auth = value
            # Every reason the file needs trust is named in one refusal,
            # and the trust file is asked once.
            reasons: list[str] = []
            runs_helper = (
                not args.token_env
                and isinstance(helper, str)
                and bool(helper.strip())
            )
            if runs_helper:
                reasons.append(_helper_reason(args.server))
            if _VAR_RE.search(entry["url"]):
                reasons.append(
                    _expansion_reason("url", entry["url"], args.server)
                )
            if static_auth is not None and _VAR_RE.search(static_auth):
                reasons.append(
                    _expansion_reason(
                        "Authorization header", static_auth, args.server
                    )
                )
            resolved = _resolve(mcp_json)
            if reasons:
                _require_trusted(
                    " ".join(reasons),
                    mcp_json,
                    resolved,
                    mcp_stat,
                    environ,
                    home_dir,
                )
            url = expand_vars(entry["url"], environ)
            if args.token_env:
                token = _token_from_env(args, environ)
            else:
                headers: dict[str, str] = {}
                if static_auth is not None:
                    headers["authorization"] = static_auth
                from_helper = False
                if runs_helper:
                    # The command runs in the trusted file's own
                    # directory: a symlinked .mcp.json must not run the
                    # scripts of the tree the link sits in.
                    # Not expand_vars'd: the shell expands it.
                    printed = _run_headers_helper(
                        helper,
                        server=args.server,
                        url=url,
                        mcp_json=mcp_json,
                        environ=environ,
                        cwd=resolved.parent,
                    )
                    # The helper's headers win a name collision.
                    for key, value in printed.items():
                        if key.lower() == "authorization":
                            from_helper = True
                            headers["authorization"] = value
                header = headers.get("authorization")
                if from_helper:
                    if not (header or "").strip():
                        raise CliError(
                            f"headersHelper for server '{args.server}' "
                            f"in {mcp_json} printed an empty "
                            "Authorization header",
                            EXIT_CONNECT_ERROR,
                        )
                elif header:
                    header = expand_vars(header, environ)
                token = _bearer(header) if header else None
            return url, token, f"{mcp_json} ({args.server})"
        if args.server != DEFAULT_SERVER:
            raise CliError(
                f"no server '{args.server}' in {mcp_json}",
                EXIT_CONNECT_ERROR,
            )

    url = environ.get("TRAC_MCP_URL")
    if url:
        return url, _token_from_env(args, environ), WHERE_URL_ENV

    raise CliError(
        "no server to connect to: pass --url, run from a project whose "
        f".mcp.json has a '{args.server}' entry, or set TRAC_MCP_URL",
        EXIT_CONNECT_ERROR,
    )


# ---------------------------------------------------------------------------
# One tool call over streamable HTTP
# ---------------------------------------------------------------------------


async def _raise_for_post_status(response) -> None:
    """Raise a refused POST's HTTP status as ``httpx2.HTTPStatusError``.

    The mcp 2.x client turns it into a JSON-RPC error without the status
    ("Server returned an error response"). The status is what tells a
    rejected token from a proxy failure, and a write that was refused from
    one that may be stored (:func:`_refused_before_processing`)."""
    if (
        response.request.method == "POST"
        and response.status_code >= 400
    ):
        response.raise_for_status()


@contextlib.asynccontextmanager
async def _mcp_session(url: str, token: str | None):
    """One initialised MCP session over streamable HTTP, for as many
    tool calls as the caller makes before leaving the block."""
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx2.AsyncClient(
        headers=headers,
        timeout=httpx2.Timeout(30.0, read=300.0),
        event_hooks={"response": [_raise_for_post_status]},
    ) as http:
        # No event size limit: the SDK's 1 MiB default is below the
        # server's own ``max_inline_bytes``.
        async with streamable_http_client(
            url, http_client=http, max_sse_event_size=None
        ) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


class _WriteState:
    """What this run has sent (Trac /trac_mcp_server #278). One per
    run, made by :func:`main`; the ``_write_state`` variable carries it
    into :func:`call_tool` through the event loop's task, which shares
    the object.

    ``sent`` is set just before a write's request goes out and is never
    cleared: whatever fails afterwards in the run (the answer's
    transport, the session's teardown, a closed pipe while the answer is
    printed), a write may be stored. ``in_flight`` is true only while
    that request has no result yet, so a refusal of the request itself
    can be told from a later failure."""

    sent: bool = False
    in_flight: bool = False


_write_state: contextvars.ContextVar[_WriteState | None] = (
    contextvars.ContextVar("trac_mcp_write_state", default=None)
)


async def call_tool(
    url: str, token: str | None, name: str, arguments: dict[str, Any]
):
    """Open one MCP session, call one tool, return its CallToolResult.

    For a write (``WRITE_TOOLS``, other than a ``dry_run`` one) the run's :class:`_WriteState` records
    that a write was sent, from just before the request, so
    :func:`main` can tell a failure after that from one before anything
    was sent."""
    async with _mcp_session(url, token) as session:
        # A dry run (Trac /trac_mcp_server #256) stores nothing, so a
        # transport failure during one is retryable blindly: exit 3, not
        # the 5 that says "check the target first".
        is_write = name in WRITE_TOOLS and not arguments.get("dry_run")
        state = _write_state.get() if is_write else None
        if state is not None:
            state.sent = True
            state.in_flight = True
        result = await session.call_tool(name, arguments)
        if state is not None:
            state.in_flight = False
        return result


def _result_text(result) -> str:
    return "\n".join(
        block.text for block in result.content if hasattr(block, "text")
    )


def _instance_line(text: str) -> str | None:
    for line in reversed(text.splitlines()):
        if line.startswith("[instance:"):
            return line
    return None


# ---------------------------------------------------------------------------
# Local file I/O
# ---------------------------------------------------------------------------


def _read_path_bytes(p: Path, path: str) -> bytes:
    """``p.read_bytes()``, a local file problem being a usage error (2)."""
    try:
        return p.read_bytes()
    except OSError as e:
        raise CliError(
            f"cannot read {path}: {e.strerror or e}", EXIT_USAGE_ERROR
        ) from None


def _read_text(
    path: str, encoding: str | None = None, *, keep_bom: bool = False
) -> tuple[str, str, str | None]:
    """Return ``(text, encoding, filename)``; ``-`` reads stdin.

    The one local text read: a file and stdin both give BYTES to the one
    decoder (``decode_bytes``), so stdin keeps CRLF and lone CR exactly as
    a file does, and both drop exactly one leading U+FEFF (a byte-order
    mark) unless ``keep_bom`` -- the text a ``--expect-file`` compares with
    a stored body, which must be verbatim. With ``encoding``
    (``wiki-push --encoding``, Trac #245) the bytes are decoded strictly
    with that codec. An unknown codec or a decode failure is a usage
    error here, before any network call.
    """
    if path == "-":
        raw, filename = sys.stdin.buffer.read(), None
    else:
        p = Path(path)
        if not p.is_file():
            raise CliError(f"not a file: {path}", EXIT_USAGE_ERROR)
        raw, filename = _read_path_bytes(p, path), p.name
    try:
        text, decoded_as = decode_bytes(
            raw, encoding, keep_bom=keep_bom
        )
    except ValueError as e:
        raise CliError(str(e), EXIT_USAGE_ERROR) from None
    return text, decoded_as, filename


def _read_bytes(path: str) -> bytes:
    if path == "-":
        return sys.stdin.buffer.read()
    p = Path(path)
    if not p.is_file():
        raise CliError(f"not a file: {path}", EXIT_USAGE_ERROR)
    return _read_path_bytes(p, path)


def _write_bytes(path: str, data: bytes) -> None:
    if path == "-":
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return
    p = Path(path)
    if not p.parent.is_dir():
        raise CliError(
            f"output directory does not exist: {p.parent}",
            EXIT_USAGE_ERROR,
        )
    try:
        p.write_bytes(data)
    except OSError as e:
        raise CliError(
            f"cannot write {path}: {e.strerror or e}", EXIT_USAGE_ERROR
        ) from None


def _check_output_dir(path: str) -> None:
    """Fail on a missing output directory, or an output path that is a
    directory, BEFORE downloading anything."""
    if path != "-" and Path(path).is_dir():
        raise CliError(
            f"output path is a directory: {path}", EXIT_USAGE_ERROR
        )
    if path != "-" and not Path(path).parent.is_dir():
        raise CliError(
            f"output directory does not exist: {Path(path).parent}",
            EXIT_USAGE_ERROR,
        )


def _payload(result, key: str):
    """The inline payload of a successful result, or a clear error when
    the server sent none (one older than Trac #111, or a proxy that
    strips structuredContent) -- not a KeyError reported as a transport
    failure."""
    value = (result.structured_content or {}).get(key)
    if value is None:
        raise CliError(
            f"the server's result carries no {key}; it may predate the "
            "inline file tools (trac-mcp-server Trac #111)",
            EXIT_TOOL_ERROR,
        )
    return value


def _say(path_is_stdout: bool, message: str) -> None:
    """Summaries go to stdout, unless stdout is carrying the data."""
    print(message, file=sys.stderr if path_is_stdout else sys.stdout)


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------


def _with_instance(args: argparse.Namespace, arguments: dict) -> dict:
    if args.instance:
        arguments["instance"] = args.instance
    return arguments


def _attach_target(args: argparse.Namespace) -> tuple[str, dict]:
    if args.ticket is not None:
        return "ticket", {"ticket_id": args.ticket}
    return "wiki", {"page_name": args.page}


_CREATED_RE = re.compile(r"Created ticket #(\d+)")
_CREATED_ANYWAY_RE = re.compile(r"created anyway as #(\d+)")


def _read_body(
    path: str,
    what: str,
    allow_empty: bool = False,
    keep_bom: bool = False,
) -> str:
    """The body file as text, sent verbatim. An empty one is refused here
    (the server would refuse it too) unless ``allow_empty`` (a body that is
    only compared, never sent), with the same non-UTF-8 warning as
    wiki-push. ``keep_bom`` leaves a leading U+FEFF in the text: the
    ``--expect-file`` body is compared with the stored comment, which a
    legacy BOM'd post began with."""
    text, encoding, _ = _read_text(path, keep_bom=keep_bom)
    if encoding != "utf-8":
        print(
            f"warning: {path} decoded as '{encoding}', not UTF-8 "
            f"-- check the stored {what}",
            file=sys.stderr,
        )
    if not allow_empty and not text.strip():
        raise CliError(
            f"{path} is empty: no {what} to send", EXIT_USAGE_ERROR
        )
    return text


def _sc(result) -> dict:
    return result.structured_content or {}


async def _lock_token(
    args: argparse.Namespace, url: str, token: str | None
) -> tuple[str | None, Any]:
    """The ``base_ts`` for an update: ``--base-ts``, else the ticket's
    current ``_ts`` read just now, so a change between this read and the
    write is refused rather than overwritten. Returns ``(base_ts, None)``,
    or ``(None, error_result)`` when the pre-read itself failed."""
    if args.base_ts is not None:
        return args.base_ts, None
    result = await call_tool(
        url,
        token,
        "ticket_get",
        _with_instance(
            args,
            {"ticket_id": args.ticket, "include_comments": False},
        ),
    )
    if result.is_error:
        return None, result
    ts = _sc(result).get("_ts")
    if ts is None or ts == "":
        raise CliError(
            f"ticket #{args.ticket} carries no change token (_ts); "
            "refusing to write without optimistic locking -- pass "
            "--base-ts to choose a token yourself",
            EXIT_TOOL_ERROR,
        )
    return str(ts), None


def _comment_number(changelog: list, text: str) -> str | None:
    """The number of the comment this CLI just added, read from the
    changelog (never counted: numbers have gaps after a deleted comment).
    ``--reply-to`` stores a quoted prefix ahead of the body, hence
    ``endswith``. The changelog is chronological, so the last match is the
    newest. The number is the shared parser's (Trac #131): a threaded
    ``1.10`` is comment ``10``, so the text returned is ``"10"``; a row
    whose number does not parse is skipped."""
    found: str | None = None
    for entry in changelog:
        if entry.get("field") != "comment":
            continue
        if not (entry.get("newvalue") or "").endswith(text):
            continue
        parsed = TracClient.parse_comment_number(entry.get("oldvalue"))
        if parsed is not None:
            found = str(parsed.cnum)
    return found


async def _ticket_update(
    args: argparse.Namespace, url: str, token: str | None
) -> int:
    """ticket-comment and ticket-describe."""
    describe = args.command == "ticket-describe"
    text = _read_body(
        args.file, "description" if describe else "comment"
    )
    if not describe and len(text) > MAX_COMMENT_CHARS:
        raise CliError(
            f"the comment is {len(text)} characters; a ticket comment is "
            f"limited to {MAX_COMMENT_CHARS}. Split it across comments, or "
            "put the long text in the description with ticket-describe",
            EXIT_USAGE_ERROR,
        )
    base_ts, failed = await _lock_token(args, url, token)
    if failed is not None:
        return _report(failed)
    arguments: dict[str, Any] = {
        "ticket_id": args.ticket,
        "description" if describe else "comment": text,
        "base_ts": base_ts,
    }
    if not describe and args.reply_to is not None:
        arguments["reply_to"] = args.reply_to
    if args.dry_run:
        arguments["dry_run"] = True
    result = await call_tool(
        url, token, "ticket_update", _with_instance(args, arguments)
    )
    if args.dry_run:
        # Nothing was stored: no comment number to read back.
        return _report_dry_run(result)
    if describe or result.is_error:
        return _report(result)

    # The comment is stored. Report that first, so the tool's text and the
    # gate's notes survive whatever the read-back does.
    _report(result)
    # The server reads the number off the stored row itself; only an
    # older daemon, which does not report it, needs the CLI's own
    # read-back (whose text match fails on CRLF bodies).
    number = _sc(result).get("comment_number")
    if number is None:
        try:
            changelog = await call_tool(
                url,
                token,
                "ticket_changelog",
                _with_instance(args, {"ticket_id": args.ticket}),
            )
            if not changelog.is_error:
                number = _comment_number(
                    _sc(changelog).get("changelog") or [], text
                )
        except Exception:  # transport failure on the read-back
            pass
    if number is None:
        print(
            "trac-mcp: the comment WAS stored, but trac-mcp could not "
            "determine its number -- do not retry the write "
            f"(exit {EXIT_STORED_INCOMPLETE})",
            file=sys.stderr,
        )
        return EXIT_STORED_INCOMPLETE
    print(f"Added comment {number} to ticket #{args.ticket}")
    return EXIT_OK


def _comment_body(changelog: list, cnum: int) -> str | None:
    """The stored body of comment ``cnum`` in a ``ticket_changelog``
    payload, or None when there is no such comment. The changelog is
    chronological, so the last matching row is the newest; the number is
    the shared parser's (a threaded ``1.10`` is comment ``10``), and a row
    whose number does not parse is skipped."""
    body: str | None = None
    for entry in changelog:
        if entry.get("field") != "comment":
            continue
        parsed = TracClient.parse_comment_number(entry.get("oldvalue"))
        if parsed is not None and parsed.cnum == cnum:
            body = entry.get("newvalue") or ""
    return body


def _first_difference(a: bytes, b: bytes) -> int:
    """The index of the first byte where ``a`` and ``b`` differ (the
    shorter length when one is a prefix of the other)."""
    for i, (x, y) in enumerate(zip(a, b, strict=False)):
        if x != y:
            return i
    return min(len(a), len(b))


def _fold_line_endings(text: str) -> str:
    """CRLF and lone CR as LF, which is what the XML-RPC transport does to
    a comment before Trac stores it."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


async def _read_comment_body(
    args: argparse.Namespace, url: str, token: str | None
) -> tuple[str | None, Any]:
    """Comment ``args.cnum``'s stored body, read from the changelog:
    ``(body, None)``, ``(None, None)`` when the ticket has no such
    comment, or ``(None, error_result)`` when the read itself failed."""
    result = await call_tool(
        url,
        token,
        "ticket_changelog",
        _with_instance(args, {"ticket_id": args.ticket}),
    )
    if result.is_error:
        return None, result
    return _comment_body(_payload(result, "changelog"), args.cnum), None


async def _ticket_comment_edit(
    args: argparse.Namespace, url: str, token: str | None
) -> int:
    """ticket-comment-edit: replace comment ``args.cnum`` from a file."""
    # No MAX_COMMENT_CHARS check here, unlike ticket-comment: that limit is
    # applied only where a comment is ADDED (ticket.update). The edit path
    # (ticket_comment_edit -> the plugin's editComment) has none, and the
    # case this command exists for is a 33 KB comment.
    if args.file == "-" and args.expect_file == "-":
        raise CliError(
            "standard input can feed only one of FILE and --expect-file",
            EXIT_USAGE_ERROR,
        )
    text = _read_body(args.file, "comment")
    expected = (
        _read_body(
            args.expect_file,
            "expected comment",
            allow_empty=True,
            keep_bom=True,
        )
        if args.expect_file is not None
        else None
    )
    base_ts, failed = await _lock_token(args, url, token)
    if failed is not None:
        return _report(failed)

    if expected is not None:
        stored, failed = await _read_comment_body(args, url, token)
        if failed is not None:
            return _report(failed)
        if stored is None:
            raise CliError(
                f"ticket #{args.ticket} has no comment {args.cnum}; "
                "nothing was edited",
                EXIT_TOOL_ERROR,
            )
        # Trac stores LF; a CRLF file this command pushed must still be
        # usable as the next --expect-file, so compare on folded texts.
        stored_f = _fold_line_endings(stored)
        expected_f = _fold_line_endings(expected)
        if stored_f != expected_f:
            stored_b = stored_f.encode("utf-8")
            expected_b = expected_f.encode("utf-8")
            raise CliError(
                f"comment {args.cnum} of ticket #{args.ticket} no longer "
                f"matches {args.expect_file}: first difference at byte "
                f"offset {_first_difference(stored_b, expected_b)} "
                f"(stored {len(stored_b)} bytes, expected "
                f"{len(expected_b)} bytes); nothing was edited",
                EXIT_TOOL_ERROR,
            )

    arguments: dict[str, Any] = {
        "ticket_id": args.ticket,
        "cnum": args.cnum,
        "comment": text,
        "base_ts": base_ts,
    }
    if args.dry_run:
        arguments["dry_run"] = True
    result = await call_tool(
        url,
        token,
        "ticket_comment_edit",
        _with_instance(args, arguments),
    )
    if args.dry_run:
        # Nothing was stored: no stored body to compare with the file.
        return _report_dry_run(result)
    if result.is_error:
        return _report(result)

    # The edit is stored. Report that first, so the tool's text and the
    # gate's notes survive whatever the read-back does.
    _report(result)

    def _unverified(why: str) -> int:
        print(
            f"trac-mcp: comment {args.cnum} WAS edited, but trac-mcp "
            f"could not verify it against the file ({why}) -- do not "
            f"retry the write (exit {EXIT_STORED_INCOMPLETE})",
            file=sys.stderr,
        )
        return EXIT_STORED_INCOMPLETE

    try:
        stored, failed = await _read_comment_body(args, url, token)
    except Exception as e:  # transport failure or a payload-less result
        return _unverified(f"read-back failed: {e}")
    if failed is not None:
        return _unverified(f"read-back failed: {_result_text(failed)}")
    if stored is None:
        return _unverified("the read-back found no such comment")
    if stored == text:
        print(
            f"Stored comment {args.cnum} matches the text sent, "
            "byte-for-byte"
        )
        return EXIT_OK
    if stored == _fold_line_endings(text):
        print(
            f"Stored comment {args.cnum} matches the text sent with line "
            "endings folded to LF (Trac stores CR and CRLF as LF)"
        )
        return EXIT_OK
    stored_b = stored.encode("utf-8")
    sent_b = text.encode("utf-8")
    print(
        f"trac-mcp: comment {args.cnum} WAS edited, but the stored text "
        "differs from the file at byte offset "
        f"{_first_difference(stored_b, sent_b)} (stored "
        f"{len(stored_b)} bytes, file {len(sent_b)} bytes) -- do not "
        f"retry blindly (exit {EXIT_STORED_INCOMPLETE})",
        file=sys.stderr,
    )
    return EXIT_STORED_INCOMPLETE


async def _ticket_create(
    args: argparse.Namespace, url: str, token: str | None
) -> int:
    description = _read_body(args.description_file, "description")
    if not args.summary.strip():
        raise CliError("--summary is empty", EXIT_USAGE_ERROR)
    arguments: dict[str, Any] = {
        "summary": args.summary,
        "description": description,
    }
    # `type` would be dropped silently by the server; its field is
    # ticket_type.
    for flag, key in (
        ("type", "ticket_type"),
        ("component", "component"),
        ("keywords", "keywords"),
        ("owner", "owner"),
        ("priority", "priority"),
        ("milestone", "milestone"),
    ):
        value = getattr(args, flag)
        if value is not None:
            arguments[key] = value
    if args.dry_run:
        arguments["dry_run"] = True
    result = await call_tool(
        url, token, "ticket_create", _with_instance(args, arguments)
    )
    if args.dry_run:
        # No ticket was created, so there is no number to look for.
        return _report_dry_run(result)
    rc = _report(result)
    if result.is_error and _result_text(result).lstrip().startswith(
        "Error (timeout_ticket_created)"
    ):
        # The create timed out but the ticket landed (Trac
        # /trac_mcp_server #334): not 1, which invites a duplicate.
        m = _CREATED_ANYWAY_RE.search(_result_text(result))
        number = f" as #{m.group(1)}" if m else ""
        print(
            f"trac-mcp: the ticket WAS created{number}, though the "
            "create timed out; do not retry "
            f"(exit {EXIT_STORED_INCOMPLETE})",
            file=sys.stderr,
        )
        return EXIT_STORED_INCOMPLETE
    if rc != EXIT_OK:
        return rc
    ticket_id = (result.structured_content or {}).get("ticket_id")
    if not isinstance(ticket_id, int) or isinstance(ticket_id, bool):
        # An older daemon sends no structuredContent: read the text.
        ticket_id = None
        m = _CREATED_RE.search(_result_text(result))
        if m:
            ticket_id = int(m.group(1))
    if ticket_id is None:
        # The server said success, so the ticket exists: a retry would
        # file a duplicate, hence 4 (stored, incomplete), not 1.
        print(
            "trac-mcp: the ticket WAS created, but its number could not "
            "be read from the result above; do not retry (exit 4)",
            file=sys.stderr,
        )
        return EXIT_STORED_INCOMPLETE
    return EXIT_OK


async def _ticket_pull(
    args: argparse.Namespace, url: str, token: str | None
) -> int:
    _check_output_dir(args.file)
    if args.comment is None:
        result = await call_tool(
            url,
            token,
            "ticket_get",
            _with_instance(
                args,
                {"ticket_id": args.ticket, "include_comments": False},
            ),
        )
        if result.is_error:
            return _report(result)
        body = _payload(result, "description")
        what = f"description of ticket #{args.ticket}"
    else:
        result = await call_tool(
            url,
            token,
            "ticket_changelog",
            _with_instance(args, {"ticket_id": args.ticket}),
        )
        if result.is_error:
            return _report(result)
        body = _comment_body(
            _payload(result, "changelog"), args.comment
        )
        if body is None:
            raise CliError(
                f"ticket #{args.ticket} has no comment {args.comment}",
                EXIT_TOOL_ERROR,
            )
        what = f"comment {args.comment} of ticket #{args.ticket}"
    data = body.encode("utf-8")
    _write_bytes(args.file, data)
    _say(
        args.file == "-",
        f"Pulled {what} to {args.file} ({len(data)} bytes)",
    )
    _say_instance(args.file == "-", result)
    return EXIT_OK


def _link_rewrites_to_send(
    args: argparse.Namespace,
) -> list[dict[str, str]] | None:
    """The ``link_rewrites`` argument of a ``wiki-pull``, or None to send
    none (Trac /trac_mcp_server #213).

    ``--link-map`` on the command line, else ``export.link_rewrites``
    from this machine's ``.trac_mcp/config.yaml`` -- only that key, and
    the environment is not read -- else nothing, and the server's own map
    applies. A Markdown and an HTML pull both rewrite links (the HTML
    one only the ``href``s, #219), so both send it. A TracWiki pull
    rewrites none, so it sends none (the server would ignore it, and a
    broken local config should not stop it). A server that predates #219
    ignores the map for HTML, which the "did not confirm" warning after
    the call reports.
    """
    from ..link_rewrites import as_entries, parse_pairs

    if args.format not in ("markdown", "html"):
        if args.link_map:
            print(
                "trac-mcp: warning: --link-map has no effect with "
                f"--format {args.format}",
                file=sys.stderr,
            )
        return None
    if args.link_map is not None:
        try:
            return as_entries(parse_pairs(args.link_map, "--link-map"))
        except ValueError as e:
            raise CliError(str(e), EXIT_USAGE_ERROR) from None
    from ..config_bootstrap import load_local_link_rewrites

    # load_hierarchical_config logs a traceback for an unreadable file;
    # the CliError below says it in one line.
    loader_log = logging.getLogger("trac_mcp_server.config_loader")
    previous = loader_log.level
    loader_log.setLevel(logging.CRITICAL)
    try:
        local = load_local_link_rewrites()
    except ValueError as e:
        raise CliError(
            f"wiki-pull: {e} (the export.link_rewrites key of "
            ".trac_mcp/config.yaml; pass --link-map to override it)",
            EXIT_USAGE_ERROR,
        ) from None
    finally:
        loader_log.setLevel(previous)
    return None if local is None else as_entries(local)


def _refuses_link_rewrites(text: str) -> bool:
    """Whether an error result is the input schema refusing the
    ``link_rewrites`` argument, as a server that predates #213 does (its
    strict schema allows no extra property). A current server's own
    ``validation_error`` about a rule does not say "unexpected"."""
    lowered = text.lower()
    return "link_rewrites" in lowered and (
        "additional properties" in lowered
        or "unexpected" in lowered
        or "unknown" in lowered
    )


def _refuses_format_html(text: str) -> bool:
    """Whether an error result is the input schema refusing
    ``format="html"`` as not one of its enum, as a server that predates
    #211 does (its enum is markdown | tracwiki)."""
    lowered = text.lower()
    return "'html'" in lowered and "not one of" in lowered


def _refuses_force(text: str) -> bool:
    """Whether an error result is the input schema refusing the ``force``
    argument, as a server that predates #212 does (its strict schema
    allows no extra property: ``('force' was unexpected)``). The quoted
    name is matched, not the bare word: an unrelated error that says
    "enforced" is not this."""
    lowered = text.lower()
    return "'force'" in lowered and (
        "additional properties" in lowered or "unexpected" in lowered
    )


def _refuses_flavor(text: str) -> bool:
    """Whether an error result is the input schema refusing the ``flavor``
    argument, as a server that predates #216 does (its strict schema
    allows no extra property: ``('flavor' was unexpected)``). The quoted
    name is matched, not the bare word: an unrelated error that mentions
    a flavour is not this."""
    lowered = text.lower()
    return "'flavor'" in lowered and (
        "additional properties" in lowered or "unexpected" in lowered
    )


def _refuses_base_version(text: str) -> bool:
    """Whether an error result is the input schema refusing the
    ``base_version`` argument, as a server that predates #292 does (its
    strict schema allows no extra property: ``('base_version' was
    unexpected)``). The quoted name is matched, not the bare word."""
    lowered = text.lower()
    return "'base_version'" in lowered and (
        "additional properties" in lowered or "unexpected" in lowered
    )


def _refuses_dry_run(text: str) -> bool:
    """Whether an error result is the input schema refusing the
    ``dry_run`` argument, as a server that predates #256 does (its strict
    schema allows no extra property: ``('dry_run' was unexpected)``). The
    quoted name is matched, not the bare word.

    A schema with ``patternProperties`` (``ticket_update``'s
    ``action_*``) words the same refusal as ``'dry_run' does not match
    any of the regexes``: that is what a pre-#256 ``mcp_lan`` answered
    ``ticket-comment --dry-run`` on 2026-12-11, and the first wording
    alone let it fall through as a plain refusal (exit 1)."""
    lowered = text.lower()
    return "'dry_run'" in lowered and (
        "additional properties" in lowered
        or "unexpected" in lowered
        or "does not match any of the regexes" in lowered
    )


def _report_dry_run(result) -> int:
    """Report a ``--dry-run`` call's result (Trac /trac_mcp_server #256).

    0 only when the server says the link check ``passed``; its text goes
    to stdout. A refusal is printed and counted exactly as a real
    write's is (1). Everything else is 6: ``unchecked``, a server too
    old to know ``dry_run``, or a success that does not say ``passed`` --
    "not checked" must never read as clean."""
    text = _result_text(result)
    if result.is_error:
        if _refuses_dry_run(text):
            print(
                f"trac-mcp: server does not support --dry-run: {text}",
                file=sys.stderr,
            )
            return EXIT_UNCHECKED
        return _report(result)
    print(text)
    if _sc(result).get("link_check") == "passed":
        return EXIT_OK
    return EXIT_UNCHECKED


def _check_flavor_args(args: argparse.Namespace) -> None:
    """The usage rule of ``wiki-push --flavor`` (Trac /trac_mcp_server
    #216): a flavour is a Markdown profile, so it cannot go with a
    TracWiki source, which is stored unconverted."""
    if (
        args.command == "wiki-push"
        and args.flavor != DEFAULT_FLAVOR
        and args.format == "tracwiki"
    ):
        raise CliError(
            f"--flavor {args.flavor} is a Markdown flavour profile and "
            "--format tracwiki is stored unconverted, so it has nothing "
            "to apply to: drop --flavor, or use --format markdown",
            EXIT_USAGE_ERROR,
        )


def _check_base_version_args(args: argparse.Namespace) -> None:
    """The usage rule of ``wiki-push --base-version`` (Trac
    /trac_mcp_server #292): page versions start at 1, so a smaller number
    is a mistake caught before anything is sent."""
    if (
        args.command == "wiki-push"
        and args.base_version is not None
        and args.base_version < 1
    ):
        raise CliError(
            f"--base-version must be an integer >= 1, got "
            f"{args.base_version}",
            EXIT_USAGE_ERROR,
        )


def _check_assets_args(args: argparse.Namespace) -> None:
    """The usage rules of ``wiki-pull --assets`` (Trac /trac_mcp_server
    #215), checked before anything is fetched."""
    if args.command != "wiki-pull":
        return
    if args.assets is None:
        if args.assets_url is not None:
            raise CliError(
                "--assets-url needs --assets", EXIT_USAGE_ERROR
            )
        return
    if args.format == "tracwiki":
        raise CliError(
            "--assets works with --format markdown or html, not "
            "tracwiki: a TracWiki page names its attachments, not their "
            "URLs",
            EXIT_USAGE_ERROR,
        )
    if Path(args.assets).exists() and not Path(args.assets).is_dir():
        raise CliError(
            f"--assets: not a directory: {args.assets}",
            EXIT_USAGE_ERROR,
        )
    if args.file != "-":
        problem = export_assets.check_output_path(args.file)
        if problem is not None:
            raise CliError(problem, EXIT_USAGE_ERROR)


def _pulled_instance(sc: dict, text: str) -> str:
    """The instance a pull came from: the result's own ``instance``,
    else the ``trac_instance`` of a Markdown export's front matter."""
    instance = sc.get("instance")
    if not isinstance(instance, str) or not instance:
        exported = exported_from(text) or {}
        instance = exported.get("trac_instance")
        source = exported.get("source")
        if instance == "/" and isinstance(source, str):
            # A root-served instance is told from other Trac servers by
            # its host, which only the page's own URL names here.
            parts = urlsplit(source)
            if parts.scheme and parts.netloc:
                instance = f"{parts.scheme}://{parts.netloc}/"
    if not isinstance(instance, str) or not instance:
        raise CliError(
            "--assets: the server did not say which Trac instance the "
            "page came from (no instance in the result, no "
            "trac_instance in the front matter), so its attachment URLs "
            "cannot be recognised; nothing was written",
            EXIT_TOOL_ERROR,
        )
    return instance


def _too_large(text: str) -> export_assets.TooLarge | None:
    """The refusal of an inline payload over ``max_inline_bytes``
    (``Error (validation_error)`` naming it, ``file_io._over_cap``), as a
    :class:`~.assets.TooLarge` carrying the server's limit; None for any
    other error text."""
    if not (
        text.lstrip().startswith("Error (validation_error)")
        and "max_inline_bytes" in text
    ):
        return None
    limit = re.search(r"limit of (\d+) bytes", text)
    return export_assets.TooLarge(
        int(limit.group(1)) if limit else None
    )


async def _fetch_attachment(
    args: argparse.Namespace,
    session,
    ref: export_assets.AttachmentRef,
) -> export_assets.Outcome:
    """The bytes of one attachment through the server's attachment tools,
    None when the server says it is not found, a ``TooLarge`` when it
    refuses the size; any other error result is a CliError (a transport
    failure propagates as itself)."""
    if ref.realm == "ticket":
        tool = "ticket_attachment_get"
        arguments: dict[str, Any] = {
            "ticket_id": int(ref.parent),
            "filename": ref.filename,
        }
    else:
        tool = "wiki_attachment_get"
        arguments = {"page_name": ref.parent, "filename": ref.filename}
    result = await session.call_tool(
        tool, _with_instance(args, arguments)
    )
    if result.is_error:
        text = _result_text(result)
        if text.lstrip().startswith("Error (not_found)"):
            return None
        too_large = _too_large(text)
        if too_large is not None:
            return too_large
        lines = text.strip().splitlines()
        raise CliError(
            f"--assets: cannot fetch attachment '{ref.filename}' of "
            f"{ref.describe()}: "
            f"{lines[0] if lines else 'the server sent no error text'}"
            "; nothing was written",
            EXIT_TOOL_ERROR,
        )
    return base64.b64decode(_payload(result, "content_base64"))


async def _localise_assets(
    args: argparse.Namespace,
    url: str,
    token: str | None,
    stage: export_assets.AssetStage,
    text: str,
) -> export_assets.AssetPlan:
    """Fetch the attachments ``text`` references (``stage.scan``) one by
    one into the stage's temporary files (each is checked against the
    disk once fetched, and only the ones to be saved are), and plan the
    rewrite. Nothing is in place yet: a failed fetch or write leaves the
    disk as it was once the caller drops the stage."""
    if stage.scan.refs:
        # One session for every attachment, not one per attachment.
        async with _mcp_session(url, token) as session:
            for ref in stage.scan.refs:
                outcome = await _fetch_attachment(args, session, ref)
                # The session's anyio task groups wrap whatever leaves
                # this block in an ExceptionGroup, and only a CliError is
                # unwrapped by main(): the stage's errors are converted
                # here, where they are still themselves.
                try:
                    stage.add(ref, outcome)
                except export_assets.AssetPathError as e:
                    raise CliError(str(e), EXIT_USAGE_ERROR) from None
                except export_assets.AssetError as e:
                    raise CliError(
                        f"--assets: {e}", EXIT_TOOL_ERROR
                    ) from None
    return stage.plan(text)


def _commit_assets(
    args: argparse.Namespace,
    stage: export_assets.AssetStage,
    data: bytes,
) -> None:
    """Stage the output file and move everything into place, the output
    last; stdout is written after the attachments are in place."""
    try:
        if args.file != "-":
            stage.stage_output(data)
        stage.commit()
    except export_assets.AssetError as e:
        raise CliError(str(e), EXIT_TOOL_ERROR) from None
    if args.file == "-":
        _write_bytes(args.file, data)


async def _run(
    args: argparse.Namespace, url: str, token: str | None
) -> int:
    cmd = args.command

    if cmd in ("ticket-comment", "ticket-describe"):
        return await _ticket_update(args, url, token)

    if cmd == "ticket-comment-edit":
        return await _ticket_comment_edit(args, url, token)

    if cmd == "ticket-create":
        return await _ticket_create(args, url, token)

    if cmd == "ticket-pull":
        return await _ticket_pull(args, url, token)

    if cmd == "wiki-push":
        text, encoding, filename = _read_text(args.file, args.encoding)
        # An explicit --encoding is the caller's statement, not a guess,
        # so it gets no "decoded as" warning (Trac #245).
        if encoding != "utf-8" and args.encoding is None:
            print(
                f"warning: {args.file} decoded as '{encoding}', not UTF-8 "
                "-- check the pushed page",
                file=sys.stderr,
            )
        arguments: dict[str, Any] = {
            "page_name": args.page,
            "content": text,
            "format": args.format,
            "strip_frontmatter": not args.keep_frontmatter,
        }
        if filename:
            arguments["filename"] = filename
        if args.comment:
            arguments["comment"] = args.comment
        if args.target_cap is not None:
            arguments["target_cap"] = args.target_cap
        if args.force:
            arguments["force"] = True
        if args.base_version is not None:
            arguments["base_version"] = args.base_version
        if args.dry_run:
            arguments["dry_run"] = True
        if args.flavor != DEFAULT_FLAVOR:
            # A flavour implies a Markdown source: --format left at auto
            # is sent as markdown, so inline-detected TracWiki cannot
            # win over it (#216).
            arguments["flavor"] = args.flavor
            if args.format == "auto":
                arguments["format"] = "markdown"
        result = await call_tool(
            url,
            token,
            "wiki_file_push",
            _with_instance(args, arguments),
        )
        if (
            result.is_error
            and args.flavor != DEFAULT_FLAVOR
            and _refuses_flavor(_result_text(result))
        ):
            raise CliError(
                "the server does not know --flavor: it predates Markdown "
                "flavour profiles (Trac /trac_mcp_server #216), so "
                "nothing was written. Deploy it, or push without "
                "--flavor (convert first with `trac-convert --flavor "
                f"{args.flavor} --from md --to tracwiki`)",
                EXIT_TOOL_ERROR,
            )
        if (
            result.is_error
            and args.base_version is not None
            and _refuses_base_version(_result_text(result))
        ):
            raise CliError(
                "the server does not know --base-version: it predates "
                "the push's base version (Trac /trac_mcp_server #292), "
                "so nothing was written. Deploy it, or push without "
                "--base-version",
                EXIT_TOOL_ERROR,
            )
        if (
            result.is_error
            and args.force
            and _refuses_force(_result_text(result))
        ):
            raise CliError(
                "the server does not know --force: it predates the "
                "exported-Markdown guard (Trac /trac_mcp_server #212) and "
                "does not refuse such a push either. Deploy it, or push "
                "without --force",
                EXIT_TOOL_ERROR,
            )
        if args.dry_run:
            # Nothing was stored: no version to read back.
            return _report_dry_run(result)
        rc = _report(result)
        if rc == EXIT_OK and _sc(result).get("readback_failed"):
            # Stored, but the new version could not be read back (Trac
            # /trac_mcp_server #140): not 1, which means nothing was
            # stored and invites a retry that writes the page twice.
            print(
                f"trac-mcp: wiki page '{args.page}' WAS stored, but its "
                "new version could not be read back -- do not retry the "
                f"write (exit {EXIT_STORED_INCOMPLETE})",
                file=sys.stderr,
            )
            return EXIT_STORED_INCOMPLETE
        if rc == EXIT_OK and _sc(result).get("possible_overwrite"):
            # Trac /trac_mcp_server #130: the write succeeded, so the exit
            # stays 0 -- a non-zero code would read as "not stored" and
            # invite a retry that writes the page again. The warning goes
            # to stderr, where a script that captures stdout still sees it.
            sc = _sc(result)
            intervening = sc.get("intervening_versions") or []
            if len(intervening) == 1:
                detail = (
                    f"version {intervening[0]} was most likely written "
                    "by someone else just before this push and replaced "
                    "by it; inspect it with the wiki_diff tool"
                )
            elif intervening:
                detail = (
                    f"versions {intervening[0]}-{intervening[-1]} were "
                    "most likely written by someone else just before "
                    "this push and replaced by it; inspect them with the "
                    "wiki_diff tool"
                )
            else:
                detail = (
                    "check the page's history with the wiki_get_history "
                    "tool"
                )
            print(
                f"trac-mcp: warning: possible overwrite on wiki page "
                f"'{args.page}' (stored as version {sc.get('version')}): "
                f"{detail}",
                file=sys.stderr,
            )
        return rc

    if cmd == "wiki-pull":
        _check_output_dir(args.file)
        arguments = {"page_name": args.page, "format": args.format}
        if args.page_version is not None:
            arguments["version"] = args.page_version
        link_rewrites = _link_rewrites_to_send(args)
        if link_rewrites is not None:
            arguments["link_rewrites"] = link_rewrites
        result = await call_tool(
            url,
            token,
            "wiki_file_pull",
            _with_instance(args, arguments),
        )
        if result.is_error:
            if args.format == "html" and _refuses_format_html(
                _result_text(result)
            ):
                raise CliError(
                    "the server does not know --format html: it predates "
                    "it (Trac /trac_mcp_server #211). Deploy it, or use "
                    "--format markdown|tracwiki",
                    EXIT_TOOL_ERROR,
                )
            if link_rewrites is not None and _refuses_link_rewrites(
                _result_text(result)
            ):
                raise CliError(
                    "the server does not know link_rewrites: it predates "
                    "link rewriting (Trac /trac_mcp_server #213). Deploy "
                    "it, or remove export.link_rewrites from the local "
                    "config / drop --link-map",
                    EXIT_TOOL_ERROR,
                )
            return _report(result)
        sc = result.structured_content or {}
        if (
            link_rewrites is not None
            and sc.get("link_rewrites_source") != "call"
        ):
            print(
                "trac-mcp: warning: the server did not confirm the "
                "link map was applied",
                file=sys.stderr,
            )
        text = _payload(result, "content")
        plan = None
        if args.assets is None:
            data = text.encode("utf-8")
            _write_bytes(args.file, data)
        else:
            # Every file is written to a temporary sibling first and
            # renamed into place at the end, the output last: a failed
            # fetch or write leaves neither assets nor the output file.
            scan = export_assets.scan_text(
                text, _pulled_instance(sc, text), args.format
            )
            with export_assets.AssetStage(
                scan,
                args.assets,
                None if args.file == "-" else args.file,
                args.assets_url,
            ) as stage:
                plan = await _localise_assets(
                    args, url, token, stage, text
                )
                data = plan.text.encode("utf-8")
                _commit_assets(args, stage, data)
        _say(
            args.file == "-",
            f"Pulled wiki page '{args.page}' (version {sc.get('version')}, "
            f"format={sc.get('format')}) to {args.file} ({len(data)} bytes)",
        )
        _say_instance(args.file == "-", result)
        # The translator's notes on what the Markdown lost or passed
        # through, and the version-pin warning (Trac /trac_mcp_server
        # #210): stderr, so a script that captures stdout still sees them.
        for warning in sc.get("warnings") or []:
            print(f"trac-mcp: warning: {warning}", file=sys.stderr)
        if plan is not None:
            for warning in plan.warnings:
                print(f"trac-mcp: warning: {warning}", file=sys.stderr)
            print(
                f"trac-mcp: {export_assets.summary(plan, args.assets)}",
                file=sys.stderr,
            )
        return EXIT_OK

    if cmd == "attach-put":
        realm, arguments = _attach_target(args)
        data = _read_bytes(args.file)
        filename = args.filename or (
            Path(args.file).name if args.file != "-" else None
        )
        if not filename:
            raise CliError(
                "--filename is required when reading stdin",
                EXIT_USAGE_ERROR,
            )
        arguments.update(
            {
                "filename": filename,
                "content_base64": base64.b64encode(data).decode(
                    "ascii"
                ),
                "replace": args.replace,
            }
        )
        if args.description:
            arguments["description"] = args.description
        result = await call_tool(
            url,
            token,
            f"{realm}_attachment_put",
            _with_instance(args, arguments),
        )
        return _report(result)

    if cmd == "attach-get":
        _check_output_dir(args.file)
        realm, arguments = _attach_target(args)
        arguments["filename"] = args.name
        result = await call_tool(
            url,
            token,
            f"{realm}_attachment_get",
            _with_instance(args, arguments),
        )
        if result.is_error:
            return _report(result)
        data = base64.b64decode(_payload(result, "content_base64"))
        _write_bytes(args.file, data)
        _say(
            args.file == "-",
            f"Downloaded attachment '{args.name}' to {args.file} "
            f"({len(data)} bytes)",
        )
        _say_instance(args.file == "-", result)
        return EXIT_OK

    raise CliError(f"unknown command {cmd}", EXIT_USAGE_ERROR)


def _report(result) -> int:
    text = _result_text(result)
    if result.is_error:
        print(text, file=sys.stderr)
        if text.lstrip().startswith(_OUTCOME_UNKNOWN_ERRORS):
            # Not 1, which means nothing was stored.
            return EXIT_SENT_OUTCOME_UNKNOWN
        return EXIT_TOOL_ERROR
    print(text)
    return EXIT_OK


def _say_instance(to_stderr: bool, result) -> None:
    line = _instance_line(_result_text(result))
    if line:
        _say(to_stderr, line)


def _detect_format(args: argparse.Namespace) -> int:
    """Runs locally: the same detection the server would apply."""
    text, encoding, filename = _read_text(args.file)
    fmt = detect_file_format(Path(filename or "stdin"), text)
    print(f"File: {args.file}\nFormat: {fmt}\nEncoding: {encoding}")
    return EXIT_OK


# ---------------------------------------------------------------------------
# Argument parsing and entry point
# ---------------------------------------------------------------------------


def _add_dry_run(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Run the server's link check and stop before writing: "
            "nothing is stored. Exit 0 the check passed, 1 it refused "
            "(printed as a refusal is), 6 it did not run (the server's "
            "gate is off or failed, or the server predates --dry-run), "
            "3 the connection failed. A pass says only that the link "
            "check passed, not that the write would succeed."
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trac-mcp",
        description=(
            "Push and pull wiki pages, attachments and ticket bodies "
            "(ticket-comment, ticket-comment-edit, ticket-describe, "
            "ticket-create, ticket-pull) "
            "between this machine and a trac-mcp-server over HTTP. "
            "Connects using --url, else the nearest .mcp.json's trac-http "
            "entry, else TRAC_MCP_URL. Exit codes: 0 ok, 1 the server "
            "refused, 2 usage, 3 cannot connect, 4 stored but not "
            "fully reported, 5 sent with no answer (may be stored), "
            "6 --dry-run's link check did not run (unchecked)."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"trac-mcp version {cli_version()}",
    )
    parser.add_argument(
        "--url", help="MCP endpoint URL, e.g. http://host:8091/mcp"
    )
    parser.add_argument(
        "--server",
        default=DEFAULT_SERVER,
        help=f".mcp.json server entry to use (default: {DEFAULT_SERVER})",
    )
    parser.add_argument(
        "--token-env",
        help="Environment variable holding the bearer token (default: the "
        f".mcp.json entry's own, else {DEFAULT_TOKEN_ENV})",
    )
    parser.add_argument(
        "--instance",
        help="Trac instance path, e.g. /auto_pm (default: the server's)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "wiki-push", help="Push a local file to a wiki page"
    )
    p.add_argument("page", help="Target wiki page name")
    p.add_argument("file", help="Local file to push ('-' for stdin)")
    p.add_argument(
        "--format",
        choices=["auto", "markdown", "tracwiki"],
        default="auto",
        help="Source format (default: auto, from extension then content)",
    )
    p.add_argument(
        "--flavor",
        choices=FLAVORS,
        default=DEFAULT_FLAVOR,
        help=(
            "Markdown flavour of the source: chatgpt converts ChatGPT's "
            "\\( \\) and \\[ \\] math, favicon citation residue and "
            "utm_* URL parameters; gemini rebuilds a copied Gemini "
            "page's code blocks, bullet characters and [N] (url) "
            "citations. Implies a Markdown source (--format auto is sent "
            "as markdown; --format tracwiki is a usage error). Sent only "
            "when not the default. Default: commonmark (no change)."
        ),
    )
    p.add_argument(
        "--encoding",
        metavar="CODEC",
        help=(
            "Decode FILE (or stdin) strictly as this Python text codec, "
            "e.g. cp1251, instead of detecting it; an unknown codec or "
            "a decode failure is a usage error and nothing is sent. "
            "The text is sent as UTF-8 content; a UTF-8 BOM is dropped "
            "either way. Default: detected, UTF-8 first."
        ),
    )
    p.add_argument("--comment", help="Change comment")
    p.add_argument(
        "--keep-frontmatter",
        action="store_true",
        help="Do not strip YAML frontmatter",
    )
    p.add_argument(
        "--target-cap",
        type=int,
        help="Max cross-instance link targets the write gate probes",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help=(
            "Push even if the file is Markdown exported from Trac "
            "(front matter carrying trac_page)"
        ),
    )
    p.add_argument(
        "--base-version",
        type=int,
        metavar="N",
        help=(
            "the page version this file was pulled at (wiki-pull "
            "reports it); the push is refused if the page has changed "
            "since"
        ),
    )
    _add_dry_run(p)

    p = sub.add_parser(
        "wiki-pull", help="Pull a wiki page to a local file"
    )
    p.add_argument("page", help="Wiki page name")
    p.add_argument("file", help="Local output file ('-' for stdout)")
    p.add_argument(
        "--format",
        choices=["markdown", "html", "tracwiki"],
        default="markdown",
        help=(
            "Output format (default: markdown; html is Trac's render "
            "as a complete minimal HTML document, with the hrefs of "
            "its links rewritten by --link-map and in-page anchors "
            "written #anchor; everything else is Trac's render "
            "unchanged)"
        ),
    )
    p.add_argument(
        "--page-version",
        type=int,
        help="Specific page version to pull",
    )
    p.add_argument(
        "--link-map",
        action="append",
        type=link_map_arg,
        default=None,
        metavar="FROM=TO",
        help=(
            "Rewrite the page's links: a link target starting with FROM "
            "has that prefix replaced by TO (longest FROM first; "
            "images are never rewritten; an in-page anchor is written "
            "#frag and never mapped). Repeatable. "
            "Replaces export.link_rewrites of .trac_mcp/config.yaml, "
            "which is sent when this is not given. Markdown and html "
            "(no effect with tracwiki)."
        ),
    )
    p.add_argument(
        "--assets",
        metavar="DIR",
        help=(
            "Download the Trac attachments the page references (markdown "
            "or html) into DIR and point their links at the local files. "
            "An attachment that does not exist keeps its links, with a "
            "warning."
        ),
    )
    p.add_argument(
        "--assets-url",
        metavar="PREFIX",
        help=(
            "With --assets: link the saved files as PREFIX/<path> (the URL "
            "they are served from) instead of by their relative path from "
            "FILE."
        ),
    )

    for name, helptext in (
        ("attach-put", "Upload a local file as an attachment"),
        ("attach-get", "Download an attachment to a local file"),
    ):
        p = sub.add_parser(name, help=helptext)
        target = p.add_mutually_exclusive_group(required=True)
        target.add_argument("--ticket", type=int, help="Ticket number")
        target.add_argument("--page", help="Wiki page name")
        if name == "attach-put":
            p.add_argument(
                "file", help="Local file to upload ('-' for stdin)"
            )
            p.add_argument(
                "--filename",
                help="Attachment name (default: the file's basename)",
            )
            p.add_argument(
                "--description", help="Attachment description"
            )
            p.add_argument(
                "--replace",
                action="store_true",
                help="Overwrite an existing attachment of the same name",
            )
        else:
            p.add_argument("name", help="Attachment filename")
            p.add_argument(
                "file", help="Local output file ('-' for stdout)"
            )

    for name, helptext in (
        ("ticket-comment", "Add a comment to a ticket from a file"),
        (
            "ticket-describe",
            "Replace a ticket's description from a file",
        ),
    ):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("ticket", type=int, help="Ticket number")
        p.add_argument(
            "file",
            help="Local TracWiki file ('-' for stdin), sent verbatim",
        )
        p.add_argument(
            "--base-ts",
            help="Change token to lock against (default: the ticket's "
            "current _ts, read just before the write)",
        )
        if name == "ticket-comment":
            p.add_argument(
                "--reply-to",
                type=int,
                help="Comment number to reply to (quotes it)",
            )
        _add_dry_run(p)

    p = sub.add_parser(
        "ticket-comment-edit",
        help="Replace an existing ticket comment from a file",
    )
    p.add_argument("ticket", type=int, help="Ticket number")
    p.add_argument("cnum", type=int, help="Comment number to replace")
    p.add_argument(
        "file",
        help="Local TracWiki file ('-' for stdin), sent verbatim",
    )
    p.add_argument(
        "--base-ts",
        help="Change token to lock against (default: the ticket's "
        "current _ts, read just before the write)",
    )
    p.add_argument(
        "--expect-file",
        metavar="PATH",
        help="Refuse unless comment CNUM's stored body equals this file "
        "(line endings folded to LF; covers an edit made in the web UI "
        "since you read it). '-' for stdin, unless FILE is '-'",
    )
    _add_dry_run(p)

    p = sub.add_parser(
        "ticket-create",
        help="Create a ticket whose description comes from a file",
    )
    p.add_argument("--summary", required=True, help="Ticket title")
    p.add_argument(
        "--description-file",
        required=True,
        help="Local TracWiki file ('-' for stdin), sent verbatim",
    )
    for flag in (
        "type",
        "component",
        "keywords",
        "owner",
        "priority",
        "milestone",
    ):
        p.add_argument(f"--{flag}", help=f"Ticket {flag}")
    _add_dry_run(p)

    p = sub.add_parser(
        "ticket-pull",
        help="Write a ticket's description (or one comment) to a file",
    )
    p.add_argument("ticket", type=int, help="Ticket number")
    p.add_argument("file", help="Local output file ('-' for stdout)")
    p.add_argument(
        "--comment",
        type=int,
        help="Pull this comment's body instead of the description",
    )

    p = sub.add_parser(
        "detect-format",
        help="Detect Markdown vs TracWiki locally (no server call)",
    )
    p.add_argument("file", help="Local file ('-' for stdin)")
    return parser


def _root_cause(exc: BaseException) -> BaseException:
    """The SDK's transport runs in anyio task groups, so a 401 or a
    refused connection arrives wrapped in ExceptionGroups. Unwrap to the
    first leaf -- the exception that actually says what went wrong."""
    # Duck-typed: anything carrying ``exceptions`` is unwrapped.
    while True:
        inner = getattr(exc, "exceptions", None)
        if not inner:
            return exc
        exc = inner[0]


def _describe(exc: BaseException) -> str:
    import httpx2

    if isinstance(exc, httpx2.HTTPStatusError):
        status = exc.response.status_code
        hint = {
            401: " -- the bearer token was missing or rejected",
            403: " -- the server or a proxy refused this client",
            404: " -- wrong URL path? (the endpoint is usually /mcp)",
            413: " -- the request body is over the server's or a proxy's"
            " limit (max_inline_bytes / client_max_body_size)",
        }.get(status, "")
        return f"HTTP {status} {exc.response.reason_phrase}{hint}"
    if isinstance(exc, httpx2.ConnectError):
        return f"cannot connect ({exc})"
    return f"{type(exc).__name__}: {exc}"


def _refused_before_processing(exc: BaseException) -> bool:
    """Whether ``exc`` is the server or a proxy refusing a request
    outright (HTTP 401, 403, 404 or 413), so the request was not processed and
    nothing was stored. Any other failure, a 502 or 504 included, may
    follow the daemon having processed it."""
    import httpx2

    return isinstance(
        exc, httpx2.HTTPStatusError
    ) and exc.response.status_code in (401, 403, 404, 413)


def main(
    argv: list[str] | None = None,
    cwd: Path | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    try:
        _check_assets_args(args)
        _check_flavor_args(args)
        _check_base_version_args(args)
        if args.command == "detect-format":
            return _detect_format(args)
        url, token, where = resolve_endpoint(
            args,
            cwd or Path.cwd(),
            os.environ if environ is None else environ,
            home,
        )
        if token is None:
            # --url and TRAC_MCP_URL take the token from the environment;
            # an .mcp.json entry takes it from its own headers.
            reason = (
                f"{DEFAULT_TOKEN_ENV} is unset"
                if where in (WHERE_URL_FLAG, WHERE_URL_ENV)
                else f"{where} supplies no Authorization header"
            )
            print(
                f"trac-mcp: no bearer token sent ({reason})",
                file=sys.stderr,
            )
        state = _WriteState()
        reset = _write_state.set(state)
        try:
            return asyncio.run(_run(args, url, token))
        except Exception as e:  # transport, HTTP status, protocol
            cause = _root_cause(e)
            if isinstance(cause, CliError):
                raise cause from None
            failure = f"call to {url} (from {where}) failed: {_describe(cause)}"
            if state.sent and not (
                state.in_flight and _refused_before_processing(cause)
            ):
                raise CliError(
                    f"{failure}. The write was sent and no answer came "
                    "back, or it could not be reported, so it may be "
                    "stored: check before retrying "
                    f"(exit {EXIT_SENT_OUTCOME_UNKNOWN})",
                    EXIT_SENT_OUTCOME_UNKNOWN,
                ) from None
            raise CliError(failure, EXIT_CONNECT_ERROR) from None
        finally:
            _write_state.reset(reset)
    except CliError as e:
        print(f"trac-mcp: {e}", file=sys.stderr)
        return e.code


def run() -> None:
    """Console-script entry point."""
    sys.exit(main())


if __name__ == "__main__":
    run()
