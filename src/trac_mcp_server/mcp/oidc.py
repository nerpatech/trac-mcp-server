"""Per-user OIDC bearer-token auth for the http transport.

Lets a shared deployment (e.g. one trac-mcp-server serving many LibreChat
users behind a single Keycloak-backed Trac endpoint) act as *each caller's
own* Trac identity instead of one shared service account. Every request
must carry the caller's own OIDC access token in the standard
``Authorization: Bearer <token>`` header; that token is forwarded verbatim
to the operator-configured OIDC-protected Trac endpoint
(``ServerConfig.oidc_rpc_url``). Trac's own web server (mod_auth_openidc)
validates the token and maps it to a Trac username. This module never
verifies a token. It does read a JWT's ``exp`` claim, unverified (see
``_bearer_token_exp``), and only to drop the cached client of an expired
token and to let the HTTP gate refuse one early (Trac /trac_mcp_server
#327); nothing else in the token is read.

The standard header is used deliberately, not a custom one: an MCP client
that performs its own OAuth flow per server (LibreChat's ``oauth:`` config,
matching the MCP spec's authorization flow) has no way to attach anything
but a normal ``Authorization`` header -- it isn't driving a bespoke
per-server header scheme, it's acting as a generic OAuth client. Because of
that, this mode and ``ServerConfig.auth_token`` (the static shared-secret
gate) are mutually exclusive -- both would need the same header for
different purposes; see ``config.validate_server_config``.

There is deliberately no fallback to a shared identity anywhere in this
module: a missing or malformed token is always an error, never a silent
substitution.
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

from ..config import Config
from ..core.client import TracClient

logger = logging.getLogger(__name__)

# Bounds memory for a long-running process seeing many distinct short-lived
# Keycloak tokens. Plain FIFO eviction is enough as the backstop -- this is a
# connection-pooling cache, not a security boundary, so an imperfect LRU is
# not worth the extra bookkeeping. FIFO alone is not enough for expired
# tokens: each client can hold a ~16-25 MiB wiki search cache and a user
# refreshing every 5 minutes would fill all slots with dead clients, so
# get_client also drops clients whose token's exp has passed (Trac
# /trac_mcp_server #327).
_MAX_CACHED_CLIENTS = 256

# A token this close to its expiry is treated as expired: the request it
# authorizes may still be running when it lapses.
_OIDC_EXPIRY_LEEWAY_SECONDS = 30

_BASE64URL_SEGMENT = re.compile(r"[A-Za-z0-9_-]*=*")


def _bearer_token_exp(token: str) -> float | None:
    """The numeric ``exp`` claim of ``token`` if it is a JWT, else None.

    The signature is not checked: Trac's web server validates the token.
    A token that is not a JWT, or has no numeric ``exp``, yields None.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return None
    segment = parts[1]
    # urlsafe_b64decode silently drops characters outside the alphabet, so
    # a segment that is not base64url is rejected before decoding.
    if not _BASE64URL_SEGMENT.fullmatch(segment):
        return None
    try:
        payload = segment.rstrip("=")
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (binascii.Error, ValueError, RecursionError):
        # RecursionError: json.loads on a deeply nested payload. This runs
        # before any validation, so it must not turn into a 500.
        return None
    exp = claims.get("exp") if isinstance(claims, dict) else None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    return exp


def _exp_has_passed(exp: float, now: float | None = None) -> bool:
    current = time.time() if now is None else now
    return exp <= current + _OIDC_EXPIRY_LEEWAY_SECONDS


# Tokens Trac answered 401 to (Trac /trac_mcp_server #205). Only a digest
# is kept. The TTL is short on purpose: a 401 can also be transient (the
# identity provider or a proxy in front of Trac having a bad moment), and
# the token it hit is then locked out for at most this long. A token that
# really is revoked or expired is marked again on its next refused call, so
# a short TTL loses nothing for it. FIFO eviction bounds the list for a
# process that sees many distinct tokens.
_MAX_REJECTED_TOKENS = 1024
_REJECTED_TTL_SECONDS = 300


def extract_bearer_token(
    authorization_header: str | None,
) -> str | None:
    """Pull the token out of an ``Authorization: Bearer <token>`` value.

    Returns None if the header is missing, blank, uses a different scheme,
    or has an empty token -- callers treat all of those identically (see
    OidcClientCache.get_client's MissingOidcTokenError).
    """
    if not authorization_header:
        return None
    scheme, _, token = authorization_header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = token.strip()
    return token or None


class MissingOidcTokenError(ValueError):
    """Raised when a request needs a per-user token and none was provided."""


class OidcClientCache:
    """Builds and caches a per-token :class:`TracClient`.

    ``base_config`` supplies everything except identity (SSL, proxies,
    timeouts, ``trac_url`` for cosmetic page-URL construction); identity is
    replaced per token with :class:`TracClient` targeting ``oidc_rpc_url``.
    """

    def __init__(
        self,
        base_config: Config,
        oidc_rpc_url: str,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._base_config = base_config
        self._oidc_rpc_url = oidc_rpc_url
        # token -> (client, the token's unverified ``exp`` or None).
        self._clients: OrderedDict[
            str, tuple[TracClient, float | None]
        ] = OrderedDict()
        self._lock = threading.Lock()
        self._clock = clock
        # Wall time, to compare against a token's ``exp``; ``clock`` above
        # is monotonic and only times the 401 TTL.
        self._wall_clock = wall_clock
        # sha256 hex digest of a rejected token -> when it was recorded.
        # Written from the worker threads that run tool calls, read from
        # the event loop, hence its own lock.
        self._rejected: OrderedDict[str, float] = OrderedDict()
        self._rejected_lock = threading.Lock()

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def mark_rejected(self, token: str) -> None:
        """Remember that Trac answered 401 to ``token``.

        The call that got the 401 cannot itself be answered 401 (the
        response stream has started by then), so the middleware answers
        the next request carrying this token instead; see
        :meth:`is_rejected`. Marking a token again refreshes its age.
        """
        key = self._digest(token)
        with self._rejected_lock:
            self._rejected.pop(key, None)
            self._rejected[key] = self._clock()
            while len(self._rejected) > _MAX_REJECTED_TOKENS:
                self._rejected.popitem(last=False)
        # Drop the dead client so a request that still carries this token
        # (after the TTL) is built a new one. Not closed: the tool call that
        # got the 401 may still be using it.
        with self._lock:
            self._clients.pop(token, None)

    def is_rejected(self, token: str) -> bool:
        """Whether ``token`` was marked within the last five minutes."""
        key = self._digest(token)
        with self._rejected_lock:
            recorded = self._rejected.get(key)
            if recorded is None:
                return False
            if self._clock() - recorded >= _REJECTED_TTL_SECONDS:
                del self._rejected[key]
                return False
            return True

    def get_client(self, token: str | None) -> TracClient:
        """Return the cached client for ``token``, creating one if needed.

        Raises:
            MissingOidcTokenError: If ``token`` is empty/blank/None.
        """
        if not token or not token.strip():
            raise MissingOidcTokenError(
                "Missing or malformed 'Authorization: Bearer <token>' "
                "header. This server requires each request to carry its "
                "own per-user Trac OIDC access token; there is no shared "
                "fallback identity."
            )
        token = token.strip()
        with self._lock:
            # Drop clients of expired tokens first (Trac /trac_mcp_server
            # #327): the HTTP gate refuses an expired JWT before this runs,
            # so nothing else would ever evict them. Same leeway as the gate.
            # The requested token is skipped: the gate has just let it
            # through, and pruning it here would throw away its warm client
            # in the second between the gate's check and this one.
            now = self._wall_clock()
            dead = [
                key
                for key, (_, exp) in self._clients.items()
                if key != token
                and exp is not None
                and _exp_has_passed(exp, now=now)
            ]
            to_close = [self._clients.pop(key)[0] for key in dead]

            entry = self._clients.get(token)
            if entry is not None:
                self._clients.move_to_end(token)
                client = entry[0]
            else:
                config = dataclasses.replace(
                    self._base_config,
                    username="",
                    password="",
                    bearer_token=token,
                    rpc_url_override=self._oidc_rpc_url,
                    oidc_only=True,
                )
                client = TracClient(
                    config,
                    on_unauthorized=lambda token=token: (
                        self.mark_rejected(token)
                    ),
                )
                self._clients[token] = (
                    client,
                    _bearer_token_exp(token),
                )
                if len(self._clients) > _MAX_CACHED_CLIENTS:
                    _, (evicted, _) = self._clients.popitem(last=False)
                    to_close.append(evicted)
        # Closing only drops pooled sessions; a call still running on the
        # client opens a new connection.
        for old in to_close:
            old.close()
        return client
