"""The write-time link gate (ticket #64).

``convert_preview`` is a pre-write check nobody has to call, and
``ticket_render_check``/``wiki_render_check`` are post-write checks that
report after the broken link is published -- and a ticket comment can be
corrected afterwards only through ``ticket_comment_edit`` (needs the
``tracrpc_comment`` plugin), so an agent that does not know that posts a
second comment. Measured over one day of writing on the
auto_pm store, that is not a theoretical gap: auto_pm:#89 records six
different link forms for one job, most of them wrong, all written by an
agent that had the checking tools available.

So this module runs the checks on the write itself, and refuses when a
blocking finding is present. One helper, called from every write path.
**Not a check re-implemented per handler**: two call sites for one check
is exactly how ticket #77's blind spot arose, where the pre-write gate
was blind to a code the post-write one ran.

The policy lives in ``preview.gate`` and is pure. This module is the
part that cannot be -- it renders the candidate through Trac and probes
cross-instance targets -- and it holds nothing else, so which findings
refuse a write stays decidable offline.

Two deliberate asymmetries, both of the same kind: a checker that could
not do its job must never be able to *pass* content silently, and must
never charge the author for its own failure.

``check_targets`` is not a parameter here.
    ``convert_preview`` has it because previewing is voluntary. On a
    write it would be an off switch for the cross-instance half of a
    blocking gate, per ticket #64 ruling 3. ``target_cap`` IS exposed,
    because raising it is strictly *more* checking and is the only way
    out of a ``target_check_capped`` refusal.

A render that fails does not refuse the write.
    If ``wiki_to_html`` raises, the gate could not run at all. Refusing
    would make every write on the store fail whenever the renderer
    hiccups, for a fault the author did not cause -- the same argument
    that keeps ``target_check_failed`` advisory. The write proceeds and
    the response says, in the affirmative, that the checks did not run:
    silence would read as "checked and clean", which is the failure
    ticket #64 section 3 refuses to ship. When Trac refused the render
    for want of a permission, the response names it (ticket #361): that
    is no passing fault, it happens on every write by the account.
"""

import logging
import re
import xmlrpc.client
from collections.abc import Awaitable, Callable
from typing import Any

import mcp.types as types

from ...core.async_utils import run_local, run_sync
from ...core.client import TracClient
from ...preview.checks import build_warnings
from ...preview.facts import extract_facts
from ...preview.gate import (
    classify,
    corrective_action,
    format_refusal,
)
from ...preview.targets import (
    DEFAULT_TARGET_CAP,
    is_probeable_href,
    probe_targets,
)
from .errors import build_error_response, classify_fault
from .instances import local_intertrac_bases, own_intertrac_prefix

logger = logging.getLogger(__name__)

#: Schema fragment for the one probe parameter a write path exposes.
#: Shared so the nine call sites cannot drift into describing it
#: differently -- the same reason ``source_format`` is one module.
TARGET_CAP_SCHEMA = {
    "type": "integer",
    "description": (
        "Maximum cross-instance targets the write-time link check "
        "probes (default: 50). Anything beyond the cap is reported as "
        "target_check_capped, which BLOCKS the write -- an unchecked "
        "target must not read as a clean one. Raise this for a "
        "legitimately link-dense document; there is deliberately no "
        "way to switch the check off."
    ),
    "default": DEFAULT_TARGET_CAP,
    "minimum": 1,
    "maximum": 500,
}

#: Ticket #256. The ``dry_run`` parameter of the seven single-write tools,
#: shared like ``TARGET_CAP_SCHEMA`` so the call sites cannot drift. Batch
#: tools do not take it.
DRY_RUN_SCHEMA = {
    "type": "boolean",
    "description": (
        "Run this write's preconditions and its link gate, and stop "
        "before writing. A refusal is the same link_check_failed error "
        "the write would give; a pass writes nothing and says so "
        '(structuredContent link_check is "passed", or '
        '"unchecked" when the gate is off or could not run). It '
        "checks only the link gate: a pass does not mean the write "
        "would succeed."
    ),
    "default": False,
}


class GateOutcome:
    """What the gate decided about one field.

    Carries the advisory findings even when the write is allowed: the
    author is editing this text right now and will not get a cheaper
    chance to see them than the response to their own write.
    """

    def __init__(
        self,
        refusal: types.CallToolResult | None,
        advisory: list[dict],
        checked: bool,
        note: str | None = None,
        refusal_text: str = "",
    ):
        self.refusal = refusal
        self.advisory = advisory
        self.checked = checked
        self.note = note
        #: The same refusal as plain text. The batch tools report a
        #: refused item in their own per-item `error` field rather than
        #: returning a CallToolResult, so they need the message without
        #: the envelope.
        self.refusal_text = refusal_text

    @property
    def refused(self) -> bool:
        return self.refusal is not None

    def summary_lines(self) -> list[str]:
        """Lines a successful write appends to its own response."""
        lines = []
        if self.note:
            lines.append(self.note)
        for warning in self.advisory:
            lines.append(
                f"- [{warning['severity']}] {warning['code']}: "
                f"{warning['message']}"
            )
        return lines


async def _run_checks(
    client: TracClient,
    content: str,
    target_cap: int,
    known_comment_numbers: frozenset[int] | None,
    attachment_names: frozenset[str] | None = None,
) -> list[dict]:
    """Render, probe, and assemble findings. Every step that can touch
    the network or the parser lives here, so `check_write`'s one guard
    covers all of it -- a guard around only the render would leave
    extraction and probing able to raise past it, which is the same
    partial-coverage mistake in miniature."""
    rendered_html = await run_sync(client.wiki_to_html, content)
    # Parsing and the checks run off the event loop (ticket #289).
    facts = await run_local(extract_facts, rendered_html)

    probes: dict[str, dict] = {}
    probeable = [
        a.href for a in facts.anchors if is_probeable_href(a.href)
    ]
    if probeable:
        probes = await run_local(
            probe_targets, client, probeable, target_cap
        )

    return await run_local(
        build_warnings,
        markdown_source=None,
        tracwiki=content,
        facts=facts,
        probes=probes,
        # Always. There is no way to ask a write path not to check --
        # ticket #64 ruling 3.
        check_targets=True,
        source_format="tracwiki",
        local_intertrac_bases=local_intertrac_bases(),
        own_prefix=own_intertrac_prefix(client),
        known_comment_numbers=known_comment_numbers,
        attachment_names=attachment_names,
    )


def _tool_is_served(name: str) -> bool:
    """Whether the active registry serves ``name``.

    A permissions file can remove a render-check tool (Trac
    /trac_mcp_server #305), and naming a tool the profile does not serve
    sends the author to "Unknown tool". With no registry set (unit
    tests), the caller's name stands.
    """
    from ..server import get_registry

    try:
        return get_registry().has_tool(name)
    except RuntimeError:
        return True


# A Trac permission name, as in "WIKI_VIEW privileges are required ...".
_PERMISSION_NAME_RE = re.compile(r"\b[A-Z]+(?:_[A-Z]+)+\b")


def _refused_permission(exc: Exception) -> str | None:
    """The permission Trac asked for when it refused the render, or None
    when ``exc`` is anything else or names none (ticket #361)."""
    if (
        not isinstance(exc, xmlrpc.client.Fault)
        or classify_fault(exc) != "permission_denied"
    ):
        return None
    match = _PERMISSION_NAME_RE.search(str(exc.faultString))
    return match.group() if match else None


def _unchecked_note(
    exc: Exception, field: str, recheck_with: str | None
) -> str:
    """What a write says when its link check could not run."""
    if recheck_with and not _tool_is_served(recheck_with):
        recheck_with = None
    permission = _refused_permission(exc)
    if permission is not None:
        # ticket_render_check fetches the ticket page, which Trac serves
        # without WIKI_VIEW. wiki_render_check needs it like this render.
        recheck = (
            "Re-check it with ticket_render_check, which cannot verify "
            "wiki links for this account."
            if permission == "WIKI_VIEW"
            and recheck_with == "ticket_render_check"
            else f"Re-check it with an account that has {permission}."
        )
        return (
            f"NOTE: the link check could not run on {field}: this Trac "
            f"account lacks {permission}, which Trac's renderer needs, "
            "so this content is UNCHECKED -- not verified clean. That "
            f"holds for every write by this account. {recheck}"
        )
    recheck = (
        f"Re-check it with {recheck_with}."
        if recheck_with
        else (
            "No render-check tool covers this field, so the only "
            "way to re-check it is to read the rendered page."
        )
    )
    return (
        f"NOTE: the link check could not run on {field} "
        f"({type(exc).__name__}), so this content is "
        f"UNCHECKED -- not verified clean. {recheck}"
    )


async def check_write(
    client: TracClient,
    content: str | None,
    *,
    field: str,
    recheck_with: str | None,
    target_cap: int = DEFAULT_TARGET_CAP,
    known_comment_numbers: frozenset[int] | None = None,
    attachment_names: frozenset[str] | None = None,
) -> GateOutcome:
    """Run the link checks on one field of a pending write.

    Args:
        client: Used to render the candidate and probe targets. The only
            reason this function is not pure.
        content: The candidate text. ``None`` or empty is not a finding
            -- a write that carries no text for this field simply has
            nothing to check.
        field: Which field is being written (``description``,
            ``comment``, ``content``), so a multi-field write's refusal
            says which half failed.
        recheck_with: The tool that re-runs these checks on this
            content after the fact, named in the note the render-failed
            path emits, or ``None`` when no tool covers this surface.
            Keyword-only and mandatory on purpose: this used to be
            inferred from ``field`` (``content`` -> wiki, anything else
            -> ticket), which silently produced ``ticket_render_check``
            for the milestone description ticket #87 added -- a tool
            that cannot see a milestone. An inference that is right for
            every caller that exists is still wrong for the next one,
            and the note it lands in is the one place a wrong answer
            costs the most: see the module docstring on why a check
            that could not run must not read as a check that passed.
        target_cap: Maximum cross-instance targets to probe.
        known_comment_numbers: Ticket #105. The comment numbers that
            exist on the ticket this write targets, plus the number
            this write's own comment will become, for
            ``dangling_comment_ref``. ``None`` (the default) when there
            is no ticket to check against (a wiki/milestone write) or
            the caller hasn't computed it -- that check simply does not
            run.
        attachment_names: Ticket #113. The file names attached to the
            wiki page or ticket this write targets, so a bare
            ``attachment:`` link to one of them is not refused as
            missing -- the pre-write render has no page context and
            marks every such link missing. ``None`` (the default) is no
            context: those links stay errors, as before.

    Returns:
        A :class:`GateOutcome`. ``refusal`` is non-None exactly when a
        blocking finding was present.
    """
    if not content:
        return GateOutcome(None, [], checked=False)

    try:
        warnings = await _run_checks(
            client,
            content,
            target_cap,
            known_comment_numbers,
            attachment_names,
        )
    except Exception as exc:
        # The gate could not do its job. See the module docstring: a
        # failure HERE is not the author's fault, and refusing would
        # take every write on the store down with whatever broke. Say
        # so out loud instead -- silence would read as "checked and
        # clean", which is the shape ticket #64 section 3 refuses.
        logger.warning(
            "write gate could not check %s: %s: %s",
            field,
            type(exc).__name__,
            exc,
        )
        return GateOutcome(
            None,
            [],
            checked=False,
            note=_unchecked_note(exc, field, recheck_with),
        )

    blocking, advisory = classify(warnings)
    if not blocking:
        return GateOutcome(None, advisory, checked=True)

    message = format_refusal(blocking, advisory, field=field)
    return GateOutcome(
        build_error_response(
            "link_check_failed", message, corrective_action(blocking)
        ),
        advisory,
        checked=True,
        refusal_text=message,
    )


def gate_enabled(client: TracClient) -> bool:
    """Whether the write gate runs at all (ticket #64 ruling 5).

    This lands on a daemon every project on this host writes through, so
    a gate misbehaving in production needs an answer cheaper than a
    revert and a redeploy. Default on: the switch exists to be turned
    off in an emergency, not to be opted into.

    Read through ``getattr`` so a ``Config`` built by an older caller --
    or by a test that constructs one positionally -- keeps the default
    rather than raising.
    """
    return bool(getattr(client.config, "write_gate", True))


#: Ticket #153. What a write says when :func:`gate_enabled` is false.
#: A disabled gate has the same effect on the write as one that could
#: not run -- the content is unchecked -- so it gets the same treatment
#: as the render-failed ``UNCHECKED`` note in :func:`check_write`: said
#: in the affirmative, on the write itself. Silence here is what let the
#: switch sit forgotten on the shared daemon: an unchecked write and a
#: checked clean one produced the same response. Names both places the
#: switch can be set, because an operator chasing the env var on a
#: daemon configured through YAML would find nothing.
GATE_OFF_LINE = (
    "NOTE: the write gate is OFF on this daemon (TRAC_WRITE_GATE=0, or "
    "write_gate: false in its config file), so this write was NOT "
    "link-checked -- not verified clean."
)


def write_gate_line(write_gate: bool) -> str:
    """The ``write_gate:`` status line of ``ping`` and ``list_instances``
    (ticket #153), one wording for both."""
    if write_gate:
        return "write_gate: true"
    return "write_gate: false -- OFF on this daemon: writes are NOT link-checked"


def gate_off_lines(client: TracClient) -> list[str]:
    """``[GATE_OFF_LINE]`` when the gate is off, else ``[]``.

    For the batch tools, which call :func:`gate_item` per item and so
    never pass through :func:`gate_or_refuse`; they append this once per
    call, not once per item -- it describes the daemon, not an item.
    """
    return [] if gate_enabled(client) else [GATE_OFF_LINE]


# Ticket #108. ``known_comment_numbers`` for a ticket being created: it
# has no comments, and a create posts none. Empty, not ``None`` --
# ``None`` means "no ticket context, skip the check".
NEW_TICKET_COMMENT_NUMBERS: frozenset[int] = frozenset()


async def known_comment_numbers(
    client: TracClient,
    ticket_id: int,
    *,
    runner: Callable[..., Awaitable[Any]] = run_sync,
) -> frozenset[int] | None:
    """Ticket #105. The comment numbers ``ticket_id`` has right now,
    plus the number this write's own comment will become.

    ``runner`` (ticket #271) runs the changelog call: the batch tools
    pass ``run_sync_limited`` (the same bridge as ``run_sync``), and
    either way the lookup waits for a TRAC_MAX_PARALLEL_REQUESTS slot
    before it starts.

    Every ``ticket.update`` call -- even a comment-less field edit --
    consumes the next number in sequence (``ticket_comment.py``'s
    module docstring: "description edits consume comment numbers
    without producing a comment"), so the highest number ANY changelog
    entry with ``field == "comment"`` carries, plus one, is what this
    write's own comment will become if it posts one. A comment number
    only counts as an EXISTING comment when that entry's ``newvalue``
    is non-empty -- the same population ``ticket_read.py``'s
    ``_extract_comments`` shows a caller, not duplicated from there
    since that helper returns display-ready dicts, not a bare set of
    ints this module can compare against.

    Also used by ``convert_preview`` (#126) when the caller names the
    ticket the draft is for.

    ``None`` if the changelog can't be fetched: fail OPEN, same as
    every other checker-failure path in this module -- a ticket the
    author cannot currently read is not the author's fault, and this
    check simply does not run rather than refusing on a guess.
    """
    try:
        changelog = await runner(client.get_ticket_changelog, ticket_id)
    except Exception:
        return None

    known: set[int] = set()
    max_cnum = 0
    for entry in changelog or []:
        if not isinstance(entry, (list, tuple)) or len(entry) < 5:
            continue
        _timestamp, _author, field, oldvalue, newvalue = entry[:5]
        if field != "comment":
            continue
        # A threaded row's oldvalue is "2.5": comment 5, which is the
        # number a comment:5 link names (Trac #131).
        parsed = TracClient.parse_comment_number(oldvalue)
        if parsed is None:
            continue
        cnum = parsed.cnum
        max_cnum = max(max_cnum, cnum)
        if newvalue:
            known.add(cnum)
    known.add(max_cnum + 1)
    return frozenset(known)


# Ticket #113. ``attachment_names`` for a write that has no target yet
# (a new ticket, a new page): nothing is attached, so every bare
# ``attachment:`` link is still a dead one. Empty, not ``None`` -- the
# result is the same errors, but the lookup is skipped for a target that
# cannot have attachments.
NEW_TARGET_ATTACHMENT_NAMES: frozenset[str] = frozenset()


async def attachment_names(
    client: TracClient,
    *,
    wiki_page: str | None,
    ticket_id: int | None,
    new_ticket: bool,
    runner: Callable[..., Awaitable[Any]] = run_sync,
) -> frozenset[str] | None:
    """Ticket #113. The file names attached to the target of this write,
    or ``None`` for no context.

    ``None`` on any failure of the list call: a target whose
    attachments cannot be read gets today's strictness (the anchors stay
    errors) rather than a guess -- the opposite of the fail-open paths
    above, because here a wrong answer would CLEAR a finding. A page
    that does not exist yet raises on the list call, and so lands on
    ``None`` too; its bare links are errors either way.

    Also used by ``convert_preview`` (#126) when the caller names the
    page or ticket the draft is for.

    ``runner`` (ticket #271) runs the list call, as in
    :func:`known_comment_numbers`.
    """
    if new_ticket:
        return NEW_TARGET_ATTACHMENT_NAMES
    try:
        if wiki_page is not None:
            listed = await runner(
                client.list_wiki_attachments, wiki_page
            )
            prefix = wiki_page + "/"
            return frozenset(
                item[len(prefix) :]
                for item in listed
                if isinstance(item, str) and item.startswith(prefix)
            )
        if ticket_id is not None:
            listed = await runner(
                client.list_ticket_attachments, ticket_id
            )
            return frozenset(
                item[0]
                for item in listed
                if isinstance(item, (list, tuple))
                and item
                and isinstance(item[0], str)
            )
    except Exception as exc:
        target = wiki_page if wiki_page is not None else ticket_id
        logger.warning(
            "attachment lookup failed for %s: %s: %s",
            target,
            type(exc).__name__,
            exc,
        )
        return None
    return None


class GateItemResult:
    """What :func:`gate_item` decided about one write (ticket #271).

    ``refusal`` is the ready-to-return error response of the FIRST
    refusing field, ``refusal_text`` the same message without the
    envelope (the batch tools report a refused item in their own
    per-item ``error`` field), and ``lines`` the render-failed note and
    advisory findings of a write that went through -- empty when the
    write was refused, as ``gate_or_refuse`` has always returned them.
    ``checked`` and ``had_text`` are ticket #256's: what a dry run needs
    to tell "passed" from "unchecked" from "nothing to check".
    """

    def __init__(
        self,
        refusal: types.CallToolResult | None = None,
        refusal_text: str = "",
        lines: list[str] | None = None,
        checked: bool = True,
        had_text: bool = False,
    ):
        self.refusal = refusal
        self.refusal_text = refusal_text
        self.lines = lines if lines is not None else []
        #: Ticket #256. False when the gate was off, or when any
        #: non-empty field's check could not run (the render-failed
        #: UNCHECKED path). A dry run must not report that as a pass.
        self.checked = checked
        #: Whether any field carried text to check at all.
        self.had_text = had_text

    @property
    def refused(self) -> bool:
        return self.refusal is not None


async def gate_item(
    client: TracClient,
    fields: dict[str, str | None],
    args: dict,
    *,
    recheck_with: str | None,
    ticket_id: int | None = None,
    new_ticket: bool = False,
    wiki_page: str | None = None,
    runner: Callable[..., Awaitable[Any]] = run_sync,
) -> GateItemResult:
    """Gate several fields of one write, refusing on the first failure.

    Ticket #271: the body of :func:`gate_or_refuse`, split out so the
    batch tools, which gate once per item, get the same behaviour as a
    single write -- the comment-number and attachment lookups, and the
    UNCHECKED note and advisory findings of a written item. They used
    to call :func:`check_write` directly and read only ``refused``, so
    a written item lost the lines the single tools return and a batch
    comment never ran ``dangling_comment_ref``.

    Fields are checked in the order given, and the FIRST refusal wins
    rather than all of them being collected. Each check costs a render
    round trip, and an author who must fix the description will re-send
    the comment with it anyway.

    ``recheck_with`` names the after-the-fact checker for this handler's
    surface -- one value per handler rather than per field, because the
    tool that re-checks a write is a property of what was written to,
    not of which field of it. See :func:`check_write` on why it is not
    inferred.

    ``ticket_id``, ticket #105: pass the ticket THIS write targets so
    ``dangling_comment_ref`` can run -- omitted by every caller with no
    ticket to check against (wiki, milestone). Fetching the changelog
    is skipped unless a field actually contains the substring
    ``comment:``, so an ordinary write pays no extra round trip for a
    check that could not fire.

    ``new_ticket``, ticket #108: ``ticket_create`` has no ticket id yet,
    but it does know the answer -- a ticket that does not exist has no
    comments, so every bare ``comment:N`` in its description is
    dangling. Skipping the check there used to let a description in
    that no later ``ticket_update`` could re-save.

    ``wiki_page``, ticket #113: the page THIS write targets, the wiki
    counterpart of ``ticket_id``. With either (or ``new_ticket``), the
    target's attachment names are fetched -- only when a field contains
    the substring ``attachment:`` -- so ``check_write`` can stop
    refusing a bare ``attachment:`` link to a file the target holds.
    Omitted by every caller with no target (milestone): no lookup, and
    those links stay errors.

    ``runner``, ticket #271, is for the batch tools: the runner for the
    changelog and attachment lookups -- ``run_sync_limited``, the same
    bridge as ``run_sync``, so they wait for a
    TRAC_MAX_PARALLEL_REQUESTS slot like any RPC. It reaches those two
    lookups only; the render and probe path is :func:`check_write`'s (the render takes a slot; the link probes use
    ``run_local``, outside the limit).

    With the gate off (ticket #153) nothing is checked and the result
    carries no refusal and NO lines: unlike :func:`gate_or_refuse`, this
    does not say :data:`GATE_OFF_LINE`, because a batch reports the
    daemon's state once per call (:func:`gate_off_lines`), not once per
    item.
    """
    if not gate_enabled(client):
        return GateItemResult(checked=False)

    target_cap = args.get("target_cap", DEFAULT_TARGET_CAP)
    comment_numbers: frozenset[int] | None = None
    if new_ticket:
        comment_numbers = NEW_TICKET_COMMENT_NUMBERS
    elif ticket_id is not None and any(
        content and "comment:" in content for content in fields.values()
    ):
        comment_numbers = await known_comment_numbers(
            client,
            ticket_id,
            runner=runner,
        )

    attached_names: frozenset[str] | None = None
    if (
        new_ticket or wiki_page is not None or ticket_id is not None
    ) and any(
        content and "attachment:" in content
        for content in fields.values()
    ):
        attached_names = await attachment_names(
            client,
            wiki_page=wiki_page,
            ticket_id=ticket_id,
            new_ticket=new_ticket,
            runner=runner,
        )

    lines: list[str] = []
    checked = True
    had_text = False
    for field, content in fields.items():
        outcome = await check_write(
            client,
            content,
            field=field,
            recheck_with=recheck_with,
            target_cap=target_cap,
            known_comment_numbers=comment_numbers,
            attachment_names=attached_names,
        )
        if outcome.refused:
            return GateItemResult(
                refusal=outcome.refusal,
                refusal_text=outcome.refusal_text,
                had_text=True,
            )
        lines.extend(outcome.summary_lines())
        if content:
            had_text = True
            checked = checked and outcome.checked
    return GateItemResult(
        lines=lines, checked=checked, had_text=had_text
    )


async def gate_write(
    client: TracClient,
    fields: dict[str, str | None],
    args: dict,
    *,
    recheck_with: str | None,
    ticket_id: int | None = None,
    new_ticket: bool = False,
    wiki_page: str | None = None,
) -> GateItemResult:
    """:func:`gate_or_refuse`, returning the whole :class:`GateItemResult`.

    Ticket #256: a dry run has to tell a clean pass from a gate that did
    not run, which the ``(refusal, lines)`` pair cannot say. With the
    gate off (ticket #153) nothing is checked, ``checked`` is False and
    the one line is :data:`GATE_OFF_LINE`, on every call, whether or not
    this write carries any text: the line reports the daemon's state, and
    a field-only edit is the cheapest write on which to notice it.
    """
    if not gate_enabled(client):
        return GateItemResult(lines=[GATE_OFF_LINE], checked=False)

    return await gate_item(
        client,
        fields,
        args,
        recheck_with=recheck_with,
        ticket_id=ticket_id,
        new_ticket=new_ticket,
        wiki_page=wiki_page,
    )


async def gate_or_refuse(
    client: TracClient,
    fields: dict[str, str | None],
    args: dict,
    *,
    recheck_with: str | None,
    ticket_id: int | None = None,
    new_ticket: bool = False,
    wiki_page: str | None = None,
) -> tuple[types.CallToolResult | None, list[str]]:
    """Gate the fields of one write for a single-write handler.

    The common shape for a handler: pass the fields this call is
    writing, get back either a refusal to return immediately, or the
    advisory lines to append to a successful response. The checks, and
    what each parameter means, are :func:`gate_item`'s; the gate-off
    behaviour is :func:`gate_write`'s.
    """
    result = await gate_write(
        client,
        fields,
        args,
        recheck_with=recheck_with,
        ticket_id=ticket_id,
        new_ticket=new_ticket,
        wiki_page=wiki_page,
    )
    return result.refusal, result.lines


DRY_RUN_PASSED_LINE = "dry run: link check passed; nothing written"
DRY_RUN_UNCHECKED_LINE = (
    "dry run: link check did NOT run (unchecked, not verified clean); "
    "nothing written"
)
DRY_RUN_NO_TEXT_LINE = "This write carries no text to check."


def dry_run_result(gate: GateItemResult) -> types.CallToolResult:
    """What a single-write handler returns for ``dry_run=true``, right
    after its gate ran (ticket #256). One helper, so the seven tools
    cannot drift into answering differently.

    A refusal is returned unchanged -- the identical ``link_check_failed``
    result the write would give. Otherwise the result is not an error and
    its ``structuredContent`` is ``{"dry_run": true, "written": false,
    "link_check": "passed" | "unchecked"}``. A gate that was off or could
    not run is ``unchecked``, with the same note a real write carries:
    an unchecked write must never read as a checked one. The text claims
    only the link check, never that the write would succeed.
    """
    if gate.refusal is not None:
        return gate.refusal
    extra: list[str] = []
    if not gate.checked:
        headline, state = DRY_RUN_UNCHECKED_LINE, "unchecked"
    else:
        headline, state = DRY_RUN_PASSED_LINE, "passed"
        if not gate.had_text:
            extra.append(DRY_RUN_NO_TEXT_LINE)
    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text",
                text="\n".join([headline, *extra, *gate.lines]),
            )
        ],
        structured_content={
            "dry_run": True,
            "written": False,
            "link_check": state,
        },
    )
