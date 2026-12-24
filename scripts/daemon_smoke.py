#!/usr/bin/env python3
"""Smoke-test a DEPLOYED trac-mcp-server daemon (Trac #161).

``ci-live.sh --daemon <url>`` runs this instead of the in-process live
suite. The in-process suite imports the checkout's own code and builds its
own app, so it cannot see what only the deployed daemon has: the FreeBSD
wheels it actually installed (``constraints/deploy.txt``), the config it
actually ships, its rc script and its environment. This script talks to
the daemon over HTTP, as a client would, and checks that the daemon is up,
enforces its token, lists every tool this checkout defines, and can read,
write and edit on the test instance. The version string is the same on
every commit, so what says WHICH commit is running is the ``release`` in
the ``/healthz`` body: the wheel's build stamps the commit it was built
from (``setup.py``, Trac #170). With ``--expect-sha`` check 1 compares
it, so a stale install is caught -- for a release built from a source
checkout. A build with no checkout behind it (an sdist, an editable
install) reports ``unknown`` and fails ``--expect-sha``, as does a build
made from a tree with uncommitted changes to tracked files (``-dirty``)
and a daemon too old to report a release at all. Without
``--expect-sha`` the release is only shown. Check 3 proves only that the
daemon lists every tool this checkout defines, so without
``--expect-sha`` a same-toolset stale install is not detectable.

The daemon must be started WITHOUT a permissions file. One started with
``--permissions-file`` filters its tool list, so check 3 fails on every
tool the file leaves out, by design; a permission-restricted daemon is
unsupported and there is no flag for it.

Usage:

    TRAC_MCP_AUTH_TOKEN_STAGE=... python scripts/daemon_smoke.py URL
    python scripts/daemon_smoke.py URL --token-env OTHER_VAR
    python scripts/daemon_smoke.py URL --instance /other --allow-instance-writes
    python scripts/daemon_smoke.py URL --expect-sha SHA
    python scripts/daemon_smoke.py URL --modern
    python scripts/daemon_smoke.py http://public-host:8092 --allow-http

``http://`` is accepted only for ``localhost``, a loopback address or an
RFC 1918, link-local or unique-local IP literal (the bearer token is sent in the clear);
any other ``http://`` host is refused (exit 2, NOT RUN, before any network
call) unless ``--allow-http`` is given. ``https://`` is never refused.

``--expect-sha SHA`` (7 to 40 lowercase hex characters, a commit sha or
its prefix) makes check 1 fail unless ``/healthz`` reports a clean
release starting with SHA; anything else is refused before any network
call (exit 2, NOT RUN).

``--modern`` runs checks 3-6 over protocol 2026-07-28, which the daemon
serves only with ``server.modern_protocol`` on; against one with it off
check 3 fails, with no fallback to the older protocol.

``URL`` is the daemon's base (``http://host:8092``); a trailing ``/mcp`` or
``/`` is accepted and removed. Checks run in order and stop at the first
failure, one ``PASS <n> <name>`` / ``FAIL <n> <name>: <reason>`` line each:

  1 healthz        GET /healthz is 200 with "status": "ok"; shows its
                   "release"; with --expect-sha that must be the commit
  2 auth_enforced  POST /mcp with no Authorization is 401
  3 tools          initialize + tools/list; every tool this checkout
                   defines is listed by the daemon (with --modern,
                   server/discover must negotiate 2026-07-28 in place of
                   initialize)
  4 read           wiki_get WikiStart on the test instance
  5 write_read     write Smoke/DaemonSmoke with a fresh nonce, read it
                   back, compare byte for byte
  6 comment_plugin post a comment on the smoke ticket, edit it, see the
                   edit in ticket_comment_history, then delete the
                   comment so the reused ticket does not grow (needs the
                   tracrpc_comment plugin on the daemon's Trac, and a
                   token whose Trac user may delete comments)

Checks 4-6 pass ``instance=<--instance>`` (default ``/trac_test``) on
EVERY tool call, never relying on the daemon's default, which on the
shared daemon is a production store. Each result's reported instance must
equal the requested one, or the check fails. Checks 5 and 6 WRITE there, so
an ``--instance`` other than ``/trac_test`` is refused (exit 2, NOT RUN)
unless ``--allow-instance-writes`` is also given.

Exit codes are the three-state contract of ``Rules/testing/
ExitCodeContractHasThreeStates``:

  0  every check passed
  1  a check ran and failed: the daemon answered, and the answer was
     wrong (a wrong release, auth not enforced, a tool missing, a read or
     write failing)
  2  could not run: the token variable is unset or empty, the URL is
     malformed, an ``http://`` URL to a host that is not local or on a LAN
     was not allowed with ``--allow-http``, a write target other than /trac_test was not explicitly
     allowed, --expect-sha is not 7 to 40 lowercase hex characters, or a
     module the checks need (httpx2, the MCP SDK, this
     checkout's trac_mcp_server) cannot be imported. Decided before any
     network call, and says so ("NOT RUN"). Also 2, after the attempt: the
     daemon cannot be reached at all -- check 1's GET /healthz is refused,
     its host does not resolve, or it times out (``FAIL 1 healthz: cannot
     reach the daemon: ...``, then ``DAEMON SMOKE NOT RUN at check 1``).
     Nothing answered, so there is no verdict on the release. Once
     /healthz has answered, a connection failure in a later check is 1.

The token is never printed. It is sent only as a bearer header; every
message built from an exception or a server reply passes through
``scrub`` first (the token itself, ``Authorization:`` header values and
token-shaped ``Bearer`` values).
"""

import argparse
import asyncio
import importlib
import ipaddress
import logging
import os
import re
import sys
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

# ``python scripts/daemon_smoke.py`` puts scripts/, not src/, on sys.path,
# so trac_mcp_server would come from the editable install -- the MAIN
# checkout's src/, whichever worktree this script was run from. Check 3
# compares the daemon against this checkout's tool list, so this
# checkout's src/ goes first, before anything imports trac_mcp_server.
_SRC = str(Path(__file__).resolve().parent.parent / "src")
if sys.path[:1] != [_SRC]:
    sys.path.insert(0, _SRC)

DEFAULT_TOKEN_ENV = "TRAC_MCP_AUTH_TOKEN_STAGE"
# Checks 4-6 read and write here, never at the daemon's default instance.
DEFAULT_INSTANCE = "/trac_test"
_INSTANCE_NAME = re.compile(r"/[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_EXPECT_SHA = re.compile(r"[0-9a-f]{7,40}\Z")
EXIT_PASSED = 0
EXIT_FAILED = 1
EXIT_NOT_RUN = 2

WIKI_PAGE = "Smoke/DaemonSmoke"
TICKET_SUMMARY = "ci-live.sh --daemon smoke ticket"
TICKET_SEARCH = f"summary~={TICKET_SUMMARY}&status!=closed"
MODERN_PROTOCOL = "2026-07-28"

HTTP_TIMEOUT = 15.0
# One MCP call. A tool call that reaches Trac and back is seconds, so a
# call still pending after this is a finding, not a slow day.
CALL_TIMEOUT = 120.0
# initialize + tools/list: a daemon that cannot do these in this long is
# not serving MCP, whatever else it answers.
INIT_TIMEOUT = 30.0

_NOT_RUN_TAIL = "this is not a passing result"
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


class CheckFailed(Exception):
    """A check's verdict: the reason is the message."""


class DaemonUnreachable(CheckFailed):
    """Check 1 got no answer at all (refused, unresolvable, timed out):
    there is no verdict, so the run is NOT RUN (exit 2), not FAILED."""


# ---------------------------------------------------------------------------
# Pure helpers (unit tested)
# ---------------------------------------------------------------------------


def normalise_base(url: str) -> str:
    """The daemon base URL from what the operator typed.

    ``http://h:8092``, ``http://h:8092/``, ``http://h:8092/mcp`` and
    ``http://h:8092/mcp/`` all give ``http://h:8092``. Raises ``ValueError``
    for anything that is not an http(s) URL with a host, and never puts the
    rejected text in the message: a URL can carry a secret.
    """
    text = (url or "").strip()
    try:
        parts = urlsplit(text)
        hostname = parts.hostname
        parts.port  # noqa: B018 -- raises ValueError on a bad port
    except ValueError:
        raise ValueError("it does not parse as a URL") from None
    if parts.scheme not in ("http", "https"):
        raise ValueError("it must start with http:// or https://")
    if not hostname:
        raise ValueError("it has no host")
    if parts.username or parts.password:
        raise ValueError("it must not carry credentials")
    if parts.query or parts.fragment:
        raise ValueError("it must not have a query or fragment")
    path = parts.path.rstrip("/")
    if path.endswith("/mcp"):
        path = path[: -len("/mcp")]
    return f"{parts.scheme}://{parts.netloc}{path.rstrip('/')}"


# Private ranges are built at runtime: no tracked file may carry one
# as a literal (tests/test_no_internal_names.py).
# An explicit list, not ipaddress's is_private / is_link_local: on 3.12
# is_private is also True for 2002::/16 (6to4), 2001::/32 (Teredo),
# 198.18.0.0/15 and other ranges that are not a LAN.
_LAN_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "10." + "0.0.0/8",
        "172." + "16.0.0/12",
        "192." + "168.0.0/16",
        "169.254.0.0/16",
        "fc00::/7",
        "fe80::/10",
    )
)


def http_refusal(base: str, allow_http: bool) -> str | None:
    """Why ``base`` may not be used, or None.

    The bearer token goes in the clear over ``http://``, so plain http is
    accepted only for ``localhost``, a loopback address, or an IP literal
    in RFC 1918 (10/8, 172.16/12, 192.168/16), 169.254/16, fc00::/7 or
    fe80::/10 (an IPv4-mapped IPv6 address is judged by its IPv4 part) (a daemon on the LAN, or a jail reached
    directly). Any other ``http://`` host, a DNS name included, is refused
    unless ``allow_http`` (``--allow-http``) says that is intended.
    ``https://`` is never refused here. The message does not repeat the
    URL: it can carry a secret.
    """
    parts = urlsplit(base)
    if parts.scheme != "http" or allow_http:
        return None
    host = parts.hostname or ""
    if host.lower() == "localhost":
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if (
            isinstance(address, ipaddress.IPv6Address)
            and address.ipv4_mapped
        ):
            address = address.ipv4_mapped
        if address.is_loopback or any(
            address in net for net in _LAN_NETWORKS
        ):
            return None
    return (
        "the daemon URL is http:// to a host that is not localhost, a "
        "loopback address or a LAN IP address (RFC 1918, link-local or "
        "unique-local), so the "
        "bearer token would cross the network in the clear; use https://, "
        "or pass --allow-http to say that is intended"
    )


def instance_refusal(instance: str, allow_writes: bool) -> str | None:
    """Why ``instance`` may not be the smoke's write target, or None.

    The smoke writes a wiki page and a ticket there, so anything but the
    test instance has to be a deliberate act, and a value that is no
    instance path is refused outright.
    """
    if not _INSTANCE_NAME.match(instance or ""):
        return (
            "--instance must be an instance path such as /trac_test "
            "(one leading slash, no further slashes)"
        )
    if instance != DEFAULT_INSTANCE and not allow_writes:
        return (
            f"--instance {instance} is not {DEFAULT_INSTANCE}, and "
            "checks 5 and 6 write a wiki page and a ticket there; "
            "pass --allow-instance-writes to say that is intended"
        )
    return None


def validate_expect_sha(value: str) -> str:
    """``--expect-sha`` as given when it is 7 to 40 lowercase hex
    characters, else ``ValueError``: fewer than 7 does not name one
    commit, and the daemon reports lowercase."""
    if not _EXPECT_SHA.match(value or ""):
        raise ValueError(
            "--expect-sha must be 7 to 40 lowercase hex characters "
            "(a commit sha or its prefix)"
        )
    return value


def check_release(release: object, expect_sha: str | None) -> str:
    """Judge the ``release`` /healthz reported; the PASS detail, or
    ``CheckFailed``.

    Without ``expect_sha`` (``None``) anything passes and the reported
    value is the detail (``none reported`` for an older daemon whose
    /healthz has no ``release`` key). With it, the release must be
    present, not ``unknown``, not ``-dirty``, and start with
    ``expect_sha``. An ``expect_sha`` that is not 7 to 40 lowercase hex
    characters, ``""`` included, is ``ValueError``: it would otherwise
    match every release.
    """
    if expect_sha is not None:
        validate_expect_sha(expect_sha)
    reported = "none reported" if release is None else str(release)[:80]
    if expect_sha is None:
        return f"release {reported}"
    if (
        not isinstance(release, str)
        or release == "unknown"
        or release.endswith("-dirty")
        or not release.startswith(expect_sha)
    ):
        raise CheckFailed(
            f"release {reported} is not the expected {expect_sha}"
        )
    return f"release {release} matches expected {expect_sha}"


def compare_tools(
    checkout: Iterable[str], daemon: Iterable[str]
) -> tuple[list[str], list[str]]:
    """``(missing, extra)``: checkout tools the daemon does not list, and
    daemon tools the checkout does not define. Both sorted."""
    mine = set(checkout)
    theirs = set(daemon)
    return sorted(mine - theirs), sorted(theirs - mine)


def checkout_tool_names() -> set[str]:
    """Every tool name this checkout's server registers.

    Taken from the same specs ``server.main`` registers (``ping`` plus
    ``ALL_SPECS``), not from a list written here, so a tool added to the
    checkout is expected on the daemon without touching this script.
    """
    from trac_mcp_server.mcp.server import PING_SPEC
    from trac_mcp_server.mcp.tools import ALL_SPECS

    return {spec.tool.name for spec in [PING_SPEC, *ALL_SPECS]}


_AUTH_HEADER = re.compile(
    r"(?i)\b(authorization)(\s*[:=]\s*)(?:(?:bearer|basic|token)\s+)?\S+"
)
# A bearer VALUE: token-shaped and long. Not the word "bearer" followed by
# anything (this script's own "its bearer token"), nor ``Bearer realm=``.
_BEARER_VALUE = re.compile(
    r"(?i)\b(bearer)\s+(?!realm=)[A-Za-z0-9._~+/=-]{16,}"
)


def scrub(text: str, token: str | None) -> str:
    """``text`` with the token, an ``Authorization:`` header value and any
    token-shaped bearer value blotted out.

    The token is replaced literally, wherever it sits.
    """
    if token:
        text = text.replace(token, "***")
    text = _AUTH_HEADER.sub(r"\1\2***", text)
    return _BEARER_VALUE.sub(r"\1 ***", text)


def _flatten(exc: BaseException) -> list[BaseException]:
    inner = getattr(exc, "exceptions", None)
    if not inner:
        return [exc]
    leaves: list[BaseException] = []
    for item in inner:
        leaves.extend(_flatten(item))
    return leaves


def describe_exception(exc: BaseException, token: str | None) -> str:
    """One scrubbed line for an exception, task-group wrappers unwrapped.

    The type name leads, because ``str()`` of a bare ``ConnectError`` or
    ``TimeoutError`` can be empty.
    """
    seen: list[str] = []
    for leaf in _flatten(exc):
        text = f"{type(leaf).__name__}: {leaf}".rstrip(": ")
        if text not in seen:
            seen.append(text)
    line = " | ".join(seen).replace("\n", " ")
    line = scrub(line, token)
    return line if len(line) <= 300 else line[:297] + "..."


def make_nonce() -> str:
    """A value no other run has written: uuid4 plus a UTC stamp.

    The stamp has no colons, so the page body and ticket comment built
    from it carry nothing Trac could read as a link prefix.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{uuid.uuid4()}-{stamp}"


def smoke_page_body(nonce: str) -> str:
    """The TracWiki written to ``Smoke/DaemonSmoke``. No trailing newline
    and no link syntax: the comparison is exact and the write gate probes
    links."""
    return (
        "= Daemon smoke =\n"
        "\n"
        "Written by `scripts/daemon_smoke.py` (ci-live.sh --daemon). "
        "Safe to overwrite.\n"
        "\n"
        f"Nonce {nonce}"
    )


def first_difference(sent: str, stored: str) -> str:
    """Where two strings first differ, for a mismatch message."""
    offset = 0
    for a, b in zip(sent, stored, strict=False):
        if a != b:
            break
        offset += 1
    return (
        f"first difference at offset {offset} "
        f"(wrote {len(sent)} chars, read back {len(stored)})"
    )


def _result_text(result) -> str:
    return "\n".join(
        block.text
        for block in (result.content or [])
        if getattr(block, "type", None) == "text"
    )


def _error_line(result) -> str:
    """The first line of an error result's text."""
    text = _result_text(result).strip()
    return text.splitlines()[0] if text else "(no text)"


_ERROR_KIND = re.compile(r"^Error \((\w+)\)")


def _error_kind(result) -> str | None:
    """The ``not_found`` / ``server_error`` / ... of an error result.

    ``build_error_response`` (tools/errors.py) writes ``Error (<kind>):
    <message>`` as the first line and sets no structured content.
    """
    match = _ERROR_KIND.match(_error_line(result))
    return match.group(1) if match else None


def _structured(result) -> dict:
    data = getattr(result, "structured_content", None)
    return data if isinstance(data, dict) else {}


def _plugin_missing(result) -> bool:
    text = _result_text(result).lower()
    return any(
        marker in text
        for marker in (
            "method_not_available",
            "methodnotfound",
            "tracrpc_comment",
        )
    )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


class Reporter:
    """One line per check on stdout; scrubs everything it prints."""

    def __init__(self, token: str, out=None):
        self._token = token
        self._out = out or sys.stdout

    def _line(self, text: str) -> None:
        print(scrub(text, self._token), file=self._out, flush=True)

    def passed(self, n: int, name: str, detail: str = "") -> None:
        self._line(
            f"PASS {n} {name}" + (f" ({detail})" if detail else "")
        )

    def failed(self, n: int, name: str, reason: str) -> None:
        self._line(f"FAIL {n} {name}: {reason}")

    def note(self, text: str) -> None:
        self._line(f"NOTE {text}")

    def final(self, text: str) -> None:
        self._line(text)


# ---------------------------------------------------------------------------
# Checks 1-2: raw HTTP
# ---------------------------------------------------------------------------


async def check_healthz(
    base: str, expect_sha: str | None = None
) -> str:
    import httpx2

    try:
        async with httpx2.AsyncClient(timeout=HTTP_TIMEOUT) as http:
            response = await http.get(f"{base}/healthz")
    except (httpx2.ConnectError, httpx2.TimeoutException) as exc:
        # ConnectError covers a refused connection and a DNS failure;
        # TimeoutException a connect, read or pool timeout. Any other
        # transport error means something answered, and stays a FAIL.
        raise DaemonUnreachable(
            "cannot reach the daemon: " + describe_exception(exc, None)
        ) from None
    if response.status_code != 200:
        raise CheckFailed(
            f"GET /healthz answered {response.status_code}"
        )
    try:
        body = response.json()
    except ValueError:
        raise CheckFailed("GET /healthz did not return JSON") from None
    if not isinstance(body, dict) or body.get("status") != "ok":
        raise CheckFailed(
            f"GET /healthz returned {str(body)[:80]}, "
            'expected {"status": "ok", ...}'
        )
    return check_release(body.get("release"), expect_sha)


_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "daemon-smoke", "version": "0"},
    },
}


async def check_auth_enforced(base: str) -> str:
    import httpx2

    async with httpx2.AsyncClient(timeout=HTTP_TIMEOUT) as http:
        response = await http.post(
            f"{base}/mcp",
            json=_INITIALIZE,
            headers={
                "Accept": "application/json, text/event-stream",
            },
        )
    if response.status_code != 401:
        raise CheckFailed(
            "POST /mcp with no Authorization answered "
            f"{response.status_code}, expected 401 -- the daemon is "
            "not enforcing its bearer token"
        )
    return ""


# ---------------------------------------------------------------------------
# Checks 3-6: over an MCP session. ``session`` needs only the
# ``call_tool(name, arguments)`` coroutine, so tests drive them with a
# stand-in.
# ---------------------------------------------------------------------------


async def check_tools(session, init, reporter: Reporter) -> str:
    server = init.server_info
    listed = await session.list_tools()
    daemon_names = [tool.name for tool in listed.tools]
    missing, extra = compare_tools(checkout_tool_names(), daemon_names)
    if missing:
        raise CheckFailed(
            f"the daemon (server {server.name} {server.version}) does "
            f"not list {len(missing)} tool(s) this checkout defines: "
            + ", ".join(missing)
        )
    if extra:
        reporter.note(
            f"{len(extra)} tool(s) on the daemon this checkout does "
            "not define: " + ", ".join(extra)
        )
    return (
        f"server {server.name} {server.version}, "
        f"{len(daemon_names)} tools"
    )


_INSTANCE_LINE = re.compile(r"^\[instance: (\S+) \((\w+)\)\]$")


def answered_instance(result) -> tuple[str | None, str | None]:
    """``(instance, source)`` a tool result says answered it.

    Every result carries them (``tools/instance_echo.py``): in
    ``structuredContent`` when the handler returned a dict, and always as a
    final ``[instance: /x (explicit)]`` text block. ``(None, None)`` when
    neither is there.
    """
    data = _structured(result)
    if isinstance(data.get("instance"), str):
        return data["instance"], data.get("instance_source")
    for line in reversed(_result_text(result).splitlines()):
        match = _INSTANCE_LINE.match(line.strip())
        if match:
            return match.group(1), match.group(2)
    return None, None


class Scoped:
    """A session that sends ``instance=<instance>`` on EVERY tool call and
    checks, on every result, that the instance that answered is the one
    asked for.

    Checks 4-6 read and WRITE. Without ``instance`` a call goes to the
    daemon's default, which on the shared daemon is a production store
    (``/auto_pm``), so the argument is added here, at the one place every
    call passes through, and an answer from anywhere else fails the check.
    """

    def __init__(self, session, instance: str):
        self._session = session
        self.instance = instance

    async def call_tool(self, name, arguments):
        result = await self._session.call_tool(
            name, {**arguments, "instance": self.instance}
        )
        answered, source = answered_instance(result)
        if answered is None and result.is_error:
            # An error that reached no instance (unknown_instance, an SDK
            # schema error) carries no echo. Still a failure, but the
            # server's own error is the finding, not the missing echo.
            raise CheckFailed(
                f"{name} returned an error before reaching "
                f"{self.instance}: {_error_line(result)}"
            )
        if answered is None:
            raise CheckFailed(
                f"{name} did not report which instance answered, so "
                f"{self.instance} cannot be confirmed"
            )
        if (
            answered.rstrip("/") != self.instance
            or source != "explicit"
        ):
            raise CheckFailed(
                f"{name} was sent instance={self.instance} but the "
                f"answer came from {answered} ({source})"
            )
        return result


async def check_read(session) -> str:
    result = await session.call_tool(
        "wiki_get", {"page_name": "WikiStart"}
    )
    if result.is_error:
        raise CheckFailed(
            f"wiki_get WikiStart returned an error: {_error_line(result)}"
        )
    data = _structured(result)
    content = data.get("content")
    if not isinstance(content, str):
        content = _result_text(result)
    if not content.strip():
        raise CheckFailed("wiki_get WikiStart returned empty content")
    return (
        f"WikiStart v{data.get('version', '?')}, {len(content)} chars, "
        f"instance {data.get('instance', 'not reported')}"
    )


async def _write_smoke_page(session, body: str) -> None:
    """wiki_update the smoke page, or wiki_create it when absent. One
    retry: a concurrent run can create it, or move its version, between
    our read and our write."""
    last = ""
    for _attempt in range(2):
        current = await session.call_tool(
            "wiki_get", {"page_name": WIKI_PAGE}
        )
        if current.is_error and _error_kind(current) != "not_found":
            # Only a missing page is "create it": a permission, server or
            # connection error is a finding, not licence to write.
            raise CheckFailed(
                f"wiki_get {WIKI_PAGE} returned an error: "
                f"{_error_line(current)}"
            )
        if current.is_error:
            created = await session.call_tool(
                "wiki_create",
                {
                    "page_name": WIKI_PAGE,
                    "content": body,
                    "comment": "daemon smoke",
                },
            )
            if not created.is_error:
                return
            last = f"wiki_create: {_error_line(created)}"
            continue
        version = _structured(current).get("version")
        if not isinstance(version, int) or version < 1:
            raise CheckFailed(
                f"wiki_get {WIKI_PAGE} reported no usable version "
                f"({version!r})"
            )
        updated = await session.call_tool(
            "wiki_update",
            {
                "page_name": WIKI_PAGE,
                "content": body,
                "version": version,
                "comment": "daemon smoke",
            },
        )
        if not updated.is_error:
            return
        last = f"wiki_update: {_error_line(updated)}"
        if "version_conflict" not in last:
            break
    raise CheckFailed(f"could not write {WIKI_PAGE}: {last}")


async def check_write_read(session) -> str:
    body = smoke_page_body(make_nonce())
    await _write_smoke_page(session, body)
    back = await session.call_tool("wiki_get", {"page_name": WIKI_PAGE})
    if back.is_error:
        raise CheckFailed(
            f"wiki_get {WIKI_PAGE} after the write returned an error: "
            f"{_error_line(back)}"
        )
    data = _structured(back)
    stored = data.get("content")
    if stored != body:
        if not isinstance(stored, str):
            raise CheckFailed(
                f"wiki_get {WIKI_PAGE} returned no content to compare"
            )
        raise CheckFailed(
            f"{WIKI_PAGE} reads back differently from what was "
            f"written: {first_difference(body, stored)} (another run "
            "writing the same page at the same moment would do this "
            "too)"
        )
    return f"{WIKI_PAGE} v{data.get('version', '?')}, {len(body)} chars"


async def _find_or_create_ticket(session) -> tuple[int, str]:
    found = await session.call_tool(
        "ticket_search", {"query": TICKET_SEARCH, "max_results": 100}
    )
    if found.is_error:
        raise CheckFailed(f"ticket_search: {_error_line(found)}")
    tickets = _structured(found).get("tickets")
    if not isinstance(tickets, list):
        raise CheckFailed(
            "ticket_search returned no structured ticket list"
        )
    for ticket in tickets:
        summary = str(ticket.get("summary", ""))
        if summary.startswith(TICKET_SUMMARY):
            return int(ticket["id"]), "found"
    failed_ids = _structured(found).get("failed_ids") or []
    if failed_ids:
        # tickets that matched but did not load: the smoke ticket may be
        # one of them, and creating now would duplicate it
        raise CheckFailed(
            "ticket_search could not load "
            + ", ".join(f"#{tid}" for tid in failed_ids)
            + ", so the smoke ticket may exist; not creating a second "
            "one"
        )
    created = await session.call_tool(
        "ticket_create",
        {
            "summary": f"{TICKET_SUMMARY} (do not close)",
            "description": (
                "Written by `scripts/daemon_smoke.py` (run through "
                "ci-live.sh --daemon) to exercise comment post, edit "
                "and history on a deployed daemon. Each run adds a "
                "comment here. Do not close it: the next run reuses "
                "it."
            ),
            "ticket_type": "task",
            "owner": "agent_rpc",
        },
    )
    if created.is_error:
        raise CheckFailed(f"ticket_create: {_error_line(created)}")
    match = re.search(r"Created ticket #(\d+)", _result_text(created))
    if match is None:
        raise CheckFailed(
            "ticket_create did not say which ticket it created: "
            + _error_line(created)
        )
    return int(match.group(1)), "created"


async def _ticket_ts(session, ticket_id: int) -> str:
    got = await session.call_tool(
        "ticket_get",
        {"ticket_id": ticket_id, "include_comments": False},
    )
    if got.is_error:
        raise CheckFailed(
            f"ticket_get #{ticket_id}: {_error_line(got)}"
        )
    ts = _structured(got).get("_ts")
    if not ts:
        raise CheckFailed(f"ticket_get #{ticket_id} returned no _ts")
    return str(ts)


async def check_comment_plugin(session) -> str:
    plugin_message = (
        "tracrpc_comment plugin not loaded on the daemon's Trac"
    )
    ticket_id, how = await _find_or_create_ticket(session)

    first = f"daemon smoke comment, nonce {make_nonce()}"
    posted = await session.call_tool(
        "ticket_update",
        {
            "ticket_id": ticket_id,
            "comment": first,
            "base_ts": await _ticket_ts(session, ticket_id),
        },
    )
    if posted.is_error:
        raise CheckFailed(
            f"ticket_update #{ticket_id}: {_error_line(posted)}"
        )
    data = _structured(posted)
    cnum = data.get("comment_number")
    if not isinstance(cnum, int) or cnum < 1:
        raise CheckFailed(
            f"ticket_update #{ticket_id} did not report the number of "
            f"the comment it posted (comment_number={cnum!r})"
        )
    if data.get("comment_stored_matches") is False:
        raise CheckFailed(
            f"comment {cnum} on #{ticket_id} was stored differently "
            "from the text sent"
        )

    # ticket_update returns the new change token; ask ticket_get only if
    # it did not.
    new_ts = data.get("_ts")
    if not isinstance(new_ts, str) or not new_ts:
        new_ts = await _ticket_ts(session, ticket_id)
    second = f"daemon smoke comment, edited, nonce {make_nonce()}"
    edited = await session.call_tool(
        "ticket_comment_edit",
        {
            "ticket_id": ticket_id,
            "cnum": cnum,
            "comment": second,
            "base_ts": new_ts,
        },
    )
    if edited.is_error:
        if _plugin_missing(edited):
            raise CheckFailed(plugin_message)
        raise CheckFailed(
            f"ticket_comment_edit #{ticket_id} comment {cnum}: "
            f"{_error_line(edited)}"
        )

    history = await session.call_tool(
        "ticket_comment_history", {"ticket_id": ticket_id, "cnum": cnum}
    )
    if history.is_error:
        if _plugin_missing(history):
            raise CheckFailed(plugin_message)
        raise CheckFailed(
            f"ticket_comment_history #{ticket_id} comment {cnum}: "
            f"{_error_line(history)}"
        )
    text = _result_text(history)
    counted = re.search(r"(\d+) revision\(s\)", text)
    revisions = int(counted.group(1)) if counted else 0
    if revisions < 2:
        raise CheckFailed(
            f"comment {cnum} on #{ticket_id} was edited but "
            f"ticket_comment_history shows {revisions} revision(s), "
            "expected at least 2"
        )
    for label, expected in (("original", first), ("edited", second)):
        if expected not in text:
            raise CheckFailed(
                f"ticket_comment_history for comment {cnum} on "
                f"#{ticket_id} does not contain the {label} text"
            )
    # The smoke ticket is reused by every run, so a comment left behind
    # per run would grow it without bound. Delete what this run posted;
    # the edit above left the change token stale, so read it again.
    deleted = await session.call_tool(
        "ticket_comment_delete",
        {
            "ticket_id": ticket_id,
            "cnum": cnum,
            "base_ts": await _ticket_ts(session, ticket_id),
        },
    )
    if deleted.is_error:
        if _plugin_missing(deleted):
            raise CheckFailed(plugin_message)
        raise CheckFailed(
            f"ticket_comment_delete #{ticket_id} comment {cnum}: "
            f"{_error_line(deleted)}"
        )
    return (
        f"ticket #{ticket_id} {how}, comment {cnum} posted, edited, "
        f"{revisions} revisions, deleted"
    )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def _step(reporter, token, n, name, make_check) -> bool:
    """Run one check; print its line; True when it passed.

    ``DaemonUnreachable`` is printed as the check's FAIL line and then
    re-raised, for ``run_smoke`` to end the run as NOT RUN."""
    try:
        detail = await make_check()
    except DaemonUnreachable as exc:
        reporter.failed(n, name, scrub(str(exc), token))
        raise
    except CheckFailed as exc:
        reporter.failed(n, name, scrub(str(exc), token))
        return False
    except TimeoutError:
        reporter.failed(n, name, "the daemon did not answer in time")
        return False
    except Exception as exc:  # a check never crashes the run
        reporter.failed(n, name, describe_exception(exc, token))
        return False
    reporter.passed(n, name, detail)
    return True


class Progress:
    """Where the session checks got to, readable after an exception."""

    def __init__(self) -> None:
        self.current = 3  # the check running, or the next to run
        self.failed_at = 0
        self.completed = False
        self.version = "unknown"


_CHECK_NAMES = {
    1: "healthz",
    2: "auth_enforced",
    3: "tools",
    4: "read",
    5: "write_read",
    6: "comment_plugin",
}


async def _connect(session, modern: bool):
    """``initialize``, or with ``modern`` ``server/discover``; the object
    that has the daemon's ``server_info``."""
    if not modern:
        return await session.initialize()
    from mcp.shared.exceptions import MCPError

    refused = (
        f"the daemon does not serve {MODERN_PROTOCOL}; is "
        "server.modern_protocol (TRAC_MCP_MODERN_PROTOCOL) on?"
    )
    try:
        await session.discover()
    except MCPError as exc:
        raise CheckFailed(f"{refused} server/discover: {exc}") from None
    if session.protocol_version != MODERN_PROTOCOL:
        raise CheckFailed(
            f"{refused} negotiated {session.protocol_version}"
        )
    return session


async def _session_checks(
    base, token, reporter, progress, instance, modern
) -> None:
    """Checks 3-6 on one MCP session, recording where they got to."""
    import anyio
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    headers = {"Authorization": f"Bearer {token}"}
    async with httpx2.AsyncClient(
        headers=headers,
        timeout=httpx2.Timeout(30.0, read=CALL_TIMEOUT),
    ) as http:
        async with streamable_http_client(
            f"{base}/mcp", http_client=http, max_sse_event_size=None
        ) as (read, write):
            async with ClientSession(read, write) as session:

                async def tools():
                    with anyio.fail_after(INIT_TIMEOUT):
                        init = await _connect(session, modern)
                        progress.version = init.server_info.version
                        detail = await check_tools(
                            session, init, reporter
                        )
                        if modern:
                            detail += f", protocol {MODERN_PROTOCOL}"
                        return detail

                scoped = Scoped(session, instance)

                def bounded(check):
                    async def run():
                        with anyio.fail_after(CALL_TIMEOUT * 4):
                            return await check(scoped)

                    return run

                steps = (
                    (3, tools),
                    (4, bounded(check_read)),
                    (5, bounded(check_write_read)),
                    (6, bounded(check_comment_plugin)),
                )
                for n, make_check in steps:
                    progress.current = n
                    if not await _step(
                        reporter, token, n, _CHECK_NAMES[n], make_check
                    ):
                        progress.failed_at = n
                        return
                progress.completed = True


async def run_smoke(
    base: str,
    token: str,
    out=None,
    instance: str = DEFAULT_INSTANCE,
    expect_sha: str | None = None,
    modern: bool = False,
) -> int:
    """Run the checks against ``base``; the process exit code.

    ``expect_sha`` is ``None`` for no expectation; anything else must be
    a valid ``--expect-sha`` value, else ``ValueError`` before any
    check runs."""
    if expect_sha is not None:
        validate_expect_sha(expect_sha)
    reporter = Reporter(token, out)
    # The SDK logs transport failures, with tracebacks, straight to
    # stderr, bypassing scrub(). The verdict lines say what failed.
    for noisy in ("mcp", "httpx2", "httpcore2"):
        logging.getLogger(noisy).setLevel(logging.CRITICAL)

    async def healthz():
        return await check_healthz(base, expect_sha)

    async def auth():
        return await check_auth_enforced(base)

    for n, make_check in ((1, healthz), (2, auth)):
        try:
            passed = await _step(
                reporter, token, n, _CHECK_NAMES[n], make_check
            )
        except DaemonUnreachable:
            reporter.final(
                f"DAEMON SMOKE NOT RUN at check {n}: the daemon could "
                f"not be reached -- {_NOT_RUN_TAIL}"
            )
            return EXIT_NOT_RUN
        if not passed:
            reporter.final(f"DAEMON SMOKE FAILED at check {n}")
            return EXIT_FAILED

    progress = Progress()
    try:
        await _session_checks(
            base, token, reporter, progress, instance, modern
        )
    except Exception as exc:
        # The session machinery failed outside any one check: opening
        # it, or closing it afterwards. Closing noise after a verdict is
        # not a second finding; failing to open is the running check's.
        text = describe_exception(exc, token)
        if progress.failed_at or progress.completed:
            reporter.note(f"closing the session also raised: {text}")
        else:
            progress.failed_at = progress.current
            reporter.failed(
                progress.current, _CHECK_NAMES[progress.current], text
            )
    if progress.failed_at:
        reporter.final(
            f"DAEMON SMOKE FAILED at check {progress.failed_at}"
        )
        return EXIT_FAILED
    reporter.final(
        f"DAEMON SMOKE PASSED {base} (server {progress.version})"
    )
    return EXIT_PASSED


_REQUIRED_MODULES = (
    "httpx2",
    "anyio",
    "mcp.client.session",
    "mcp.client.streamable_http",
    "trac_mcp_server.mcp.server",
    "trac_mcp_server.mcp.tools",
)


def missing_module() -> str | None:
    """The name of the first module the checks need that cannot be
    imported, or None. Checked up front: a lazy import inside a check
    would surface as that check's FAIL (exit 1) after earlier checks had
    already used the network."""
    for name in _REQUIRED_MODULES:
        try:
            importlib.import_module(name)
        except ImportError as exc:
            return exc.name or name
    return None


def _not_run(message: str) -> int:
    print(
        f"NOT RUN: {message} -- {_NOT_RUN_TAIL}.",
        file=sys.stderr,
    )
    return EXIT_NOT_RUN


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="daemon_smoke.py",
        description="Smoke-test a deployed trac-mcp-server daemon.",
    )
    parser.add_argument(
        "url", help="daemon base URL, e.g. http://h:8092"
    )
    parser.add_argument(
        "--token-env",
        default=DEFAULT_TOKEN_ENV,
        help="environment variable holding the bearer token "
        f"(default {DEFAULT_TOKEN_ENV})",
    )
    parser.add_argument(
        "--instance",
        default=DEFAULT_INSTANCE,
        help="Trac instance path checks 4-6 read and write "
        f"(default {DEFAULT_INSTANCE})",
    )
    parser.add_argument(
        "--allow-instance-writes",
        action="store_true",
        help=f"permit an --instance other than {DEFAULT_INSTANCE}",
    )
    parser.add_argument(
        "--allow-http",
        action="store_true",
        help="permit http:// to a host that is not localhost, loopback, "
        "a LAN address: RFC 1918, link-local or unique-local (the token is "
        "sent in the clear)",
    )
    parser.add_argument(
        "--expect-sha",
        default=None,
        metavar="SHA",
        help="fail check 1 unless /healthz reports a clean release "
        "that starts with SHA (7 to 40 lowercase hex characters)",
    )
    parser.add_argument(
        "--modern",
        action="store_true",
        help=f"run checks 3-6 over protocol {MODERN_PROTOCOL}; fails "
        "against a daemon without server.modern_protocol",
    )
    args = parser.parse_args(argv)

    try:
        base = normalise_base(args.url)
    except ValueError as exc:
        return _not_run(f"the daemon URL is malformed: {exc}")
    http_reason = http_refusal(base, args.allow_http)
    if http_reason:
        return _not_run(http_reason)
    refusal = instance_refusal(
        args.instance, args.allow_instance_writes
    )
    if refusal:
        return _not_run(refusal)
    if args.expect_sha is not None:
        try:
            validate_expect_sha(args.expect_sha)
        except ValueError as exc:
            return _not_run(str(exc))
    if not _ENV_NAME.match(args.token_env):
        return _not_run(
            "--token-env must name an environment variable "
            "(letters, digits, underscore)"
        )
    token = (os.environ.get(args.token_env) or "").strip()
    if not token:
        return _not_run(
            f"environment variable {args.token_env} is unset or empty, "
            "so the daemon smoke has no bearer token and made no "
            "network call"
        )
    if not (token.isascii() and token.isprintable()) or " " in token:
        return _not_run(
            f"the value of {args.token_env} is not a usable bearer "
            "token (printable ASCII, no spaces)"
        )

    missing = missing_module()
    if missing:
        return _not_run(
            f"the Python module {missing} cannot be imported by "
            f"{sys.executable}, so the daemon smoke made no network "
            "call; run it with the project's venv"
        )

    return asyncio.run(
        run_smoke(
            base,
            token,
            instance=args.instance,
            expect_sha=args.expect_sha,
            modern=args.modern,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
