"""Capped live probe for cross-instance InterTrac targets.

Row 1 and row 15 of ticket #56's acceptance suite render *identically*
(both ``class="ext-link"`` to the InterTrac dispatcher) -- an InterTrac
link to a real page and to a nonexistent one are indistinguishable from
rendered HTML alone. Only a live fetch of the dispatcher target tells them
apart, and per the ticket's own note the check has to be for page
*content*: a nonexistent Trac page still returns HTTP 200, rendering a
"describe this page" stub instead of a 404 (the trap ticket #44
documented). Confirmed against the live daemon 2026-09-01: a missing
page's response contains ``id="content" class="wiki create ...``; an
existing page's does not.

Both realms are probed. Ticket #82 measured what covering only the wiki
realm cost: across 998 documents on two stores, cross-instance *ticket*
references outnumbered wiki ones better than three to one, and not one of
them was ever fetched -- ``missing_cross_instance_target`` was structurally
incapable of firing for a dead one. Two dispatcher shapes carry them, and
both are handled: ``/intertrac/%23N`` for the ``prefix:#N`` short link and
``/intertrac/ticket%3AN`` for the realm form.

**The ticket realm classifies the opposite way round from the wiki realm,
and getting it backwards is the expensive mistake.** Measured against the
live dispatcher 2026-09-04:

===================================  ======  =========================
target                               status  body
===================================  ======  =========================
ticket that exists                   200     redirected to /ticket/N
ticket that does not                 500     empty
instance that does not exist         404     short error
no/invalid credentials               401     short error
wiki page, existing OR missing       200     the page, or the stub
===================================  ======  =========================

So existence is cheap and certain -- a 200 is positive proof -- while
*absence* is not: a bare bodiless 500 is indistinguishable from the remote
instance being down or misconfigured. Treating every non-200 as missing,
the way a naive port of the wiki logic would, reports every cross-instance
ticket link in a document as dead the moment the far end hiccups, and under
ticket #64's blocking gate that refuses the write while telling the author
to fix links that are fine.

Hence the **control probe**: before any 500 is called missing, the same
instance is asked for a *wiki*-realm dispatcher target, which answers 200
whether or not that page exists. A 200 there means the instance is up and
the credentials work, so the 500 is evidence; anything else means the probe
learned nothing, and the candidate degrades to ``ERROR`` -- reported as
unchecked, never as a broken link. It is deliberately not ticket ``#1`` on
the remote instance: a deleted ticket 1 would fail the control permanently
and silently disable the check, and a gate that always reports uncertainty
looks exactly like one that always passes.

Known boundary, not covered because it cannot be produced here: this host
enforces authentication at the web layer, so a permission denial is a 401
that takes the control down with it. A Trac using fine-grained
``TICKET_VIEW`` restrictions might answer 500 for a ticket that exists but
is invisible to the probing account, which would read as missing.
"""

import re
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from ..config import Config
from ..core.client import TracClient
from ..core.scope import (
    MAX_REDIRECTS,
    DestinationOutOfScope,
    dispatcher_base,
    in_scope,
    scope_for,
)

# Trac's own new-page template: `<div id="content" class="wiki create ...">`
# on the WikiModule's "describe this page" stub. Confirmed against a known-
# missing and a known-existing page on the live daemon -- both return HTTP
# 200, so this content check (not status code) is what actually discriminates.
_MISSING_WIKI_PAGE_RE = re.compile(
    r'id="content"\s+class="wiki create\b'
)

# An InterTrac dispatcher href for the wiki realm, e.g.
# ".../intertrac/wiki%3ARules/trac/RenderVerify".
_INTERTRAC_WIKI_HREF_RE = re.compile(r"/intertrac/wiki%3A")

# An InterTrac dispatcher href for the TICKET realm, in both shapes Trac
# emits: `prefix:#N` becomes ".../intertrac/%23N" and the realm form
# `prefix:ticket:N` becomes ".../intertrac/ticket%3AN". Ticket #82 found
# the second one only by rendering it -- a fix keyed on `%23` alone would
# have left 10 of the corpus's references invisible, the same false
# negative one door over.
#
# Not anchored at the end: a short link that swallowed trailing
# punctuation (ticket #70) still names the realm, and what the target
# resolves to is the fetch's business, not the pattern's.
_INTERTRAC_TICKET_HREF_RE = re.compile(
    r"/intertrac/(?:%23|ticket%3A)\d+"
)

# Ticket #86. Grabs the dispatcher TARGET -- everything after
# `/intertrac/`, stopping short of a query string or fragment if either
# is present. Used to classify the realm-less/slashed shape below, not
# to select probeable candidates (that stays `is_probeable_href`'s job).
_INTERTRAC_TARGET_RE = re.compile(r"/intertrac/([^?#]+)")

# The control target: a WIKI-realm dispatcher path on the same instance.
# Trac answers 200 for it whether or not the page exists, on this host and
# on trac.edgewall.org alike, so a non-200 means the instance did not
# answer -- never that the page is missing. The name is deliberately one
# nobody would create; its existence would not change the outcome anyway.
_CONTROL_TARGET = "/intertrac/wiki%3ATracMcpServerProbeLivenessControl"

# Ticket #80. The cap keeps the FIRST N hrefs in document order, so
# whatever it drops is at the END of the document -- which is exactly
# where an agent appends. A write-time gate whose blind spot is the
# content just written is inverted relative to its own purpose, and
# ticket #64 is about to make these checks blocking.
#
# The number was 10 because the probe was SEQUENTIAL, not because
# probing is expensive: 50 targets at the timeout below is 250s of wall
# clock in a `for` loop. Probing concurrently removes that constraint,
# so the cap can sit above anything real content reaches -- measured
# across 998 documents on two stores, the largest was 15 unique
# probeable targets, and that was a stock Trac help page.
#
# It stays a cap rather than becoming unbounded: a pathological document
# should not be able to aim an arbitrary number of simultaneous requests
# at the store's own host.
DEFAULT_TARGET_CAP = 50
DEFAULT_TARGET_TIMEOUT_SECONDS = 5.0

# Worst case is ceil(cap / concurrency) * timeout -- 35s at these
# values, and only if every single target times out, which means the
# server is down and everything else has failed too. The typical case is
# one round trip's latency.
DEFAULT_TARGET_CONCURRENCY = 8

# Probe outcomes.
EXISTS = "exists"
MISSING = "missing"
SKIPPED = "skipped"
ERROR = "error"

# Ticket #110. The `reason` on a SKIPPED outcome for an href whose
# instance is outside the caller's allowlist; a SKIPPED with no reason is
# the probe cap.
NOT_ALLOWED_REASON = "instance_not_allowed"

# Ticket #267. The `reason` on a SKIPPED outcome for an href whose
# redirect chain left the origin of the href itself; that hop was not sent.
REDIRECT_LEFT_ORIGIN_REASON = "redirect_left_origin"


class RedirectLeftOrigin(Exception):
    """A redirect hop would have left the origin of the href being
    probed; it was not sent.

    ``url`` is the href the probe was asked about, ``location`` the hop
    it was redirected to.
    """

    def __init__(self, url: str, location: str):
        super().__init__(
            f"Redirect from {url} leaves its origin: {location}"
        )
        self.url = url
        self.location = location


def is_probeable_wiki_href(href: str | None) -> bool:
    """Whether ``href`` is an InterTrac wiki-dispatcher link this module
    can classify."""
    return bool(href) and bool(_INTERTRAC_WIKI_HREF_RE.search(href))


def is_probeable_ticket_href(href: str | None) -> bool:
    """Whether ``href`` is an InterTrac ticket-dispatcher link, in either
    the ``prefix:#N`` short-link or ``prefix:ticket:N`` realm shape."""
    return bool(href) and bool(_INTERTRAC_TICKET_HREF_RE.search(href))


def is_probeable_href(href: str | None) -> bool:
    """Whether ``href`` is worth fetching at all.

    The union the callers want: they select candidates, this module
    decides how each realm is classified.
    """
    return is_probeable_wiki_href(href) or is_probeable_ticket_href(
        href
    )


def is_missing_realm_href(href: str | None) -> bool:
    """Whether ``href`` is an InterTrac dispatcher link whose target is
    realm-less AND slashed -- ticket #86's shape, always dead on a
    dispatcher that shares this host's bug, whether or not the target
    page exists.

    A realm-form target always carries the encoded colon ``%3A`` before
    any ``/`` (``wiki%3ARules/trac/Foo``); a realm-less slashed target
    has a ``/`` with no ``%3A`` before it, or none at all. Single-segment
    realm-less targets (``/intertrac/WikiStart``) have no ``/`` at all
    and are the form that resolves correctly even on this host, so they
    are excluded here.

    A target that STARTS with the encoded ticket token ``%23`` plus a
    digit is not this shape (ticket #163). ``auto_pm:#3/#4`` dispatches on
    ``%233/%234``: the ``#3`` is a ticket short link and the ``/#4`` is
    text Trac swallowed into the target, so inserting ``wiki:`` would not
    fix it. That is a captured tail, reported by
    ``intertrac_target_captured_punctuation``; counting it here as well
    gave the writer two contradictory diagnoses on a same-host prefix.

    Shape only: says nothing about whether ``href``'s dispatcher is one
    of ours. Upstream Trac (``trac.edgewall.org``) resolves the
    identical shape correctly -- see the module docstring's scoping
    trap -- so a caller must additionally confirm the dispatcher base
    with ``dispatcher_base`` before treating this as a defect.
    """
    if not href:
        return False
    match = _INTERTRAC_TARGET_RE.search(href)
    if not match:
        return False
    target = match.group(1)
    if re.match(r"%23\d", target):
        return False
    slash_index = target.find("/")
    if slash_index == -1:
        return False
    colon_index = target.find("%3A")
    return colon_index == -1 or slash_index < colon_index


# `dispatcher_base` and `in_scope` live in `core.scope` since ticket
# #118, which enforces scope at the session; both are imported above
# and stay importable from here (`scope_bases` too, from `core.scope`).


def _get(client: TracClient, url: str, timeout: float):
    """``GET url`` on the client's session, following redirects by hand,
    one hop at a time, and only within ``url``'s own origin.

    Where the request may go, and with what credentials, is partly the
    session's business since ticket #118 (``core.scope.ScopedSession``):
    it refuses every out-of-scope hop of a scoped client before it is
    sent, raising :class:`DestinationOutOfScope`, and sends nothing off
    the client's own origin with credentials. That leaves an UNSCOPED
    client free to follow a redirect to any host, and the probe then
    reported the link from what that third host answered (ticket #267).

    So the redirect is not left to ``requests``. Each hop is built the
    way ``requests`` would (``response.next``: relative ``Location``
    resolved, ``rebuild_auth`` applied) and compared with the ORIGINAL
    href, not the previous hop: a hop on another origin raises
    :class:`RedirectLeftOrigin` and is never sent, so ``A -> A -> B`` is
    refused at ``B``. "Same origin" is the session's own credential rule,
    ``should_strip_auth``: same scheme, host and port, except that an
    http -> https upgrade on the default ports counts. A same-origin hop
    outside a scoped client's allowlist still raises
    :class:`DestinationOutOfScope` from the session. More than
    :data:`~trac_mcp_server.core.scope.MAX_REDIRECTS` hops raises
    ``requests.TooManyRedirects``.

    ``client.session`` is read here, per call; see :func:`_probe_one`.

    Raises:
        RedirectLeftOrigin: A hop would leave ``url``'s origin.
        DestinationOutOfScope: A hop would leave a scoped client's
            allowlist.
        requests.TooManyRedirects: The chain is longer than the bound.
    """
    session = client.session
    origin = requests.Request("GET", url).prepare().url or url
    # `Session.request` merges the environment (REQUESTS_CA_BUNDLE,
    # CURL_CA_BUNDLE, proxies, cert) into the settings for one request;
    # `Session.send`, which the later hops go through, does not. Merged
    # once for the original url and handed to every hop, so a hop is sent
    # with what `requests`' own redirect handling would have given it.
    settings = session.merge_environment_settings(
        url, {}, None, None, None
    )
    response = session.get(
        url, timeout=timeout, allow_redirects=False, **settings
    )
    hops = 0
    while response.is_redirect and response.next is not None:
        nxt = response.next
        hop_url = nxt.url or ""
        if session.should_strip_auth(origin, hop_url):
            response.close()
            raise RedirectLeftOrigin(url, hop_url)
        if hops >= MAX_REDIRECTS:
            response.close()
            raise requests.TooManyRedirects(
                f"Exceeded {MAX_REDIRECTS} redirects.",
                response=response,
            )
        response.close()
        response = session.send(
            nxt, timeout=timeout, allow_redirects=False, **settings
        )
        hops += 1
    return response


def _control_url(href: str) -> str | None:
    """The liveness-control URL for the instance ``href`` dispatches on.

    An InterTrac href is ``<instance base>/intertrac/<target>``, and the
    instance base is all this needs -- including for a prefix pointing at
    a foreign Trac (``https://trac.edgewall.org/intertrac/%233754``),
    where "is the instance up" is a question about that host, not ours.
    """
    base = dispatcher_base(href)
    return None if base is None else base + _CONTROL_TARGET


def _probe_one(
    client: TracClient,
    href: str,
    timeout: float,
) -> dict:
    """Fetch and classify one dispatcher href.

    ``client.session`` is read HERE, inside the worker, and that is
    load-bearing rather than incidental: ``TracClient`` hands out a
    thread-local session, so hoisting it into the dispatching thread --
    which the sequential implementation did, harmlessly -- would hand
    every worker one thread's session and quietly defeat that design.

    A ticket-realm result carrying ``needs_control`` is PROVISIONAL: the
    caller must confirm the instance answered a control before that
    ``MISSING`` may be believed. See the module docstring.

    Under an allowlist, an href whose redirect chain would leave it comes
    back ``SKIPPED`` with :data:`NOT_ALLOWED_REASON`, like one refused
    up front (ticket #110): the session refused that hop unsent. An href
    whose redirect chain leaves the href's own origin comes back
    ``SKIPPED`` with :data:`REDIRECT_LEFT_ORIGIN_REASON` (ticket #267):
    that hop was not sent either, and what is there is not this probe's
    to report.
    """
    try:
        response = _get(client, href, timeout)
    except RedirectLeftOrigin:
        return {
            "status": SKIPPED,
            "resolved_url": None,
            "reason": REDIRECT_LEFT_ORIGIN_REASON,
        }
    except DestinationOutOfScope:
        return {
            "status": SKIPPED,
            "resolved_url": None,
            "reason": NOT_ALLOWED_REASON,
        }
    except Exception:
        return {"status": ERROR, "resolved_url": None}

    if is_probeable_ticket_href(href):
        return _classify_ticket(response)

    if response.status_code != 200:
        return {"status": ERROR, "resolved_url": None}
    status = (
        MISSING
        if _MISSING_WIKI_PAGE_RE.search(response.text)
        else EXISTS
    )
    return {"status": status, "resolved_url": response.url}


def _classify_ticket(response) -> dict:
    """Classify a ticket-realm dispatcher response.

    On STATUS, deliberately, not on the body: this host answers a missing
    ticket with a bare 500 and an empty body, while trac.edgewall.org
    answers the same 500 with a 9 KB error page. Two Trac deployments,
    two bodies, one status -- so the status is the part that is about
    Trac rather than about a particular install.
    """
    if response.status_code == 200:
        return {"status": EXISTS, "resolved_url": response.url}
    if response.status_code == 500:
        # Provisional. A 500 is equally consistent with "no such ticket"
        # and with the instance being unwell, and only the control tells
        # those apart.
        return {
            "status": MISSING,
            "resolved_url": None,
            "needs_control": True,
        }
    # 404 (no such instance), 401/403 (credentials), anything else: the
    # probe learned nothing. ERROR is reported as unchecked, never as a
    # broken link.
    return {"status": ERROR, "resolved_url": None}


def _instance_answers(
    client: TracClient,
    control_url: str,
    timeout: float,
) -> str:
    """How the instance answers its wiki-realm control.

    ``"answers"``: 200. ``"redirected"``: the control's redirect left the
    control URL's origin (ticket #267), so what is there is not this
    probe's to report. ``"no_answer"``: anything else, including a
    control that would leave the allowlist and any exception. Only
    ``"answers"`` lets a provisional ``MISSING`` stand.
    """
    try:
        response = _get(client, control_url, timeout)
    except RedirectLeftOrigin:
        return "redirected"
    except Exception:
        return "no_answer"
    return "answers" if response.status_code == 200 else "no_answer"


def _confirm_provisional(
    client: TracClient,
    probed: dict[str, dict],
    timeout: float,
    concurrency: int,
) -> None:
    """Resolve every provisional ``MISSING`` against its instance control.

    One control request per distinct instance, and only when something on
    that instance came back 500 -- a document whose cross-instance ticket
    links are all live costs nothing extra. Control 200: the instance is
    up, so the 500 was evidence and the MISSING stands. A control whose
    redirect leaves its origin (ticket #267): the candidate is ``SKIPPED``
    with :data:`REDIRECT_LEFT_ORIGIN_REASON`, like the href itself would
    be. Anything else: the candidate degrades to ERROR, which reports as
    unchecked rather than as a broken link (ticket #82's third acceptance
    row, and the one that would otherwise turn one unreachable instance
    into a document full of errors under ticket #64).
    """
    pending = {
        href: outcome
        for href, outcome in probed.items()
        if outcome.pop("needs_control", False)
    }
    if not pending:
        return

    # Sorted, so the pairing below is over a stable sequence rather than
    # a set iterated twice.
    controls = sorted(
        {
            url
            for url in (_control_url(href) for href in pending)
            if url is not None
        }
    )
    healthy: dict[str, str] = {}
    if controls:
        with ThreadPoolExecutor(
            max_workers=max(1, min(concurrency, len(controls)))
        ) as pool:
            healthy = dict(
                zip(
                    controls,
                    pool.map(
                        lambda url: _instance_answers(
                            client, url, timeout
                        ),
                        controls,
                    ),
                    strict=True,
                )
            )

    for href, outcome in pending.items():
        control = _control_url(href)
        answer = (
            "no_answer" if control is None else healthy.get(control)
        )
        if answer == "answers":
            continue
        outcome["resolved_url"] = None
        if answer == "redirected":
            outcome["status"] = SKIPPED
            outcome["reason"] = REDIRECT_LEFT_ORIGIN_REASON
        else:
            outcome["status"] = ERROR


def probe_targets(
    client: TracClient,
    hrefs: list[str],
    cap: int = DEFAULT_TARGET_CAP,
    timeout: float = DEFAULT_TARGET_TIMEOUT_SECONDS,
    concurrency: int = DEFAULT_TARGET_CONCURRENCY,
) -> dict[str, dict]:
    """Fetch each unique, probeable href and classify it.

    Args:
        client: The TracClient for the instance being previewed against --
            its session carries the auth this probe reuses (the dispatcher
            requires the same credentials as any other Trac request).
        hrefs: Candidate hrefs (may include duplicates and non-probeable
            ones; both are filtered here).
        cap: Maximum number of unique probeable hrefs to actually fetch.
            Anything beyond the cap is reported ``SKIPPED``, never silently
            dropped -- a capped check must never look like a clean pass.
            The cap keeps the FIRST ``cap`` hrefs in document order, so
            what it drops is the END of the document; see the module
            docstring on why that matters and why 50 rather than 10.
        timeout: Per-request timeout in seconds.
        concurrency: Maximum simultaneous fetches (ticket #80). The
            liveness controls (ticket #82) are extra requests beyond the
            cap -- at most one per distinct instance, and only when a
            ticket-realm target on it came back 500.

    Returns:
        ``{href: {"status": EXISTS | MISSING | SKIPPED | ERROR,
        "resolved_url": str | None}}`` for every unique probeable href
        in ``hrefs`` (non-probeable hrefs are simply omitted, since the
        caller has nothing to report for them). A ``SKIPPED`` href whose
        instance is outside ``client.config.allowed_instances`` also
        carries ``"reason": "instance_not_allowed"`` (ticket #110): it
        was never fetched -- or, if its redirect chain left the allowlist,
        that hop was never requested -- and a refusal up front did not
        count against ``cap``. ``resolved_url`` is the URL the
        dispatcher actually redirected to (``response.url`` after
        following redirects) when a fetch happened, else None -- this is
        what lets a caller report the real target of an ``/intertrac/
        %23N``-shaped dispatcher link instead of the dispatcher href
        itself.

        Keyed in document order regardless of the order results arrive
        in. Nothing downstream depends on that -- ``_check_target_probes``
        iterates ``facts.anchors`` and looks each href up -- but a probe
        whose output order varies run to run would make every diff of a
        warnings list unreadable.
    """
    # Ticket #110. The session enforces the scope on every request
    # (#118); this up-front pass is the reporting half: a refused href
    # is SKIPPED with a reason and kept out of the cap, rather than
    # costing a slot to discover the refusal. Same derivation as the
    # session's (`scope_for`). A bare MagicMock client (many tests) has
    # a MagicMock `config`, and a hand-rolled one may have none at all,
    # so only a real Config carries a scope.
    config = getattr(client, "config", None)
    scope = scope_for(config) if isinstance(config, Config) else None

    unique: list[str] = []
    refused: set[str] = set()
    seen: set[str] = set()
    for href in hrefs:
        if not is_probeable_href(href) or href in seen:
            continue
        seen.add(href)
        unique.append(href)
        # Judged where the request would actually go, not on the href as
        # written; another host is never in scope. Redirect hops are
        # checked by the session as it follows them.
        if scope is not None and not in_scope(href, scope):
            refused.add(href)

    # Filtered BEFORE the cap, so refused hrefs never use up its slots.
    to_probe = [h for h in unique if h not in refused][:cap]
    probed: dict[str, dict] = {}
    if to_probe:
        with ThreadPoolExecutor(
            max_workers=max(1, min(concurrency, len(to_probe)))
        ) as pool:
            futures = {
                pool.submit(_probe_one, client, href, timeout): href
                for href in to_probe
            }
            for future in as_completed(futures):
                probed[futures[future]] = future.result()

    _confirm_provisional(client, probed, timeout, concurrency)

    return {
        href: (
            {
                "status": SKIPPED,
                "resolved_url": None,
                "reason": NOT_ALLOWED_REASON,
            }
            if href in refused
            else probed.get(
                href, {"status": SKIPPED, "resolved_url": None}
            )
        )
        for href in unique
    }
