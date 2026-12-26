"""Pure warning rules for ``convert_preview`` (ticket #56).

``build_warnings(markdown_source, tracwiki, facts, probes, check_targets)``
takes no I/O of its own -- every acceptance-suite row is unit-testable
without a server. Warning codes map one-to-one onto ticket #56 comment 1's
19-row suite; each rule below names the row(s) it exists for.
"""

import heapq
import random
import re
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from itertools import accumulate
from typing import Any
from urllib.parse import unquote

from ..converters.common import (
    TRACLINK_SCHEMES,
    blank_code_fences,
    blank_inline_code_spans,
    describe_indentation_loss,
    find_code_block_indentation_loss,
)
from ..converters.markdown_to_tracwiki import (
    _NUMERIC_BRACKET_LINK_RE,
    _QUOTED_BRACKET_LINK_RE,
    describe_list_item_split,
    find_list_item_splits,
)
from .facts import PreviewFacts
from .targets import _INTERTRAC_TARGET_RE as _INTERTRAC_HREF_TARGET_RE
from .targets import (
    ERROR,
    MISSING,
    NOT_ALLOWED_REASON,
    REDIRECT_LEFT_ORIGIN_REASON,
    SKIPPED,
    dispatcher_base,
    is_missing_realm_href,
    is_probeable_href,
)

# A code span whose entire body is a cross-instance/TracLink reference --
# e.g. `auto_pm:wiki:Reference/trac/InterTrac` or bare `wiki:Page` -- rather
# than a link. Anchored on TRACLINK_SCHEMES (a known Trac realm), with an
# optional leading InterTrac prefix, so an ordinary code span documenting
# unrelated syntax (`foo.py`, `key: value`) never matches (row 11).
_CODE_SPAN_LINK_RE = re.compile(
    r"\A(?:[A-Za-z][\w.+-]*:)?"
    rf"(?:{'|'.join(sorted(TRACLINK_SCHEMES))}):\S+\Z"
)

# TracWiki table-row syntax (`|=Header=|`) pasted into Markdown, where it
# is not valid GFM table syntax and so survives conversion as literal text
# instead of becoming a table (row 12).
_TRACWIKI_TABLE_RE = re.compile(r"\|=[^|\n]*=\|")

# TracWiki bold/monospace-block syntax typed directly in Markdown -- valid
# nowhere in CommonMark, so it also survives verbatim.
_TRACWIKI_BOLD_RE = re.compile(r"'''[^'\n]+'''")
_TRACWIKI_BLOCK_RE = re.compile(r"\{\{\{")

# The RENDER-scanning counterparts of the two patterns above, moved here
# from `verify.py` by ticket #77 so the check they feed runs on every
# caller of `build_warnings` rather than only the verify path. The names
# carry the `_RENDER_` prefix because the source-scanning pair above
# already owns the plain names, and the two pairs answer opposite
# questions: those scan Markdown SOURCE for TracWiki syntax that won't
# convert, these scan a RENDER for markup that survived unconverted.
# Deliberately not merged with the source pair even where the regex is
# currently identical -- they must be free to diverge.
_RENDER_TRACWIKI_TABLE_RE = re.compile(r"\|=[^|\n]*=\|")
_RENDER_TRACWIKI_BLOCK_RE = re.compile(r"\{\{\{|\}\}\}")

# Markdown residue that should have been converted to TracWiki (bold,
# fenced code, inline link) but survived as literal text in the render --
# the inverse of `_TRACWIKI_BOLD_RE`/`_TRACWIKI_BLOCK_RE` above (e.g.
# hand-edited via `raw=true`, TracWiki-declared input carrying Markdown
# link syntax, or a converter defect that let Markdown straight through).
_MARKDOWN_BOLD_RE = re.compile(r"\*\*[^*\n]+\*\*")
# A bold the source escaped with Trac's `!` (ticket #294): `!**X!**` renders
# `**X**`. Every `!` Trac consumes there was put by the converter in front of
# a toggle (`**`, `''`, ...) of the prose, so X may hold more escapes
# (`!**a!__b!**`); the key drops them (`_escaped_bold_spans`). `[^*\n]`
# keeps the scan linear: a start reads to the next `*` at most.
_ESCAPED_BOLD_RE = re.compile(r"!\*\*([^*\n]+?)!\*\*")
# A run of quotes the source escaped, as the converter writes it
# (`!'''''!''` for seven, `!''''` for four: Trac's tokens, each with
# its `!`, then at most one plain quote): the render shows one run of the
# sum of the quotes.
_ESCAPED_QUOTE_RUN_RE = re.compile(r"(?:!(?:'''''|'''|''))+'?")
_MARKDOWN_FENCE_RE = re.compile(r"```")
_MARKDOWN_LINK_RE = re.compile(r"\[[^\]\n]+\]\([^)\n]+\)")

# The same shape with its halves named, for the fix suggestion (ticket
# #64 section 5). Kept separate from `_MARKDOWN_LINK_RE` rather than
# adding groups to it: that one is used with `.search` against the
# prose of a whole render (resuming after a skipped match, #250) and its
# job is detection, this one is used with `.fullmatch` against a single
# already-matched token and its job is rewriting.
_MARKDOWN_LINK_PARTS_RE = re.compile(
    r"\[(?P<label>[^\]\n]+)\]\((?P<target>[^)\n]+)\)"
)

# Prefix starts (ticket #289). The scheme-prefix regexes below
# (`_PREFIX_TICKET_RE`, `_PREFIX_REALM_RE`, `_REALM_REF_RE`) read an
# unbounded `[\w.+-]*` after a letter. Their `\b` holds before every
# letter that follows a `.`, `+` or `-`, so on a run like `a.a.a.a...` the
# scan restarted at each `a`, ran to the end of the run, found no `:` and
# backtracked: quadratic. `(?<![\w.+-])` before the letter that starts a
# prefix makes a prefix start only where its run starts, and each run is
# scanned once. Longer prefixes keep working (a cap on the length cut a
# long dotted one down to its tail: `org.xxx...x.tr:#12` matched `tr:#12`).
#
# The accepted differences, all of them: a prefix is no longer recognised
# (1) when `-`, `.` or `+` comes right before it (`a -rookery:#3 b` used
# to warn; the run `-rookery` is headed by a `-`), (2) when its run is
# headed by a digit, `_` or a non-ASCII letter (`1a.b:#3` matched
# `b:#3`, `é.trac:#3` matched `trac:#3`; `_REALM_REF_RE` falls back to its
# realm), and (3) when it follows a match that ends in digits
# (`a:#1.b:#2` matches only the first: `.b` continues the run, and Trac
# reads `a:#1.b:#2` as one link anyway). Trac's own InterTrac prefixes
# start with a letter. The store corpus (3,158 documents) showed no
# difference for any of the four regexes.
#
# `_URL_RUN_RE` (the URL form of the scoped-comment blanking) does the
# opposite, since it BLANKS and over-blanking is the safe direction: it
# starts at the head of the run and takes the whole run up to `://`
# (`[\w+.-]*://\S+`), so it blanks a superset of what the old `\b[A-Za-z]`
# form did, and `-https://` and `1.https://` are blanked too.

# A `prefix:#N` token -- the only shape that distinguishes an unconfigured
# InterTrac ticket prefix (row 16, must warn) from an ordinary colon-shaped
# token that happens to produce no anchor (row 10, must stay silent). See
# ticket #56 comment 2's calibration note: the `[intertrac]` prefix table
# isn't exposed over XML-RPC, so this is deliberately narrow.
#
# Ticket #58 gave this a second job: it is also the InterTrac SHORT-LINK
# shape, which `_CODE_SPAN_LINK_RE` structurally cannot match (that one
# requires a TRACLINK_SCHEMES realm segment, and a short link has no
# realm). Its narrowness is what makes the two calibration rows fall out
# for free -- a bare backticked `#87` has no prefix, and a placeholder
# `prefix:#N` has no digits.
_PREFIX_TICKET_RE = re.compile(r"(?<![\w.+-])[A-Za-z][\w.+-]*:#\d+\b")

# Ticket #105. `PR #100`, `pull request #100`, `merge request #100` --
# GitHub/GitLab vocabulary that reads as a ticket number when written
# next to Trac's `#N` autolink syntax, but never is one. Case-insensitive
# on the label because `gh`/merge-commit text and human prose both vary.
_PR_NUMBER_AS_TICKET_RE = re.compile(
    r"\b(?:PR|pull request|merge request)\s+#(\d+)\b", re.IGNORECASE
)

# A bare `comment:N` NOT already scoped to another ticket -- the scoped
# forms are blanked out first so they never reach the bare pattern
# below. First `ticket:M#comment:N`, then Trac's own
# `comment:N:ticket:M` (ticket #108), whose leading `comment:N` the bare
# pattern otherwise matches. Any realm, not just `ticket`: Trac's
# comment resolver takes the three-part form as `cnum:realm:id` and
# maps `bug`/`issue` onto `ticket`, and whatever realm it names, it is
# not a comment on the ticket being written. The old-style
# `comment:ticket:M:N` needs no entry -- the bare pattern wants digits
# straight after `comment:`. And an absolute URL is never this ticket's
# own reference either: `http://host/x/ticket/67#comment:1` carries a
# `comment:1` fragment the bare pattern would otherwise match (found by
# #108's store sweep, on a description the create path would refuse).
_TICKET_COMMENT_SCOPED_RE = re.compile(
    r"\bticket:\d+#comment:\d+\b|\bcomment:\d+:[A-Za-z]+:\d+\b"
)
# The URL form is a regex of its own, run over the original text beside
# this one and the two blankings merged (`_blank_union`, ticket #289): in
# one alternation a URL that follows a scoped form directly
# (`ticket:1#comment:2-https://h/x`) lost its start, since the first match
# ends inside the run the URL's lookbehind needs to see begin; one after
# the other, a blanked scoped form cut a URL's `\S+` short.
_URL_RUN_RE = re.compile(r"(?<![\w+.-])[\w+.-]*://\S+")
_BARE_COMMENT_REF_RE = re.compile(r"\bcomment:(\d+)\b")

# Opt-out pragma (ticket #58). A document that DOCUMENTS this syntax has
# to quote it, and an anti-pattern section has to show what not to write
# -- measured, `auto_pm:wiki:Reference/trac/InterTrac` returns 8
# `link_ref_in_code_span` errors on entirely correct content, and #58's
# widening takes it to 13. Only 2 of those 8 have any mechanical signal
# (a metavariable placeholder, a deliberately-unconfigured example
# prefix), so recognising placeholder targets -- the ticket's own first
# suggestion -- would have left that page at 11 of 13. An author-declared
# opt-out is the only mechanism that reaches the other 6.
#
# Recognised anywhere in the source. The placement that renders as
# nothing is inside a Trac `#!comment` block (verified live: the block
# produces no output at all), which is also how this store already
# carries agent-facing directives on wiki pages. Note that Markdown
# cannot emit that block -- a Markdown fence around it nests it as a
# visible code block -- so on a Markdown-authored page the pragma goes in
# via a formatting-only TracWiki repair, or lives as a visible line.
#
# Scoped to the codes it names, never a document-wide mute: a page that
# opts out of one warning must still be checked for everything else.
_PRAGMA_RE = re.compile(
    r"^[ \t>]*preview-checks:[ \t]*allow[ \t]+([A-Za-z0-9_,][A-Za-z0-9_, \t]*?)[ \t]*$",
    re.MULTILINE,
)

# Realms recognized by `_PREFIX_REALM_RE` specifically -- narrower than
# TRACLINK_SCHEMES (which `_CODE_SPAN_LINK_RE` and `is_link_target` keep
# using unchanged; reusing it here was expedient, not deliberate). The
# full scheme list includes ordinary English words -- `search`, `comment`,
# `export`, `diff`, `timeline`, `browser` -- that false-positive on
# plausible prose (`svn:diff:123`, `see:search:Results`, `ref:comment:3`,
# `build:export:Artifacts`, all measured warning against the live daemon,
# ticket #57 comment 4). This list keeps every realm actually measured
# resolving through a configured InterTrac prefix (`wiki`, `ticket`,
# `report`, `changeset`, `source`, `attachment`, `milestone`), plus `log`,
# kept deliberately in spite of the `git:log:HEAD`-shaped-prose residual.
_INTERTRAC_REALMS = frozenset(
    {
        "wiki",
        "ticket",
        "report",
        "changeset",
        "source",
        "attachment",
        "milestone",
        "log",
    }
)

# A `prefix:realm:target` token -- the realm-form counterpart to
# `_PREFIX_TICKET_RE` (ticket #57). Keyed on `_INTERTRAC_REALMS` rather
# than any colon-shaped token, so prose like `TODO:fix:Later` or
# `note:see:Below` -- whose middle segment isn't a real Trac realm --
# never matches. A configured prefix in this shape rendered an anchor for
# every realm tried, measured against the live daemon (`auto_pm:ticket:87`,
# `auto_pm:report:1`, `auto_pm:changeset:1`, `auto_pm:attachment:foo` all
# resolved, per the ticket), so "realm-shaped token, no anchor" is exactly
# as sound an inference here as it is for the ticket form.
# The trailing class excludes a backtick (ticket #61). `\S+` did not
# stop at one, so a token whose inline code span was followed
# immediately by non-whitespace -- a table cell delimiter is the common
# case, since `||` never has a space before it -- ran past the closing
# backtick and swallowed the next cell. `_code_span_contains` then
# compared a token longer than any rendered span, found no containment,
# and the check called a CONFIGURED prefix unconfigured. Trac ends an
# inline code span at the backtick, so ending the token there too makes
# the two agree by construction rather than by recovery. This is the
# same class as #59's fenced-block gap, at the other delimiter.
#
# A bracketed token also ends at `]` (ticket #148). The trailing class
# used to read on past a label-less bracket's close, and since `finditer`
# never overlaps matches, a second bracketed link glued on behind it
# (`[p:wiki:A]/[q:wiki:B]`) was swallowed into the first token and never
# checked on its own -- a typo'd prefix there rendered as plain text
# with no warning. A bracketed Trac link target never contains `]`
# (#147 relied on that already), so the bracketed alternative stops
# there; it comes first so it wins at the position just after `[`. The
# unbracketed alternative is unchanged on purpose: Trac's unbracketed
# link target CAN carry a `]` mid-token, so stopping there could split a
# configured link into a false positive.
#
# The bracketed target may also be EMPTY when `]` follows at once
# (`[p:wiki:]`). With `+` alone that shape fell through to the
# unbracketed alternative at the same position, which swallowed the `]`
# and anything glued on behind it: the same gap, still open. The
# lookahead closes it, so a token starting just after `[` never contains
# `]` -- and an empty target followed by whitespace or a backtick still
# matches nothing, exactly as before.
_PREFIX_REALM_HEAD = (
    r"[A-Za-z][\w.+-]*:(?:"
    + "|".join(sorted(_INTERTRAC_REALMS))
    + r"):"
)
_PREFIX_REALM_RE = re.compile(
    r"(?<=\[)"
    + _PREFIX_REALM_HEAD
    + r"(?:[^\s`\]]+|(?=\]))"
    + r"|(?<![\w.+-])"
    + _PREFIX_REALM_HEAD
    + r"[^\s`]+"
)

# Ticket #113. Trac's own qualified attachment syntax is
# `attachment:FILE:wiki:PAGE` (or `:ticket:N`), and `_PREFIX_REALM_RE`
# read its `FILE:wiki:PAGE` tail as an InterTrac `prefix:realm:target`,
# warning `unconfigured_intertrac_prefix` on a link Trac resolves
# itself. A token directly preceded by `attachment:` is never a prefix,
# so the whole `attachment:...` token is blanked out of the scanned copy
# first. A negative lookbehind on the regex alone is NOT enough: for
# `attachment:x.jpg:wiki:P` it blocks the match at `x` and the engine
# then starts again at `jpg` (`\b` holds after the `.`), so a dotted
# filename -- every real one -- still matched. Measured.
#
# `(?<![\w:])` keeps `foo:attachment:file`, the InterTrac form
# `_INTERTRAC_REALMS` names, scanned: there `attachment` is the realm
# of an unconfigured prefix, and blanking it would hide that prefix.
#
# Only the token itself is blanked: the filename, plus -- when one
# follows -- the qualified `:realm:target` tail. The filename class
# stops at the delimiters Trac stops at, so a prefix glued on behind a
# comma (`(attachment:x.jpg,foo:wiki:Page)`) is not swallowed with it.
# One filename class, shared with `_BARE_ATTACHMENT_RE`.
_ATTACHMENT_FILE = r"[^\s\]:\"'<>,;()]"
_ATTACHMENT_TOKEN_RE = re.compile(
    r"(?<![\w:])attachment:"
    + _ATTACHMENT_FILE
    + r"+(?::[A-Za-z]+:[^\s\]`\"'<>,;()]+)?"
)

# The zero-width glyph Trac injects ahead of an InterTrac anchor's visible
# text (`<span class="icon">​</span>`) -- stripped before any exact
# text comparison so the comparison can BE exact instead of a substring
# check (ticket #57 comment 4, change 4).
_ZERO_WIDTH_ICON = "\u200b"


def _warning(
    code: str, severity: str, message: str, evidence: Any = None
) -> dict:
    return {
        "code": code,
        "severity": severity,
        "message": message,
        "evidence": evidence,
    }


def _check_escaped_link_targets(facts: PreviewFacts) -> list[dict]:
    """`!`/`%21` inside a link target -- an escape that should have been
    consumed by Trac never was, or leaked into the stored target (row 1
    pre-fix at `85d9595`, the seeded defect for this suite)."""
    warnings = []
    for anchor in facts.anchors:
        if anchor.href and "%21" in anchor.href:
            warnings.append(
                _warning(
                    "escaped_link_target",
                    "error",
                    "Link target contains an escaped '!' (stored as "
                    "%21) -- it will resolve to a dead page.",
                    {"href": anchor.href, "text": anchor.text},
                )
            )
    return warnings


def _check_link_ref_in_code_span(facts: PreviewFacts) -> list[dict]:
    """A cross-instance/TracLink reference sitting inside a code span:
    inert text where a link was intended (row 11 -- the highest-value
    warning in the suite, per the ticket).

    Two shapes, not one (ticket #58). The realm form
    (`auto_pm:wiki:Page`) matches `_CODE_SPAN_LINK_RE`; the InterTrac
    SHORT-LINK form (`auto_pm:#87`) cannot -- that regex is anchored on a
    TRACLINK_SCHEMES realm segment and a short link has no realm, so no
    prefix could ever match it. The short link is the higher-value half:
    `Rules/trac/HashNumberAutoLinks` leads with exactly that shape, and
    the shape the rule names first was the one the checker could not see.

    Both are matched against the WHOLE stripped span, not searched
    within it -- a span carrying more than the token is prose quoting a
    reference, not a stranded link (rows 38/39/53).
    """
    warnings = []
    for span in facts.code_spans:
        body = span.strip()
        is_realm_form = _CODE_SPAN_LINK_RE.match(body) is not None
        is_short_link = _PREFIX_TICKET_RE.fullmatch(body) is not None
        if is_realm_form or is_short_link:
            warnings.append(
                _warning(
                    # `warning`, not `error`, since ticket #64: severity
                    # is now the blocking column, and #64 section 4 puts
                    # this code in the advisory one. Its legitimate
                    # population is a page documenting link syntax --
                    # measured on `Reference/trac/InterTrac`, which
                    # returns 8 of these on entirely correct content
                    # (see `_PRAGMA_RE`). Refusing that write is worse
                    # than reporting it.
                    "link_ref_in_code_span",
                    "warning",
                    "A link-shaped reference is backticked, so it "
                    "renders as inert text instead of a link.",
                    {"code_span": span},
                )
            )
    return warnings


def _check_tracwiki_markup_in_markdown(
    markdown_source: str,
) -> list[dict]:
    """TracWiki markup (`|=header=|`, `'''bold'''`, `{{{ }}}`) pasted into
    a Markdown candidate, where it is not valid Markdown and so would
    round-trip into visibly broken markup (row 12).

    Only called for Markdown-declared input -- see ``build_warnings``.
    On TracWiki-declared input this markup is correct content, and
    warning about it fires on essentially every write (ticket #65).

    Two scoping steps, both ticket #65, both blanking rather than
    stripping so the reported ``match.group(0)`` comes from a document
    the same shape as the caller's:

    - ``blank_code_fences`` rather than ``_strip_code_fences``. The old
      function never closes a fence opened and closed on ONE line, so
      everything after such a line read as fence interior and genuine
      markup following it was never seen -- a false NEGATIVE, and the
      more dangerous sign. (The fenced-block false POSITIVE that ticket
      originally reported never existed: fences were always scoped out.)
    - ``blank_inline_code_spans``, second, once the fences' own
      backticks are gone. Markup inside backticks is quoted on purpose
      and renders as literal text by intent, which is the very outcome
      this check warns about.
    """
    scan_text = blank_inline_code_spans(
        blank_code_fences(markdown_source)
    )
    warnings = []
    for pattern, label in (
        (_TRACWIKI_TABLE_RE, "table"),
        (_TRACWIKI_BOLD_RE, "bold"),
        (_TRACWIKI_BLOCK_RE, "code block"),
    ):
        match = pattern.search(scan_text)
        if match:
            warnings.append(
                _warning(
                    "tracwiki_markup_in_markdown",
                    "warning",
                    f"TracWiki {label} syntax found in Markdown input "
                    "-- it is not valid Markdown and will store/render "
                    "as literal text.",
                    {"matched": match.group(0)},
                )
            )
    return warnings


def _check_code_block_indentation_loss(
    markdown_source: str, tracwiki: str
) -> list[dict]:
    """A code block whose body lost leading whitespace on the way
    through the converter (ticket #68).

    The only rule in this suite about damage that is INVISIBLE. Every
    other one describes content a reader can see is wrong -- literal
    markup, a dead link, a reference stuck in a code span. This one
    describes content that is gone, with a plausible render and an
    otherwise-empty warnings list over the top of it, which is why the
    severity is `error` rather than `warning` (the precedent is #59,
    where `intertrac_target_captured_punctuation` became an error for
    naming a genuinely dead link).

    `tracwiki_markup_in_markdown` cannot be widened to cover this. It
    runs `blank_code_fences` first, and that blanks a `{{{ ... }}}`
    region INCLUDING its delimiters -- so the `{{{` it scans for is
    erased before the scan reaches it, and the shape that gets
    destroyed is precisely the shape it is built to ignore. The two are
    complements, not overlapping.

    Detection lives in `converters.common` rather than here so the
    write path (`wiki_file_push`) and the standalone `trac-convert`
    binary can reach it too -- `preview` is not packaged into that
    binary, and #68 comment 4 measured `wiki_file.py` storing damaged
    bytes without ever calling `build_warnings`.
    """
    return [
        _warning(
            "code_block_indentation_loss",
            "error",
            describe_indentation_loss(loss),
            loss,
        )
        for loss in find_code_block_indentation_loss(
            markdown_source, tracwiki
        )
    ]


def _check_list_item_split(
    markdown_source: str, flavor: str = "commonmark"
) -> list[dict]:
    """A list item that continues after its nested list (ticket #125).

    Trac cannot continue a list item once a nested list has started: it
    ends the list, renders the following block outside it and starts a
    new list for the next item. The converter keeps the author's source
    order (#112), so the shape converts faithfully and renders split.

    Severity is `warning`, never `error`: the author's structure
    visibly changes, but every word of the content survives, and
    splitting may be exactly what the author accepts. A sweep of both
    stores (2012 documents, 2026-11-03) found no existing population
    raising it, so there is nothing blocking would be protecting
    against.

    Detection lives in `converters.markdown_to_tracwiki` so the write
    path (`wiki_file_push`) reaches it too, as for #68.

    ``flavor`` is the Markdown flavour profile (#216) the source was
    converted with, so the detector parses with the converter's rules.
    """
    return [
        _warning(
            "list_item_split",
            "warning",
            describe_list_item_split(split),
            split,
        )
        for split in find_list_item_splits(
            markdown_source, flavor=flavor
        )
    ]


# -- Ticket #79: telling an authored dead link apart from a CamelCase
# word Trac auto-linked out of ordinary prose. Both render as
# `<a class="missing wiki" href=".../wiki/<Name>">`, so `facts` alone
# cannot separate them; the discriminating information is in the SOURCE.

# A page name Trac's WikiFormatting engine will auto-link when it
# appears bare in prose: two or more humps of `[A-Z][a-z]+`, optionally
# joined by `/`.
#
# DERIVED FROM THE DEPLOYED DAEMON, not from Trac's source and not from
# reasoning about CamelCase -- see `MEASURED_AUTOLINK_SHAPES` in
# `tests/test_preview_checks.py`, which is the authority this pattern is
# checked against. Ticket #37 is why: that ticket's escape regex
# false-positived on `PyVISA`, and an acronym tail is exactly the shape
# a hand-reasoned rule gets wrong. Measured here, `PyVISA`, `XMLParser`,
# `ABCDef`, `iPhone`, `Abc`, `AbcDef2`, `Abc2Def` and `A1B2` are all left
# alone by Trac, while `WiFi`, `LoRa`, `McDonald` and `Rules/RenderVerify`
# are linked.
#
# The safety direction is asymmetric. Too NARROW leaves an anchor
# reported as `missing_local_target` at `error` -- today's behaviour, and
# a false positive that already exists. Too WIDE downgrades a genuinely
# broken link to advisory, which is the failure #70 and #77 were
# prerequisites about. So where the measurement is ambiguous this stays
# narrow.
_AUTOLINK_PAGE_NAME_RE = re.compile(r"[A-Z][a-z]+(?:/?[A-Z][a-z]+)+")

# The same shape as a scanner over source text, with the boundaries the
# `fullmatch` above gets for free. `!` in the lookbehind is the escape
# pin: `!TracClient` renders no anchor at all, so an escaped word must
# not be counted as a bare occurrence -- counting it would let an escaped
# mention mask a genuinely authored dead link to the same page. `/` in
# both lookarounds keeps `RenderVerify` from matching inside
# `Rules/trac/RenderVerify`, which Trac does NOT auto-link (a lowercase
# path segment breaks the rule, measured).
_BARE_AUTOLINK_RE = re.compile(
    r"(?<![\w/!])[A-Z][a-z]+(?:/?[A-Z][a-z]+)+(?![\w/])"
)

# The page name segment of a local wiki href, e.g.
# `.../auto_pm/wiki/TracClient` -> `TracClient`. Deliberately the FIRST
# `/wiki/`, not the last: `row13_hand_relative_url`'s hand-built relative
# URL resolves to `.../wiki/wiki/Page`, and taking the first yields
# `wiki/Page`, which does not equal the anchor's text and so keeps that
# row an error.
_WIKI_HREF_PAGE_RE = re.compile(r"/wiki/(.+)\Z")

# Link constructs blanked out of the source before the bare-occurrence
# scan, because a name inside one of these was TYPED as a link rather
# than linkified by Trac. `[[...]]` first: blanking single brackets first
# would eat `[[X]` and leave a stray `]`.
#
# Over-blanking here is the SAFE direction -- it can only lower the bare
# count, which turns an advisory back into an error and so returns the
# anchor to today's behaviour. Under-blanking is what would hide a real
# dead link.
_REALM_REF_RE = re.compile(
    r"\b(?:(?<![\w.+-])[A-Za-z][\w.+-]*:)?"
    rf"(?:{'|'.join(sorted(TRACLINK_SCHEMES))}):\S+"
)


def _is_autolink_page_name(name: str) -> bool:
    """Whether Trac would auto-link ``name`` appearing bare in prose."""
    return _AUTOLINK_PAGE_NAME_RE.fullmatch(name) is not None


def _blank_preserving_layout(match: re.Match[str]) -> str:
    """Spaces for every character but newlines -- same length, same line
    structure, so nothing downstream sees a document of a different
    shape (the convention ``blank_code_fences`` established)."""
    return "".join("\n" if ch == "\n" else " " for ch in match.group(0))


_NON_NEWLINE_RE = re.compile(r"[^\n]")


def _blank_union(
    text: str, patterns: tuple[re.Pattern[str], ...]
) -> str:
    """``text`` with every span any of ``patterns`` matches blanked, each
    pattern run over the original text (a span of one never hides another's
    start, as it does in a single alternation), layout preserved."""
    blanked = [p.sub(_blank_preserving_layout, text) for p in patterns]
    return "".join(
        " " if any(b[i] != ch for b in blanked) else ch
        for i, ch in enumerate(text)
    )


def _blank_delimited(text: str, opener: str, closer: str) -> str:
    """``text`` with every ``opener ... closer`` span blanked (layout
    preserved, see `_blank_preserving_layout`), in one linear pass.

    The spans are exactly those of ``re.sub(opener + ".*?" + closer,
    ..., text, flags=re.DOTALL)``: each opener takes the nearest closer
    after it, and scanning resumes after that closer. Ticket #289: the
    regex form was quadratic on an unclosed opener repeated, since every
    opener rescanned to the end of the text for a closer that is not
    there. When one opener has no closer after it, no later opener has
    one either, so the scan stops.
    """
    parts: list[str] = []
    done = 0
    pos = 0
    while True:
        start = text.find(opener, pos)
        if start == -1:
            break
        close = text.find(closer, start + len(opener))
        if close == -1:
            break
        end = close + len(closer)
        parts.append(text[done:start])
        parts.append(_NON_NEWLINE_RE.sub(" ", text[start:end]))
        done = end
        pos = end
    parts.append(text[done:])
    return "".join(parts)


_BRACKET_STOP_RE = re.compile(r"[\]\n]")


def _blank_bracket_links(text: str) -> str:
    """``text`` with every ``[...]`` that holds no ``]`` or newline
    blanked (layout preserved), in one linear pass: the spans of the
    regex ``\\[[^\\]\\n]*\\]`` substituted over the text.

    An opener whose label reaches a newline or the end of the text
    without a ``]`` fails, and so does every opener between it and that
    stop (each reaches the same stop), so the scan resumes at the stop
    rather than one character on (ticket #289)."""
    parts: list[str] = []
    done = 0
    pos = 0
    while True:
        start = text.find("[", pos)
        if start == -1:
            break
        stop = _BRACKET_STOP_RE.search(text, start + 1)
        if stop is None:
            break
        if text[stop.start()] == "]":
            end = stop.end()
            parts.append(text[done:start])
            parts.append(_NON_NEWLINE_RE.sub(" ", text[start:end]))
            done = end
            pos = end
        else:
            pos = stop.start()
    parts.append(text[done:])
    return "".join(parts)


def _bare_autolink_counts(tracwiki: str) -> dict[str, int]:
    """How many times each auto-linkable page name occurs BARE in the
    source -- outside code, outside link syntax, and unescaped.

    Trac does not linkify inside a code span or a fenced block, and a
    name inside ``[[...]]``, ``[target label]`` or a ``wiki:`` realm
    reference was typed as a link by a person. What survives all of that
    and still matches the auto-link shape is a word Trac linkified on
    its own.
    """
    scan = blank_inline_code_spans(
        blank_code_fences(tracwiki), triple_brace=True
    )
    scan = _blank_delimited(scan, "[[", "]]")
    scan = _blank_bracket_links(scan)
    scan = _REALM_REF_RE.sub(_blank_preserving_layout, scan)

    counts: dict[str, int] = {}
    for match in _BARE_AUTOLINK_RE.finditer(scan):
        counts[match.group(0)] = counts.get(match.group(0), 0) + 1
    return counts


def _wiki_href_page(href: str) -> str | None:
    """The page name in a local wiki href, percent-decoded, or None.

    One place for the unquote + first-`/wiki/` extraction that
    `_autolinked_page_name` and `_local_captured_tail` both need."""
    match = _WIKI_HREF_PAGE_RE.search(unquote(href))
    return match.group(1) if match else None


def _autolinked_page_name(anchor: Any) -> str | None:
    """The page name this anchor would have if Trac auto-linked it out
    of prose, or None if its shape rules that out.

    Two of the three gates live here. The anchor's text must EQUAL the
    page name in its href -- an auto-link's text is its target, so a
    label (``[wiki:DeadPage some words]``) can never be incidental --
    and the name must be one Trac would auto-link at all. The third
    gate, whether it actually occurs bare in the source, is the
    caller's.

    Without an href (ticket #368: Trac gives a missing page none when
    the account lacks WIKI_CREATE) the text is the only name there is,
    so the first gate cannot be applied.
    """
    if "wiki" not in anchor.classes:
        return None
    text = anchor.text.replace(_ZERO_WIDTH_ICON, "")
    if anchor.href is None:
        page = text
    else:
        page = _wiki_href_page(anchor.href)
        if page is None or text != page:
            return None
    if not _is_autolink_page_name(page):
        return None
    return page


_BRACKET_OR_NEWLINE_RE = re.compile(r"[\[\]\n]")

# Blocks `blank_code_fences` blanks although Trac renders their links: a
# wiki-text processor, and a Markdown fence, which Trac does not know.
_RENDERED_BLOCK_RE = re.compile(
    r"\{\{\{\s*#!(?:div|span|td|th|tr|table)\b|^[^\S\n]*```",
    re.MULTILINE,
)

# A longer page name is never taken as written in the source, which
# keeps the search linear and can only keep an error.
_MAX_WRITTEN_PAGE = 256


def _pairs_holding(
    tracwiki: str, names: set[str]
) -> dict[str, list[tuple[int, int]]]:
    """For each name, the `(open, close)` offsets of the bracket pairs it
    stands in, each occurrence charged to the innermost pair closed on
    its line."""
    if _RENDERED_BLOCK_RE.search(tracwiki):
        scan = tracwiki
    else:
        scan = blank_inline_code_spans(
            blank_code_fences(tracwiki), triple_brace=True
        )
    # A trie of the names' slash segments, last first, so that every tail
    # of an occurrence is found in one walk; "" holds the name.
    tails: dict[str, Any] = {}
    for name in names:
        node = tails
        for segment in reversed(name.split("/")):
            node = node.setdefault(segment, {})
        node[""] = name

    holding: dict[str, list[tuple[int, int]]] = {}
    stack: list[tuple[int, set[str]]] = []
    for pos, token in heapq.merge(
        (
            (m.start(), m.group(0))
            for m in _BRACKET_OR_NEWLINE_RE.finditer(scan)
        ),
        (
            (m.start(), m.group(0))
            for m in _AUTOLINK_PAGE_NAME_RE.finditer(tracwiki)
        ),
    ):
        if token == "[":
            stack.append((pos, set()))
        elif token == "]":
            if stack:
                start, found = stack.pop()
                for name in found:
                    holding.setdefault(name, []).append((start, pos))
        elif token == "\n":
            stack.clear()
        elif stack:
            node = tails
            for segment in reversed(token.split("/")):
                node = node.get(segment)
                if node is None:
                    break
                if "" in node:
                    stack[-1][1].add(node[""])
    return holding


def _written_at(text: str, pages: set[str]) -> dict[str, list[int]]:
    """Where each of ``pages`` occurs in ``text``, offsets ascending."""
    # A trie of the pages reversed, walked back from every offset.
    trie: dict[str, Any] = {}
    for page in pages:
        if len(page) <= _MAX_WRITTEN_PAGE:
            node = trie
            for char in reversed(page):
                node = node.setdefault(char, {})
            node[""] = page
    found: dict[str, list[int]] = {}
    if not trie:
        return found
    for end in range(len(text)):
        node, at = trie, end
        while at >= 0 and text[at] in node:
            node = node[text[at]]
            if "" in node:
                found.setdefault(node[""], []).append(at)
            at -= 1
    return found


def _shown_elsewhere(
    tracwiki: str,
    anchors,
    holding: dict[str, list[tuple[int, int]]],
) -> Counter[str]:
    """For each name in ``holding``, the anchors with an href that read
    it and are certainly not the bare word itself."""
    shown: Counter[str] = Counter()
    beside: Counter[tuple[str, str]] = Counter()
    for anchor in anchors:
        text = anchor.text.replace(_ZERO_WIDTH_ICON, "")
        if not anchor.href or anchor.href.startswith("#"):
            continue
        if text not in holding:
            continue
        page = None
        if "wiki" in anchor.classes:
            page = _wiki_href_page(anchor.href)
            if page is not None:
                page = re.split(r"[#?]", page, maxsplit=1)[0]
        if page == text:
            continue
        # A bare word can resolve beside or above the current page; then
        # that page's full name is not written in any of its brackets.
        if page is not None and page.endswith(f"/{text}"):
            beside[text, page] += 1
        else:
            shown[text] += 1

    written = _written_at(tracwiki, {page for _, page in beside})
    # Per name, the pairs' opens in order and the furthest close so far:
    # some pair holds a span if one opening before it closes after it.
    reach: dict[str, tuple[list[int], list[int]]] = {}
    for (name, page), count in beside.items():
        if name not in reach:
            pairs = sorted(holding[name])
            reach[name] = (
                [start for start, _ in pairs],
                list(accumulate((end for _, end in pairs), max)),
            )
        opens, furthest = reach[name]
        for start in written.get(page, ()):
            at = bisect_right(opens, start)
            if at and furthest[at - 1] >= start + len(page):
                shown[name] += count
                break
    return shown


# A BARE attachment reference in source (ticket #113): `attachment:FILE`
# or `[attachment:FILE label]`. FILE is `_ATTACHMENT_FILE`, which
# excludes whitespace, `]`, `:`, both quote characters and the
# delimiters Trac ends a bare link at (`<>,;()`), so a quoted filename
# is never captured (those stay errors -- conservative).
#
# Two lookaheads. The first, "no filename character follows", is what
# makes the capture maximal: without it, for `attachment:ab:wiki:Page`
# the engine backtracks from `ab` to `a` (next char `b`, not a colon)
# and counts a QUALIFIED link as the bare token `a`. The second refuses
# a `:realm:` tail -- the qualified form Trac resolves itself -- but
# lets a sentence colon (`attachment:x.jpg: the picture`) through.
# `(?<![\w:!])`: `foo:attachment:x` is an InterTrac reference, and
# `!attachment:x` is escaped, renders no anchor, and so must not spend
# the budget an unescaped token's anchor needs.
_BARE_ATTACHMENT_RE = re.compile(
    r"(?<![\w:!])attachment:("
    + _ATTACHMENT_FILE
    + r"+)(?!"
    + _ATTACHMENT_FILE
    + r")(?!:[A-Za-z])"
)


def _bare_attachment_counts(
    tracwiki: str, attachment_names: frozenset[str]
) -> int:
    """How many bare attachment tokens in the source name a file that
    IS attached to the write's target -- outside code spans and fences.
    Each one is entitled to clear one `missing attachment` anchor.

    Trac drops sentence punctuation from the end of a bare link
    (`attachment:x.jpg.` links `x.jpg`), so the captured name is
    stripped of a trailing `.`, `!` or `?` before the comparison."""
    scan = blank_inline_code_spans(
        blank_code_fences(tracwiki), triple_brace=True
    )
    return sum(
        1
        for match in _BARE_ATTACHMENT_RE.finditer(scan)
        if match.group(1).rstrip(".!?") in attachment_names
    )


# An unlabelled local ticket short link as rendered: `ticket:12's`. The
# digits are ASCII on purpose -- Trac's own `ticket:` pattern is.
_LOCAL_TICKET_TEXT_RE = re.compile(r"ticket:([0-9]+)(.+)", re.DOTALL)

# A `'` followed by a LOWERCASE ASCII letter, after at least one stem
# character: where a wiki page name stops being a page and starts being
# the writer's suffix (`WikiStart's`, `'t`, `'ll`, `'re`, `'ve`, `'d`).
# A capital is a name (`O'Brien`). Hyphen and slash are deliberately NOT
# here: real page names use both (`Projects/trac-mcp-server`).
_WIKI_PAGE_TAIL_RE = re.compile(r"(?<=.)'[a-z]")

# The tail shapes of a local TICKET link that were rendered live: it
# starts with `-` or `/`, or with `'` and a letter.
_LOCAL_TICKET_TAIL_RE = re.compile(r"[-/]|'[^\W\d_]")


def _local_captured_tail(
    anchor: Any,
) -> tuple[str, str, str, str] | None:
    """`(token, resolved_as, subject, suggestion)` when this `missing`
    anchor is an UNLABELLED local short link that Trac extended with the
    text after it, else None (ticket #163).

    Shape only. Nothing here asks whether the stem (`ticket:12`,
    `WikiStart`) exists, so the caller's message says "if you meant"
    and never asserts it does.

    Two realms, two shapes:

    * `ticket:` -- the anchor text is `ticket:<digits><tail>` and the
      tail starts with `-` or `/`, or with `'` followed by a letter:
      the shapes rendered live. Anything else (`ticket:12:5`,
      `ticket:12.5`, a `#`/`?` fragment or query, an alphanumeric that
      would be a longer token) is not vouched for and stays
      `missing_local_target`. A missing ticket anchor has no href, so
      the TEXT is read. The suggestion is the bare form, `#12's`, which
      needs no bracket.
    * `wiki:` -- the anchor's text is exactly `wiki:` plus the page
      name from its href, and that name holds a `'` followed by a
      lowercase ASCII letter after a non-empty stem (`O'Brien` is a
      name, not a possessive). The tail starts at the `'`. A `#`
      fragment or `?` query in the href after the page gives None: the
      split is not the whole story there. The suggestion is
      `[[stem]]tail`.

    A LABELLED form (`[ticket:12's label]` renders `label`;
    `[wiki:WikiStart's]` renders `WikiStart's`) fails the text test, and
    that is the point: the writer typed the whole target there and Trac
    did not extend it, so `missing_local_target` is the right code.
    """
    text = anchor.text.replace(_ZERO_WIDTH_ICON, "")
    if "ticket" in anchor.classes:
        match = _LOCAL_TICKET_TEXT_RE.fullmatch(text)
        if not match:
            return None
        digits, tail = match.groups()
        if not _LOCAL_TICKET_TAIL_RE.match(tail):
            return None
        return (
            f"ticket:{digits}",
            text,
            f"ticket {digits}",
            f"#{digits}{tail}",
        )
    if "wiki" in anchor.classes and anchor.href:
        if re.search(r"[#?]", anchor.href):
            return None
        page = _wiki_href_page(anchor.href)
        if page is None:
            return None
        if text != f"wiki:{page}":
            return None
        cut = _WIKI_PAGE_TAIL_RE.search(page)
        if not cut:
            return None
        stem, tail = page[: cut.start()], page[cut.start() :]
        return (
            f"wiki:{stem}",
            text,
            f"page {stem}",
            f"[[{stem}]]{tail}",
        )
    return None


def _check_missing_local_target(
    facts: PreviewFacts,
    tracwiki: str,
    attachment_names: frozenset[str] | None = None,
) -> list[dict]:
    """A dead local wiki-page target (`class="missing wiki"`), including
    a hand-built relative URL that resolved to a nonexistent page
    (row 13) -- split by ticket #79 into the population somebody
    authored and the population Trac auto-linked out of prose.

    Two entirely different things produce a `missing wiki` anchor, and
    THE RENDER CANNOT TELL THEM APART: an authored link to a page that
    does not exist, and an ordinary CamelCase word Trac linkified
    whether or not anybody meant it as a reference. Ticket #79 measured
    291 findings across two stores, of which 122 were the second kind
    -- 48 correct documents that #64's blocking error column would have
    refused, including one comment whose offending text was
    `"WiFi"/"LoRa"` inside a sentence quoting this exact defect.

    So the incidental population keeps its signal at `warning` and
    stops refusing writes, while `missing_local_target` keeps its name,
    its `error` severity and the 169 authored findings.

    THREE GATES, not one. Ticket #79 section 5 proposed a single test
    -- does the anchor's text still occur bare once link syntax is
    blanked -- and that test alone introduces a false negative, which
    is the one direction this ticket must not move in. `See [[Page]].
    The Page is missing.` renders exactly ONE anchor, from the authored
    `[[Page]]`, because `Page` is a single hump Trac does not
    auto-link; but `Page` does occur bare in the remainder, so the
    one-test form downgrades a genuinely dead link. The shape gate in
    `_autolinked_page_name` is what keeps that row an error.

    WITHOUT AN HREF (ticket #368) an authored link's anchor reads like
    the bare word, so brackets are counted and no target is read: a link
    displays X only if X stands inside its brackets. Each bracket pair
    holding X, less each anchor with an href that reads X and is not the
    word itself, keeps one href-less missing anchor an error. Known
    limit: markup inside the word (`Trac'''Client'''`) is not seen.

    COUNTING, not a boolean, so a mixed document reports both. A
    document carrying `[[TracClient]]` AND the prose word `TracClient`
    renders two identical anchors; a boolean answers "yes, it occurs
    bare" for the whole document and downgrades both, losing the dead
    link while reporting zero errors. That is ticket #70's residual
    arriving through a new door. Counting bare occurrences per target
    and spending them one anchor at a time reports one of each.

    Which anchor of a matched pair carries which code is arbitrary --
    they are byte-identical in `facts`, so the evidence dicts are
    indistinguishable and only the counts carry meaning. Accepted the
    way #59 comment 8's same-label residual was, and for the same
    reason: separating them needs source positions the render does not
    have.

    NO SOURCE MEANS NO DOWNGRADE. `build_verify_warnings` passes
    `tracwiki=""` when `render_check` could not pair a source with the
    render. With no source there is no discriminator, so every anchor
    stays an error -- unchanged behaviour -- rather than being
    downgraded for lack of evidence, which would fail silent.

    UNREACHABLE ON A HOST WITH `[wiki] ignore_missing_pages` SET.
    Ticket #106: that option makes both the bare-word rule and the
    `[CamelCase label]` bracket rule return the plain label instead of
    a `missing`-classed anchor, so this check -- and
    `incidental_wiki_autolink` with it -- sees nothing to report for
    either form on such a host. `[wiki:X]`/`[[X]]`/`wiki:X` still
    render missing regardless, so an authored dead link stays caught.
    No source-side change here: this docstring is the record, for a
    host without the option, of what the check still does.

    ATTACHMENT LINKS IN A CONTEXT-FREE RENDER (ticket #113). The
    pre-write render is `wiki.wikiToHtml`, which has no page or ticket
    to resolve against. Measured on the live server, EVERY `attachment:`
    form renders there as `<a class="missing attachment">LABEL</a>` with
    no href -- `[attachment:x.jpg label]` -> `label`, bare
    `attachment:x.jpg` -> `attachment:x.jpg` -- so a valid same-page
    link was refused as `missing_local_target`. The fully qualified
    `attachment:FILE:wiki:PAGE` does resolve there (a real href when the
    attachment exists, `missing attachment` when it does not).

    `attachment_names` is the set of file names attached to the target
    of the write, or None when there is no such context (every caller
    with no target, and a list call that failed): None reproduces the
    behaviour before this ticket exactly. With a set, the same COUNTING
    technique as above applies: each BARE token in the source (code
    spans and fences blanked) whose file is in the set is entitled to
    clear ONE `missing`+`attachment` anchor, spent one anchor at a time.
    Which anchor of an identical pair is cleared is arbitrary; only the
    counts carry meaning. Qualified forms are never counted -- Trac
    resolved those itself, so their `missing` render is a genuinely
    missing attachment -- and neither are quoted filenames. A token
    whose file is not attached clears nothing and stays an error, and a
    `missing wiki` anchor is never eligible.

    Known residual: a bare `attachment:` token sitting inside another
    link's label (`[wiki:X attachment:ok.jpg]`) is still counted
    although Trac renders no anchor for it, so it can clear one
    genuinely dead anchor. Accepted -- before #113 every such link was
    refused.

    A CAPTURED TAIL IS ITS OWN CODE (ticket #163). `ticket:12's` and
    `wiki:WikiStart's` render a `missing` anchor because Trac's
    short-link grammar ran the target through the `'`, not because the
    writer named a dead target -- ticket 12 and the page both exist. The
    old message ("does not exist on this instance") sent the writer to
    change the target. `_local_captured_tail` recognises that SHAPE on
    an unlabelled anchor and the anchor gets `local_target_captured_tail`
    INSTEAD of `missing_local_target`, with the fix attached. Only this
    final append is affected: the incidental-autolink and attachment
    budgets above run first and are untouched. Severity is unchanged
    (error to error), so the set of refused writes does not move. The
    stem is deliberately not probed; a dead stem is caught on the retry.

    MISSING CAN MEAN HIDDEN (ticket #361). For some links Trac renders a
    target this account may not view exactly like an absent one;
    `_missing_problem` knows them and the message says both. Still an
    error: nothing here can tell the two apart.
    """
    budget = _bare_autolink_counts(tracwiki) if tracwiki else {}
    attachment_budget = (
        _bare_attachment_counts(tracwiki, attachment_names)
        if attachment_names and tracwiki
        else 0
    )
    # How many href-less anchors of each name no bracket accounts for.
    # The source is scanned only when there is such an anchor.
    spare = Counter(
        a.text.replace(_ZERO_WIDTH_ICON, "")
        for a in facts.anchors
        if a.href is None
        and "wiki" in a.classes
        and "missing" in a.classes
    )
    if spare and tracwiki:
        holding = _pairs_holding(
            tracwiki, {n for n in spare if _is_autolink_page_name(n)}
        )
        spare -= Counter(
            {name: len(pairs) for name, pairs in holding.items()}
        ) - _shown_elsewhere(tracwiki, facts.anchors, holding)
    warnings = []
    for anchor in facts.anchors:
        if "missing" not in anchor.classes:
            continue
        if attachment_budget > 0 and "attachment" in anchor.classes:
            attachment_budget -= 1
            continue
        page = _autolinked_page_name(anchor)
        if page is not None and anchor.href is None:
            if spare[page] <= 0:
                page = None
        if page is not None and budget.get(page, 0) > 0:
            budget[page] -= 1
            if anchor.href is None:
                spare[page] -= 1
            warnings.append(
                _warning(
                    "incidental_wiki_autolink",
                    "warning",
                    f"'{page}' is a bare CamelCase word, so Trac "
                    "auto-linked it to a page that does not exist -- "
                    "nothing here was authored as a link. Write "
                    f"'!{page}' to keep it as plain text.",
                    {
                        "href": anchor.href,
                        "text": anchor.text,
                        "suggestion": f"!{page}",
                    },
                )
            )
            continue
        captured = _local_captured_tail(anchor)
        if captured is not None:
            token, resolved_as, subject, suggestion = captured
            warnings.append(
                _warning(
                    "local_target_captured_tail",
                    "error",
                    f"'{resolved_as}' rendered as a dead link: Trac "
                    "took the text after the target into the target "
                    f"itself, so it points at '{resolved_as}' and not "
                    f"at '{token}' -- if you meant {subject}, end the "
                    "link before the suffix and write "
                    f"'{suggestion}'. Rephrasing so the reference ends "
                    "the clause avoids the capture entirely.",
                    {
                        "href": anchor.href,
                        "text": anchor.text,
                        "token": token,
                        "resolved_as": resolved_as,
                        "suggestion": suggestion,
                        # The code this finding replaced, so an existing
                        # `allow missing_local_target` pragma still
                        # passes it (`build_warnings`).
                        "replaces_code": "missing_local_target",
                    },
                )
            )
            continue
        warnings.append(
            _warning(
                "missing_local_target",
                "error",
                f"Link labeled '{anchor.text}' targets "
                f"{_missing_problem(anchor)}",
                {"href": anchor.href, "text": anchor.text},
            )
        )
    return warnings


def _missing_problem(anchor: Any) -> str:
    """What a ``missing`` anchor targets and what is wrong with it.

    Ticket #361: for some links Trac renders a target the account may
    not view like an absent one, so "does not exist" can be false. Read
    from Trac 1.6; the ticket and attachment forms were also rendered
    there as a restricted account:

    * ``#N``/``ticket:N``, ``attachment:``, ``source:`` and ``export:``
      links get the bare class in both cases. An attachment link in a
      render with no page or ticket is missing too, wherever the file
      is, so "did not find" is all that is said of it.
    * ``changeset:`` and ``log:`` links carry Trac's reason as title,
      "No permission to view changeset ..." included, so it is quoted.
    * ``comment:N:ticket:M`` is looked up whatever the account may view,
      and only a dead one is ``missing``. It carries a title too.
    * A wiki link the account may not view is ``forbidden``, not
      ``missing`` (:func:`_check_forbidden_local_target`).
    """
    classes = anchor.classes
    target = None
    if "attachment" in classes:
        target = "an attachment that Trac did not find here"
    elif "ticket" in classes and not anchor.title:
        target = "a ticket that does not exist on this instance"
    elif "changeset" in classes or "source" in classes:
        if anchor.title:
            return (
                "a repository target that Trac did not resolve: "
                f"{anchor.title}"
            )
        target = "a repository path that Trac did not find here"
    elif "export" in classes:
        target = "a repository path that Trac did not find here"
    if target is None:
        return (
            f"{anchor.href or '(unknown href)'}, which does not exist "
            "on this instance."
        )
    return (
        f"{target} or that this account may not view (Trac renders both "
        "the same). If it does exist, keep the link and add "
        "'preview-checks: allow missing_local_target'."
    )


# How many labels `local_target_forbidden` prints, and how much of each;
# the evidence holds them all. An account without WIKI_VIEW gets one such
# anchor for every CamelCase word.
_MAX_FORBIDDEN_LABELS = 10
_MAX_FORBIDDEN_LABEL_CHARS = 80


def _check_forbidden_local_target(facts: PreviewFacts) -> list[dict]:
    """Wiki links this account may not follow (ticket #361), as ONE
    advisory finding per rendered text (each comment is its own).

    Without ``WIKI_VIEW`` on the target Trac gives a wiki link the class
    ``forbidden`` and no href, for an existing and an absent page alike,
    so a dead link there would otherwise pass as clean. The author cannot
    act on it, so it never blocks.

    Wiki links only: Trac marks a ``comment:N:ticket:M`` or ``report:N``
    link ``forbidden`` after it found the target, so those are verified.
    """
    labels = [
        " ".join(a.text.replace(_ZERO_WIDTH_ICON, "").split())
        for a in facts.anchors
        if "forbidden" in a.classes and "wiki" in a.classes
    ]
    if not labels:
        return []
    texts = list(dict.fromkeys(labels))
    shown = ", ".join(
        f"'{t[:_MAX_FORBIDDEN_LABEL_CHARS]}'"
        for t in texts[:_MAX_FORBIDDEN_LABELS]
    )
    if len(texts) > _MAX_FORBIDDEN_LABELS:
        shown += f" and {len(texts) - _MAX_FORBIDDEN_LABELS} more"
    return [
        _warning(
            "local_target_forbidden",
            "info",
            f"{len(labels)} wiki link(s) to pages this account may not "
            f"view: {shown}. Trac does not say whether such a page "
            "exists -- not verified, not necessarily clean.",
            {"texts": texts},
        )
    ]


def _check_pr_number_as_ticket(
    tracwiki: str, facts: PreviewFacts
) -> list[dict]:
    """Ticket #105. `PR #100`, `pull request #100`, `merge request #100`
    outside a code span -- `#100` autolinks to THIS instance's ticket
    100 regardless of whether that ticket exists, so the sentence reads
    as a Trac reference it never meant to make. The old `bare_ticket_ref`
    warning did fire here, but it fired on every legitimate ticket
    citation too (598 lines in one week's write responses, per the
    ticket), so in practice nobody read it before the write landed --
    and ticket #151 removed it for that reason. This is its own code
    specifically so this one shape can block.

    Verified against `facts.anchors`, not source alone: a source-only
    match cannot tell a live `PR #100` from one somebody had already
    escaped, and a false positive here refuses a write for no reason.
    """
    scan_text = blank_inline_code_spans(
        blank_code_fences(tracwiki), triple_brace=True
    )
    warnings = []
    for match in _PR_NUMBER_AS_TICKET_RE.finditer(scan_text):
        raw = match.group(0)
        target = f"#{match.group(1)}"
        linked = any(
            "ticket" in a.classes
            and "ext-link" not in a.classes
            and a.text.replace(_ZERO_WIDTH_ICON, "") == target
            for a in facts.anchors
        )
        if not linked:
            continue
        suggestion = raw.replace("#", "")
        warnings.append(
            _warning(
                "pr_number_as_ticket",
                "error",
                f"'{raw}' renders as a link to this instance's ticket "
                f"{match.group(1)} -- a GitHub/GitLab PR number, not a "
                f"Trac ticket. Write '{suggestion}' instead.",
                {"token": raw, "suggestion": suggestion},
            )
        )
    return warnings


def _check_bare_ref_shadows_prefixed(
    tracwiki: str, facts: PreviewFacts, own_prefix: str | None = None
) -> list[dict]:
    """Ticket #105. A bare `#N` that resolves to THIS instance's own
    ticket N, in a document that ALSO carries `<prefix>:#N` for the
    same N -- almost always the same reference, meant for that other
    instance, typed once correctly and once as if the prefix still
    applied.

    The prefixed token only counts when it is itself CONFIGURED (an
    anchor whose text matches it, the same test
    `_check_unconfigured_intertrac_prefix` uses for "configured"): an
    unconfigured prefix never produces a real link, so it cannot read
    as a correct cross-instance reference for the bare form to be
    confused with -- that population is `unconfigured_intertrac_prefix`'s.

    ``own_prefix`` excludes the one case "configured" alone cannot:
    verified live against this host (2026-09-26), a SELF-prefixed token
    -- ``own_prefix:#N`` written on the instance ``own_prefix`` names --
    now resolves too, because the operator has since added self-entries
    to `[intertrac]` (auto_pm:#155). `Reference/trac/InterTrac` still
    documents a table omitting its own two lines, which was true when
    this ticket was filed and may be true again; either way, when it
    resolves, ``own_prefix:#N`` and bare ``#N`` written on that same
    instance name the identical ticket, not two different ones -- there
    is no shadow to report. ``own_prefix=None`` (the default) treats
    every configured prefix as foreign, matching the pre-self-entry
    host and every caller that cannot supply this context.

    A lone bare foreign reference with no prefixed twin in the same
    document is NOT caught -- there is nothing here to shadow it, and
    telling that case apart from an ordinary same-instance reference
    would need knowing what the author meant, not just what they wrote.
    That population is not a finding at all: ``render_check``'s text
    output lists every resolved local ticket once, with its summary, on
    its ``Ticket refs`` line (ticket #151), which is where a mistyped
    number that hit an existing ticket shows up.
    """
    scan_text = blank_code_fences(tracwiki)
    code_span_texts = list(facts.code_spans)
    prefixed_by_number: dict[str, str] = {}
    for match in _PREFIX_TICKET_RE.finditer(scan_text):
        raw = match.group(0)
        if any(_code_span_contains(raw, s) for s in code_span_texts):
            continue
        if (
            own_prefix is not None
            and raw.split(":", 1)[0] == own_prefix
        ):
            continue
        configured = any(
            _prefix_boundary_match(
                raw, a.text.replace(_ZERO_WIDTH_ICON, "")
            )
            for a in facts.anchors
        )
        if not configured:
            continue
        number = raw.rsplit("#", 1)[1]
        prefixed_by_number.setdefault(number, raw)

    if not prefixed_by_number:
        return []

    warnings = []
    for anchor in facts.anchors:
        if (
            "ticket" not in anchor.classes
            or "ext-link" in anchor.classes
        ):
            continue
        text = anchor.text.replace(_ZERO_WIDTH_ICON, "")
        if not text.startswith("#"):
            continue
        prefixed = prefixed_by_number.get(text[1:])
        if prefixed is None:
            continue
        warnings.append(
            _warning(
                "bare_ref_shadows_prefixed",
                "error",
                f"'{text}' resolves to THIS instance's own ticket "
                f"{text[1:]}, but the document also references "
                f"'{prefixed}' -- likely the same reference, meant "
                f"for that other instance. Write '{prefixed}' here too.",
                {"bare": text, "prefixed": prefixed},
            )
        )
    return warnings


def _check_dangling_comment_ref(
    tracwiki: str,
    known_comment_numbers: frozenset[int] | None,
) -> list[dict]:
    """Ticket #105. A bare `comment:N` -- not scoped to another ticket
    with `ticket:M#comment:N` or `comment:N:ticket:M` (#108) -- where
    the ticket THIS write targets has no comment N. Trac renders both forms as ordinary text (there is no
    `missing` class for a dead `comment:N` the way there is for a wiki
    or ticket target), so this is invisible on the render entirely;
    catching it needs the ticket's own comment numbers, not the HTML.

    ``known_comment_numbers`` is the set of comment numbers that exist
    on the ticket right now, PLUS the number this write's own comment
    will become if it posts one -- "counting the comment being
    written" is the ticket's own phrasing, since a comment legitimately
    referencing its own number by the time a reader sees it is not a
    defect. Computing that set needs the ticket's changelog, which this
    module has no way to fetch -- ``None`` (the default, and every
    caller before this ticket) means no ticket context was available
    and this check does not run, the same convention
    `_check_missing_intertrac_realm` uses for `local_intertrac_bases`.
    """
    if known_comment_numbers is None:
        return []
    scan_text = blank_inline_code_spans(
        blank_code_fences(tracwiki), triple_brace=True
    )
    scan_text = _blank_union(
        scan_text, (_TICKET_COMMENT_SCOPED_RE, _URL_RUN_RE)
    )
    warnings = []
    for match in _BARE_COMMENT_REF_RE.finditer(scan_text):
        number = int(match.group(1))
        if number in known_comment_numbers:
            continue
        raw = match.group(0)
        warnings.append(
            _warning(
                "dangling_comment_ref",
                "error",
                f"'{raw}' -- this ticket has no comment {number}. If "
                f"this means a comment on another ticket, scope it as "
                f"'ticket:M#comment:{number}'.",
                {"token": raw, "n": number},
            )
        )
    return warnings


def _prefix_boundary_match(raw: str, candidate: str) -> bool:
    """True if `candidate` is `raw` verbatim, or `raw` with trailing
    punctuation the token regex's greedy `\\S+` glued on -- i.e.
    `candidate` is a prefix of `raw` and whatever follows isn't a
    continuation of the same identifier. `candidate` comes from Trac's
    OWN render (an anchor's text, or the resolved-form prefix of its
    title) -- using that as the true boundary, instead of guessing it
    from a punctuation character class, is what makes this robust to
    trailing backtick/hyphen/angle-bracket/etc without enumerating them
    (ticket #57 comment 6: the class can never be complete; comment 7's
    fix). Rejects a genuinely different, longer token (more digits, more
    path) rather than just anything that happens to start the same way
    -- comment 8's `tail` check is what makes this a boundary match
    rather than a bare prefix check."""
    if not raw.startswith(candidate):
        return False
    if len(raw) == len(candidate):
        return True
    tail = raw[len(candidate)]
    return not (tail.isalnum() or tail == "_")


def _code_span_contains(raw: str, code_span_text: str) -> bool:
    """True if `code_span_text` contains `raw`, or contains `raw` with
    trailing punctuation stripped one character at a time (the same
    greedy-`\\S+`-glued-on garbage `_prefix_boundary_match` handles for
    anchors). Containment, not a prefix check -- a code span legitimately
    contains MORE than the token (surrounding prose, e.g. `` `see
    auto_pm:wiki:Index here` ``), which a naive `_prefix_boundary_match`
    call would have broken (comment 8 caught this: `_prefix_boundary_match`
    asks whether `code_span_text` is a prefix of `raw`, backwards for
    this case).

    Note the limit of that stripping, and why it is acceptable: it gives
    up at the first alphanumeric or underscore, so it cannot walk back
    across a whole word. It therefore cannot recover from a token that
    over-ran a code span's closing delimiter and swallowed the following
    text -- which is precisely what ticket #61 measured. That is fixed at
    the boundary instead: `_PREFIX_REALM_RE` no longer crosses a
    backtick, so a token that starts inside a code span now ends inside
    it, and this helper is never asked to recover from that case. The
    same holds for a bracket's `]` (ticket #148): a token that starts
    just after `[` ends before the closing `]`."""
    candidate = raw
    while candidate:
        if candidate in code_span_text:
            return True
        tail = candidate[-1]
        if tail.isalnum() or tail == "_":
            return False
        candidate = candidate[:-1]
    return False


# The target of an InterTrac dispatcher href, percent-encoded -- e.g.
# ".../intertrac/%2387" (`#87`) or ".../intertrac/%2387%27s" (`#87's`).
# This is Trac's OWN resolved dispatch target: it is literally what the
# link dispatches on, which is why ticket #70's fix reads it instead of
# comparing a source token against anchor text.
#
# EVERYTHING after `/intertrac/` up to a `?`, `#` or the end (ticket
# #163). This is `targets._INTERTRAC_TARGET_RE`, imported rather than
# copied. The pattern here used to be `/intertrac/([^/?#]+)\Z`, which
# matched NOTHING for `auto_pm:#3/#4`, whose href is
# ".../intertrac/%233/%234": the `[^/?#]+` group cannot span the `/`,
# and the `\Z` then fails after `%233`, so the check never ran and
# stayed silent on a dead link. Dropping the `\Z` also means an href
# that carries a query string is now accepted (the target stops at `?`).
# The name `_INTERTRAC_HREF_TARGET_RE` is an alias made at the import.

# A clean short-link target: `#` and digits, nothing else.
_CLEAN_TICKET_TARGET_RE = re.compile(r"\A#\d+\Z")

# The leading short-link part of a target; whatever follows it is text
# Trac swallowed in.
_TICKET_TARGET_PREFIX_RE = re.compile(r"\A#\d+")


def _check_captured_punctuation(facts: PreviewFacts) -> list[dict]:
    """A short link whose dispatcher target swallowed trailing text, so
    it renders as a live link onto a ticket that does not exist (ticket
    #59 comment 1, rebuilt on ticket #70).

    '''Judged from the anchor's href, not by pairing it with a source
    token.''' The href's `/intertrac/` segment is Trac's own dispatch
    target, so `#87's` is a dead reference no matter what else the
    document contains. That removes the document-global comparison this
    check used to depend on, and with it two measured defects:

    * ticket #70 -- the previous implementation asked whether ANY anchor
      in the document matched the token, so a CORRECT reference to the
      same ticket elsewhere satisfied the match and silenced the broken
      one, reporting zero errors on a document carrying a dead link;
    * ticket #78 -- and in the other direction, a token in the LABEL of
      an ordinary external link was compared against that link's own
      anchor text, reporting a dead InterTrac dispatch for a link that
      never dispatched at all. An external href simply is not an
      InterTrac dispatcher href, so that shape is now unreachable.

    Scoped to the ticket form deliberately. The realm form's greedy
    token match pulls the captured text into the token itself, so this
    check was always silent on it; what catches that shape is
    `_check_target_probes`, which live-probes each anchor and is
    per-anchor already. Measured on the deployed daemon 2026-09-03:
    `auto_pm:wiki:Index's` reports `missing_cross_instance_target`.

    The `\\d+`-then-remainder split is what keeps a genuinely different,
    longer ticket out: `#871` is a clean target, not `#87` plus a `1`.

    '''A `/` after the ticket token is a captured tail too (ticket
    #163).''' `auto_pm:#3/#4` dispatches on `#3/#4` -- href
    `.../intertrac/%233/%234` -- and `#3` plus `/#4` is the same shape
    as `#3` plus `-#5`. `/` IS a legitimate target character after a
    wiki page (`wiki:Foo/Bar`), but such a target does not begin with
    `#N`, so it never reaches the prefix split. The href pattern used to
    match NOTHING for such an href (`/intertrac/([^/?#]+)\\Z` cannot
    span the inner `/`, and its `\\Z` then fails), which is why this was
    silent; dropping the `\\Z` also means an href that carries a query
    string is now accepted. On a same-host prefix the realm check read
    the slash as a page path missing `wiki:` -- `is_missing_realm_href`
    now leaves a `%23`-led target to this check, so there is one
    diagnosis, not two.

    The LOCAL realm forms (`ticket:12's`) never render an InterTrac
    dispatcher href, so they are `_check_missing_local_target`'s, as
    `local_target_captured_tail`.
    """
    warnings = []
    for anchor in facts.anchors:
        match = _INTERTRAC_HREF_TARGET_RE.search(anchor.href or "")
        if not match:
            continue
        target = unquote(match.group(1))
        if _CLEAN_TICKET_TARGET_RE.match(target):
            continue
        prefix = _TICKET_TARGET_PREFIX_RE.match(target)
        if not prefix:
            continue
        tail = target[prefix.end() :]
        text = anchor.text.replace(_ZERO_WIDTH_ICON, "")
        # The reference the author meant is the rendered text without
        # the swallowed tail -- the same `token` value the pre-#70
        # implementation reported, so nothing downstream changes shape.
        token = text[: -len(tail)] if text.endswith(tail) else text
        evidence: dict[str, Any] = {
            "token": token,
            "resolved_as": text,
            "href": anchor.href,
        }
        suggestion = _bracket_form_for_captured_token(token, tail)
        if suggestion is not None:
            evidence["suggestion"] = suggestion
        if "/" in tail:
            # Before #163 a `/` tail was `missing_intertrac_realm` (local
            # base) or silent (off-host); an `allow` pragma for the realm
            # code must reproduce that pass, so name it for the filter.
            evidence["replaces_code"] = "missing_intertrac_realm"
        warnings.append(
            _warning(
                "intertrac_target_captured_punctuation",
                "error",
                f"'{token}' rendered as a link, but Trac captured "
                f"trailing text into the target: it dispatches on "
                f"'{text}', not the reference you wrote. The prefix is "
                "fine; the link is dead. Rephrasing so the reference "
                "ends the clause avoids the capture entirely.",
                evidence,
            )
        )
    return warnings


# A `#N` ticket reference inside a captured tail.
_TAIL_TICKET_REF_RE = re.compile(r"#(\d+)")

# The only `#`-bearing tails whose bracket form was rendered live: one or
# more `-#N` / `/#N` links in a row.
_TAIL_TICKET_CHAIN_RE = re.compile(r"(?:[-/]#\d+)+")


def _bracket_form_for_captured_token(
    token: str, tail: str
) -> str | None:
    """The bracket form that stops Trac swallowing `tail` into the
    target, or None when the token is not the expected shape.

    `auto_pm:#87's` becomes `[auto_pm:#87 #87]'s`: the bracket form
    from auto_pm:wiki:Rules/trac/PreferInterTracLinks's decision table
    ends the target at the space, so the possessive stays outside it.
    The label is the token's own suffix (`#87`), which keeps the
    rendered text as close to what the author typed as the fix allows.

    '''Every `#N` in a `[-/]#N` tail gets the SAME prefix bracket''' (ticket
    #163): `auto_pm:#3-#5` becomes `[auto_pm:#3 #3]-[auto_pm:#5 #5]` and
    `auto_pm:#3/#4` becomes `[auto_pm:#3 #3]/[auto_pm:#4 #4]`. Leaving
    the tail's `#5` bare, as this builder first did, renders silent but
    links THIS instance's ticket 5 -- the wrong project -- which is
    worse than the refusal it was meant to fix. The prefixing applies
    only when the WHOLE tail is a chain of `-#N` / `/#N` (the measured
    shapes). A tail with `#` in any other shape (`-x#12`, `/#5abc`)
    gets NO suggestion: a bracket form that was never rendered is not
    offered. A tail with no `#` (`'s`, `-ish`) is carried over
    untouched.

    **Verified against the live daemon before being emitted as advice.**
    The `'s` and `-ish` forms (2026-09-04): the defect line reports
    `intertrac_target_captured_punctuation` and this exact replacement
    renders silent, with a live anchor. That run did NOT cover a tail
    carrying `#N`, and the first version of this builder was wrong for
    one (ticket #163 comment 1). The two-bracket forms above were
    rendered on /trac_mcp_server on 2026-11-06: two cross-instance
    anchors, zero warnings. A suggestion that had never been rendered
    would be the same guess the check already refuses to make about a
    diagnosis.
    """
    if ":" not in token or not tail:
        return None
    label = token.split(":", 1)[1]
    if not label:
        return None
    rest = tail
    if "#" in tail:
        if not _TAIL_TICKET_CHAIN_RE.fullmatch(tail):
            return None
        prefix = token[: len(token) - len(label)]
        rest = _TAIL_TICKET_REF_RE.sub(
            lambda m: f"[{prefix}#{m.group(1)} #{m.group(1)}]", tail
        )
    return f"[{token} {label}]{rest}"


def _captured_punctuation_anchor(raw: str, anchors) -> Any | None:
    """The anchor whose resolved target is `raw` with trailing text Trac
    swallowed into it, or None (ticket #59 comment 1).

    '''Suppression only since ticket #70.''' The error itself is now
    reported by `_check_captured_punctuation` from the anchor's href.
    This is kept because the unconfigured-prefix check still needs to
    know not to misdiagnose such a token: the anchor's text is the token
    PLUS the swallowed tail, so `_prefix_boundary_match` cannot match it
    and the token would otherwise be reported as an unconfigured prefix
    -- the right-signal/wrong-diagnosis case ticket #59 removed. A false
    suppression here costs at most a missed `unconfigured_intertrac_
    prefix` warning, never a wrong error.

    The exact mirror of `_prefix_boundary_match`: there the ANCHOR's text
    is a prefix of the token; here the TOKEN is a prefix of the anchor's
    text, and what follows is not a continuation of the same identifier.
    Measured against the live daemon: `.`, `,`, `)` and `;` after a short
    link are NOT captured -- Trac stops the token, the anchor text equals
    the token, and those stay correctly silent. `'s` and `-ish` ARE
    captured, producing `intertrac/%2387%27s` -- a link that reads as
    live and dispatches on a ticket that does not exist.

    The `isalnum()`/underscore tail test is what keeps a genuinely
    different, longer token out: an anchor for `auto_pm:#871` starts with
    `auto_pm:#87` too, but continues with a digit, so it is a different
    reference rather than this defect.

    Non-bracketed occurrences only -- its caller's bracketed branch
    compares against a label or a resolved suffix, not the token, so
    "the anchor text starts with the token" carries no meaning there.
    """
    for anchor in anchors:
        text = anchor.text.replace(_ZERO_WIDTH_ICON, "")
        if not text.startswith(raw) or len(text) == len(raw):
            continue
        tail = text[len(raw)]
        if not (tail.isalnum() or tail == "_"):
            return anchor
    return None


def _allowed_codes(*sources: str | None) -> set[str]:
    """Warning codes a `preview-checks: allow ...` pragma opts out of
    (ticket #58). See `_PRAGMA_RE` for why this exists and where the
    pragma goes."""
    allowed: set[str] = set()
    for source in sources:
        if not source:
            continue
        for match in _PRAGMA_RE.finditer(source):
            for code in re.split(r"[,\s]+", match.group(1)):
                if code:
                    allowed.add(code)
    return allowed


def _bracket_label(tracwiki: str, token_end: int) -> str | None:
    """The label text of a `[token label]` construct whose token ends at
    `token_end`, or None if `token_end` isn't inside a bracket at all.

    A bracketed token never contains `]`: `_PREFIX_TICKET_RE`'s `\\b`
    stops before it, and since ticket #148 so does `_PREFIX_REALM_RE`'s
    bracketed alternative. So the forward search from `token_end` finds
    the bracket's own close. With nothing in between -- the no-label shape
    `[token]` -- this returns "". Trac renders a label-less bracket's
    anchor text as the bare resolved suffix (`wiki:Index`, not
    `auto_pm:wiki:Index`), which the caller computes separately; the ""
    tells it to compare against that suffix instead of a real label.

    Until #148 the realm regex swallowed the `]` and anything glued on
    behind it, so this needed a `raw.endswith("]")` shortcut (#57 comment
    8, which caught a configured label-less bracket warned as
    unconfigured) and the caller a cut at the first `]` (#147). Both are
    gone, and with them this helper's `raw` parameter."""
    close = tracwiki.find("]", token_end)
    if close == -1:
        return None
    return tracwiki[token_end:close].strip()


def _check_unconfigured_intertrac_prefix(
    tracwiki: str, facts: PreviewFacts, own_prefix: str | None = None
) -> list[dict]:
    """A `prefix:#N` or `prefix:realm:target` token whose prefix is not in
    the `[intertrac]` table renders as plain text, not a link (rows 16 and
    #57's realm-form fix) -- distinguished from an ordinary colon-shaped
    token that must stay silent (row 10) only by the token's shape itself;
    see the module docstrings on `_PREFIX_TICKET_RE` and `_PREFIX_REALM_RE`.

    Every comparison here is scoped to the one token being checked, not a
    document-global scan -- the original implementation's substring
    checks let a typo'd prefix hide behind an unrelated anchor elsewhere
    in the same document (comment 4's reopen). And every comparison uses
    Trac's own rendered output (an anchor's text/title, a code span's
    content) as the ground truth for where a token actually ends, rather
    than guessing the boundary from a punctuation character class first
    and then comparing guesses (comment 6's reopen: the class can never
    enumerate every character Trac's tokenizer might stop at; comment 7/8
    settled on `_prefix_boundary_match`/`_code_span_contains` instead).

    Known accepted residual (comment 8): two bracketed occurrences with
    the SAME label and the SAME resolved target -- e.g. `[auto-pm:#87
    see]` and `[auto_pm:#87 see]` -- are textually indistinguishable from
    each other, so a typo'd one there stays silent. Resolving that needs
    actual source-position data this function doesn't have; deferred
    rather than risk a heuristic that could misattribute the warning to
    the GOOD occurrence instead (which order-based tie-breaking was
    checked and found to do here, since the anchor is the second
    occurrence's while the first is the dead one).

    Ticket #105: when the token's prefix equals ``own_prefix`` -- the
    rendering instance's own name -- this promotes to `self_intertrac_prefix`
    at `error` instead, with the bare form (the token minus
    ``own_prefix:``) as the suggestion. A self-prefixed token is a special
    case of "unconfigured": `Reference/trac/InterTrac` documents that
    every instance's `[intertrac]` table omits its own two lines, so
    ``own_prefix:#N`` written here can never resolve, not even in
    principle, unlike a genuine typo or an instance that just hasn't been
    added to the table yet. ``own_prefix=None`` (the default, and every
    caller before this ticket) leaves this branch permanently closed and
    reproduces the old behaviour exactly.
    """
    code_span_texts = list(facts.code_spans)
    anchors = facts.anchors
    # Fenced blocks are scanned OUT, not scanned over (ticket #59).
    # Inside a fence Trac renders no anchor at all, so this check's core
    # inference -- "prefix-shaped token, no anchor, therefore the prefix
    # is unconfigured" -- is unsound there, and it reported CONFIGURED
    # prefixes as unconfigured on any page carrying a fenced example of
    # InterTrac syntax (which includes bug reports about InterTrac
    # syntax, so it misfired on its own problem domain). Only inline
    # code spans were ever excluded, via `_code_span_contains` below.
    #
    # `blank_code_fences`, not `_strip_code_fences`: the offsets below
    # index back into `tracwiki` for the bracketed-label logic, so the
    # scanned copy has to be the same length as the original.
    scan_text = _ATTACHMENT_TOKEN_RE.sub(
        _blank_preserving_layout, blank_code_fences(tracwiki)
    )
    warnings = []
    for pattern in (_PREFIX_TICKET_RE, _PREFIX_REALM_RE):
        for match in pattern.finditer(scan_text):
            raw = match.group(0)

            if any(
                _code_span_contains(raw, s) for s in code_span_texts
            ):
                continue

            bracketed = (
                match.start() > 0 and tracwiki[match.start() - 1] == "["
            )
            if bracketed:
                # Both patterns stop a bracketed token before its `]`
                # (the realm form since ticket #148, which made #147's
                # cut here unnecessary), so `match.end()` is where the
                # label, if any, begins.
                label = _bracket_label(tracwiki, match.end())
                if label == "":
                    # No custom label: Trac's anchor text is the
                    # resolved suffix.
                    expected_text = raw.split(":", 1)[1]
                else:
                    expected_text = label
                suffix = raw.split(":", 1)[1]
                configured = expected_text is not None and any(
                    a.text.replace(_ZERO_WIDTH_ICON, "")
                    == expected_text
                    and a.title is not None
                    and _prefix_boundary_match(
                        suffix, a.title.split(" in ", 1)[0]
                    )
                    for a in anchors
                )
            else:
                configured = any(
                    _prefix_boundary_match(
                        raw, a.text.replace(_ZERO_WIDTH_ICON, "")
                    )
                    for a in anchors
                )
                if not configured:
                    # Suppression only (ticket #70): the error is raised
                    # by `_check_captured_punctuation` from the href.
                    # All this decides is that the prefix is NOT
                    # unconfigured, so the token does not fall through
                    # to the wrong diagnosis below.
                    if _captured_punctuation_anchor(raw, anchors):
                        continue
            if configured:
                continue

            prefix = raw.split(":", 1)[0]
            if own_prefix is not None and prefix == own_prefix:
                bare_form = raw[len(own_prefix) + 1 :]
                warnings.append(
                    _warning(
                        "self_intertrac_prefix",
                        "error",
                        f"'{raw}' names this instance's OWN prefix -- "
                        f"every instance's [intertrac] table omits its "
                        f"own two lines, so this can never resolve. "
                        f"Write '{bare_form}' instead.",
                        {"token": raw, "suggestion": bare_form},
                    )
                )
                continue

            warnings.append(
                _warning(
                    "unconfigured_intertrac_prefix",
                    "warning",
                    f"'{raw}' does not match any configured InterTrac "
                    "prefix -- it will render as plain text, not a link.",
                    {"token": raw},
                )
            )
    return warnings


def _cut_tail(pattern: str, tail: str, head: str) -> str:
    """``pattern`` with the one occurrence of ``tail`` replaced by
    ``head``; an import error if it is not found exactly once, so the head
    regexes cannot drift from the converter's patterns silently (#309)."""
    if pattern.count(tail) != 1:
        raise ImportError(
            f"the converter's bracket pattern no longer holds {tail!r} "
            "exactly once; update the head regexes in preview/checks.py"
        )
    return pattern.replace(tail, head)


# The shapes' heads (ticket #309). The numeric shape's two tails
# `(?:[/?#][^\]\n]*)?\]` become "a `/`, `?` or `#`, or the `]`", so the head
# holds no `]` and a head match is a full match ending at the first `]`
# at or after `!` + 2 (`_escaped_bracket_spans` has found it, before the
# next newline). The quoted shape's tail is cut off whole; its end is
# found from the character after the head.
_NUMERIC_HEAD_RE = re.compile(
    _cut_tail(
        _cut_tail(
            _NUMERIC_BRACKET_LINK_RE.pattern,
            r"(?:[/?#][^\]\n]*)?\]",
            r"(?:[/?#]|\])",
        ),
        r"(?:[/?][^\]\n]*)?\]",
        r"(?:[/?]|\])",
    )
)
_QUOTED_HEAD_RE = re.compile(
    _cut_tail(
        _QUOTED_BRACKET_LINK_RE.pattern, r"(?:[^\S\n]+[^\]\n]+)?\]", ""
    )
)
_HSPACE_RE = re.compile(r"[^\S\n]")
_BRACKET_CLOSE_RE = re.compile(r"\]")
_NEWLINE_RE = re.compile(r"\n")


def _escaped_bracket_spans(
    tracwiki: str,
) -> tuple[str, list[tuple[int, int]]]:
    """The bracket shapes the source escapes with Trac's `!`, as spans
    ``(scan, [(start, end), ...])`` (tickets #250, #309): the shape is
    ``scan[start:end]``, one span per escaped occurrence.

    The converter escapes exactly a quoted-bracket shape (#241,
    `_QUOTED_BRACKET_LINK_RE`: `handlers!['get'](req, resp)`) or a numeric
    changeset/log shape (#249, `_NUMERIC_BRACKET_LINK_RE`: `x![0](a, b)`),
    and Trac renders an escaped shape byte for byte: it consumes the `!`
    and shows the text, which the Markdown-link pattern then matches in
    the render. A hand-written TracWiki write that escapes such a shape
    is treated the same way, deliberately: stored pages are edited back
    as TracWiki.

    Every `!` position is scanned, with a head regex per shape
    (`_QUOTED_HEAD_RE`, `_NUMERIC_HEAD_RE`, the converter's patterns
    with their `]`-ended tails cut) matched right after it and the end
    worked out from the next `]` and newline, so adjacent and nested escapes
    (`x!['a']!['b']`, `arr![0]` inside another span's destination) are
    all counted (the equivalence tests against the converter's live
    regexes are what catch drift between them and these heads), and what follows the shape is never compared: a
    CamelCase escape, emphasis or code in the parenthesised part cannot
    break the match. An escaped `[alt]` of a Markdown image is neither
    shape, so an image that failed to convert (stored as typed, Trac
    eats its `!`) keeps blocking wherever it sits. Remaining accepted
    gap: an image whose alt text is itself a shape (`![1](x y.png)`) is
    skipped.

    Blanked first, same length: fences, inline code spans, inline
    ``{{{...}}}`` and ``[[...]]`` macro calls, since a ``!`` in code or
    in a macro's arguments is not an escape of prose and must not
    whitelist a prose match.

    One span per occurrence, counted by `_span_counter`: one escaped
    occurrence whitelists one render match, so an unescaped copy of the
    same text still blocks.

    Ticket #309: spans, not shape texts. A run of ``!['a' `` closed by one
    ``]`` makes every ``!`` a shape that ends at that ``]``, so the texts
    were quadratic in memory, and matching each shape's tail up to the ``]``
    was quadratic in CPU. The shapes' own patterns are cut to their heads
    (`_QUOTED_HEAD_RE`, `_NUMERIC_HEAD_RE`), which stop before any
    ``]``-ended tail, and the end is found from the next ``]`` and newline
    already tracked (numeric) or by `bisect` over their positions (quoted,
    whose quoted part may itself hold a ``]``). The head scans are linear
    in all: a numeric head never crosses a ``!``, and a quoted part ends
    at the next quote of its kind, so the scans of one quote character
    cover disjoint stretches.

    Known remaining false positive: the `Project` page, where
    ``handlers['get'](req, resp)`` is a TicketQuery macro's output (a
    ticket summary) and is not in the page source.
    """
    scan = _escape_scan_text(tracwiki)
    spans: list[tuple[int, int]] = []
    # Both shapes end at a `]` and hold no newline (every part of
    # `_QUOTED_BRACKET_LINK_RE` and `_NUMERIC_BRACKET_LINK_RE` excludes
    # one), so a `!` with no `]` before the next newline cannot start
    # either, and neither match is attempted there: their labels and tails
    # read to the end of the line, and `!['a' ` repeated was quadratic
    # (ticket #289). The next `]` and the next newline are found once and
    # reused until the scan passes them, so the checks cost a find per
    # stretch of text, not per `!`.
    size = len(scan)
    close = newline = -1
    brackets: list[int] | None = None
    newlines: list[int] | None = None
    pos = scan.find("!")
    while pos != -1:
        if newline < pos + 1:
            found = scan.find("\n", pos + 1)
            newline = found if found != -1 else size
        if close < pos + 2:
            found = scan.find("]", pos + 2)
            close = found if found != -1 else size
        if close < newline:
            start = pos + 1
            head = _QUOTED_HEAD_RE.match(scan, start)
            if head is not None:
                q = head.end()
                if scan.startswith("]", q):
                    spans.append((start, q + 1))
                elif _HSPACE_RE.match(scan, q) is not None:
                    if brackets is None or newlines is None:
                        brackets = [
                            m.start()
                            for m in _BRACKET_CLOSE_RE.finditer(scan)
                        ]
                        newlines = [
                            m.start()
                            for m in _NEWLINE_RE.finditer(scan)
                        ]
                    i = bisect_left(brackets, q)
                    if i < len(brackets) and brackets[i] >= q + 2:
                        j = bisect_left(newlines, q)
                        if (
                            j == len(newlines)
                            or newlines[j] > brackets[i]
                        ):
                            spans.append((start, brackets[i] + 1))
            elif _NUMERIC_HEAD_RE.match(scan, start) is not None:
                spans.append((start, close + 1))
        pos = scan.find("!", pos + 1)
    return scan, spans


# Spans longer than this are keyed by (length, rolling hash), not by text
# (ticket #309): the text of a run's spans is quadratic in all. A span of
# up to this many characters is keyed by its text, so ordinary shapes
# (`['get']`) cost no hashing and a short key's memory is bounded.
_SHAPE_TEXT_LIMIT = 64
# Polynomial hash over code points, mod a Mersenne prime, with a base drawn
# at import so a collision cannot be chosen in advance.
_HASH_MOD = (1 << 61) - 1
_HASH_BASE = random.SystemRandom().randrange(1 << 20, (1 << 61) - 2)


def _prefix_hashes(
    text: str, lo: int = 0, hi: int | None = None
) -> array:
    """``h[i]`` = the hash of ``text[lo : lo + i]``, for ``text[lo:hi]``.
    An ``array('Q')``: the values stay below 2**61, and eight bytes each
    is much less than a Python int."""
    base, mod = _HASH_BASE, _HASH_MOD
    if hi is None:
        hi = len(text)
    hashes = array("Q", bytes(8 * (hi - lo + 1)))
    acc = 0
    for i in range(lo, hi):
        acc = (acc * base + ord(text[i])) % mod
        hashes[i - lo + 1] = acc
    return hashes


def _substring_hash(
    hashes: array, start: int, end: int, lo: int = 0
) -> int:
    """The hash of ``text[start:end]`` from ``_prefix_hashes(text, lo)``."""
    return (
        hashes[end - lo]
        - hashes[start - lo] * pow(_HASH_BASE, end - start, _HASH_MOD)
    ) % _HASH_MOD


def _span_counter(
    scan: str, spans: list[tuple[int, int]]
) -> tuple[Counter[str | tuple[int, int]], bool]:
    """The escaped shapes counted by key (text up to `_SHAPE_TEXT_LIMIT`
    characters, else ``(length, hash)``) and whether any key is a hash.

    Only the stretch from the first long span's start to the last one's
    end is hashed.

    Accepted risk: a hashed key can collide with another span's, about
    1e-9 per lookup at 84 KB, and a collision would hide one literal
    match. The base is drawn again in every process, so a miss cannot be
    reproduced or aimed at. The texts are not compared on a hit: long
    spans overlap (a run's spans all end at one `]`), so comparing them
    would be quadratic again."""
    counter: Counter[str | tuple[int, int]] = Counter()
    long_spans = []
    for start, end in spans:
        if end - start <= _SHAPE_TEXT_LIMIT:
            counter[scan[start:end]] += 1
        else:
            long_spans.append((start, end))
    if not long_spans:
        return counter, False
    lo = min(start for start, _ in long_spans)
    hi = max(end for _, end in long_spans)
    hashes = _prefix_hashes(scan, lo, hi)
    for start, end in long_spans:
        key = (end - start, _substring_hash(hashes, start, end, lo))
        counter[key] += 1
    return counter, True


def _escape_scan_text(tracwiki: str) -> str:
    """``tracwiki`` with the spans a `!` in is not an escape of prose
    blanked, same length: fences, inline code spans, inline ``{{{...}}}``
    and ``[[...]]`` macro calls (see `_escaped_bracket_spans`)."""
    scan = blank_inline_code_spans(
        blank_code_fences(tracwiki), triple_brace=True
    )
    scan = _blank_delimited(scan, "{{{", "}}}")
    return _blank_delimited(scan, "[[", "]]")


def _escaped_bold_tokens(tracwiki: str) -> tuple[int, set[str]]:
    """What the source escapes of Markdown bold, for `first_literal_bold_match`
    (ticket #294): how many ``!**`` tokens it holds outside code (a ``!``
    Trac consumes before a ``**``), and the plain text of each ``!**X!**``
    span (``**X**`` with every ``!`` dropped), used only to choose which
    match to quote. The count decides, not the spans: the stored text holds
    markup (code, a link, emphasis) where the render holds plain text, so a
    span read off the source need not equal the render's match."""
    scan = _escape_scan_text(tracwiki)
    keys = {
        "**" + m.group(1).replace("!", "") + "**"
        for m in _ESCAPED_BOLD_RE.finditer(scan)
    }
    return scan.count("!**"), keys


def first_literal_bold_match(
    prose: str, tracwiki: str
) -> re.Match[str] | None:
    """The Markdown-bold match in ``prose`` to report, or None when the
    source explains them all (ticket #294).

    Count-based: with E ``!**`` tokens in ``tracwiki`` (`_escaped_bold_tokens`),
    floor(E / 2) matches are explained, so any further one is reported;
    blocked or not is exact. Only which match is quoted can vary: the first
    whose plain text no escaped span has, else the first beyond those
    skipped. ``""`` skips nothing.
    """
    matches = list(_MARKDOWN_BOLD_RE.finditer(prose))
    if not matches:
        return None
    tokens, keys = (
        _escaped_bold_tokens(tracwiki) if tracwiki else (0, set())
    )
    skipped = tokens // 2
    if len(matches) <= skipped:
        return None
    for match in matches:
        if match.group(0).replace("!", "") not in keys:
            return match
    return matches[skipped]


def _escaped_quote_runs(tracwiki: str) -> Counter[int]:
    """The lengths of the quote runs the source escapes with Trac's `!`,
    counted (ticket #294): ``!''`` shows ``''``, and ``!'''''!''`` the seven
    quotes of one run. A Counter: one escaped run skips one render run."""
    return Counter(
        m.group(0).count("'")
        for m in _ESCAPED_QUOTE_RUN_RE.finditer(
            _escape_scan_text(tracwiki)
        )
    )


_DEST_STOP_RE = re.compile(r"[)\n]")


class _MarkdownLinkSearch:
    """``_MARKDOWN_LINK_RE.search(text, pos)`` in linear time, kept between
    searches (ticket #289).

    The regex is quadratic on a bracket opener repeated with no `]`
    after it: every `[` rescans to the next stop. An opener fails when its
    label stops at a newline or the end, or at a `]` not followed by `(`,
    or when the destination is empty or stops at a newline or the end
    instead of `)`. Every opener between it and that label stop reaches
    the same stop and the same destination, so it fails the same way and
    the scan resumes at the stop. The label's stop and the destination's
    stop are remembered (one stop serves every start between the first
    start and the stop), and kept across `find` calls, so a caller that
    restarts one character after each match it skips
    (`first_literal_link_match`) does not rescan a destination that runs
    to the end of the line for every restart. `find` returns spans, since
    building a `re.Match` (or slicing the text) per match would itself be
    as long as the match; `search` builds the match for one span.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self._label_from = self._label_to = -1
        self._dest_from = self._dest_to = -1

    def find(self, pos: int = 0) -> tuple[int, int, int] | None:
        """``(start, label_end, end)`` of the first match from ``pos``:
        the match is ``text[start:end]`` and its first `]` is at
        ``label_end``; or None."""
        text = self.text
        size = len(text)
        while True:
            start = text.find("[", pos)
            if start == -1:
                return None
            label_from = start + 1
            if not self._label_from <= label_from <= self._label_to:
                stop = _BRACKET_STOP_RE.search(text, label_from)
                self._label_from = label_from
                self._label_to = stop.start() if stop else size
            label_end = self._label_to
            if label_end == size:
                return None
            if (
                text[label_end] == "]"
                and label_end > start + 1
                and text.startswith("(", label_end + 1)
            ):
                dest = label_end + 2
                if not self._dest_from <= dest <= self._dest_to:
                    found = _DEST_STOP_RE.search(text, dest)
                    self._dest_from = dest
                    self._dest_to = found.start() if found else size
                end = self._dest_to
                if dest < end and text[end : end + 1] == ")":
                    return start, label_end, end + 1
            pos = label_end


def _search_markdown_link(
    text: str, pos: int = 0
) -> re.Match[str] | None:
    """``_MARKDOWN_LINK_RE.search(text, pos)``, in linear time (see
    `_MarkdownLinkSearch`). The match is built by the regex itself, at the
    opener found."""
    found = _MarkdownLinkSearch(text).find(pos)
    if found is None:
        return None
    return _MARKDOWN_LINK_RE.match(text, found[0])


def first_literal_link_match(
    prose: str, tracwiki: str
) -> re.Match[str] | None:
    """The first Markdown-link match in ``prose`` that ``tracwiki`` did
    not escape, consuming one escaped shape per skipped match.

    A match is skipped iff its leading bracket part (from its `[` up to
    and including the first `]`) equals an escaped shape with a count
    left (see `_escaped_bracket_spans`); nothing after the bracket is
    compared. Resumes one character after a skipped match, not at its
    end: the label class accepts `[`, so a skipped `['a' and [docs](x y)`
    contains a real link that must still be tested. This is the whole
    decision `literal_markup_in_render` makes for its Markdown-link
    pattern, taking plain strings so a sweep over stored documents can
    replay it.
    """
    scan, spans = _escaped_bracket_spans(tracwiki)
    escaped, has_long = _span_counter(scan, spans)
    prose_hashes: array | None = None
    search = _MarkdownLinkSearch(prose)
    pos = 0
    while True:
        found = search.find(pos)
        if found is None:
            return None
        start, label_end, _ = found
        # The bracket part: `[` up to the first `]`, which is at
        # `label_end` (the label holds none). No match object or slice of
        # the whole match is built for a skipped match.
        # Ticket #309: a bracket of up to `_SHAPE_TEXT_LIMIT` characters is
        # keyed by its text, a longer one by (length, hash) of the prose
        # slice, the prose's prefix hashes built when first needed and
        # only if a hashed key exists.
        key: str | tuple[int, int]
        if label_end + 1 - start <= _SHAPE_TEXT_LIMIT:
            key = prose[start : label_end + 1]
        elif has_long:
            if prose_hashes is None:
                prose_hashes = _prefix_hashes(prose)
            key = (
                label_end + 1 - start,
                _substring_hash(prose_hashes, start, label_end + 1),
            )
        else:
            return _MARKDOWN_LINK_RE.match(prose, start)
        if escaped[key] > 0:
            escaped[key] -= 1
            pos = start + 1
            continue
        return _MARKDOWN_LINK_RE.match(prose, start)


def _check_literal_markup_in_render(
    facts: PreviewFacts, tracwiki: str = ""
) -> list[dict]:
    """Markup that should have been converted but survived as literal
    text in the rendered page -- scoped to ``facts.prose_text`` (NOT
    ``facts.plain_text``), which excludes ``<pre>``/``<code>`` subtrees.
    A page that legitimately documents this syntax inside a code block
    must stay silent; scanning ``plain_text`` instead would warn on every
    such block (the over-correction pin ticket #55 calls out).

    Added by ticket #55 and reachable only through the verify path until
    ticket #77 moved it here: it is the one check that looks at what came
    OUT of the render rather than what went in, and `convert_preview` --
    the only PRE-write gate -- was therefore blind to it. It takes only
    ``facts``, which every caller of `build_warnings` already has, so it
    lives in the shared assembly with a single call site. Two call sites
    is precisely how the blind spot arose.

    Ticket #250: a Markdown-link match in the render that equals a span
    the stored ``tracwiki`` escaped with Trac's ``!`` is skipped, once
    per escaped occurrence, and only when the match's bracket part is a
    shape the converter escapes (see `_escaped_bracket_spans`). Pass
    ``""`` and nothing is skipped.

    Ticket #294: the same for a Markdown-bold match, skipped once per
    ``!**X!**`` in the source (`first_literal_bold_match`): the converter
    escapes a literal ``**`` in prose, and Trac shows it as typed.
    """
    warnings = []
    for pattern, label in (
        (_RENDER_TRACWIKI_TABLE_RE, "TracWiki table"),
        (_RENDER_TRACWIKI_BLOCK_RE, "TracWiki code-block delimiter"),
        (_MARKDOWN_BOLD_RE, "Markdown bold"),
        (_MARKDOWN_FENCE_RE, "Markdown code fence"),
        (_MARKDOWN_LINK_RE, "Markdown link"),
    ):
        if pattern is _MARKDOWN_LINK_RE:
            match = first_literal_link_match(facts.prose_text, tracwiki)
        elif pattern is _MARKDOWN_BOLD_RE:
            match = first_literal_bold_match(facts.prose_text, tracwiki)
        else:
            match = pattern.search(facts.prose_text)
        if match:
            evidence: dict[str, Any] = {"matched": match.group(0)}
            suggestion = _bracket_form_for_markdown_link(match.group(0))
            if suggestion is not None:
                evidence["suggestion"] = suggestion
            warnings.append(
                _warning(
                    "literal_markup_in_render",
                    # `error`, not `warning`, since ticket #64:
                    # section 4's table puts this in the blocking
                    # column and the code did not agree. Markup that
                    # did not convert is provable breakage -- the
                    # reader sees punctuation where a link should be.
                    "error",
                    f"{label} syntax ('{match.group(0)}') appears "
                    "as literal text in the rendered page instead "
                    "of being rendered -- it did not convert "
                    "cleanly.",
                    evidence,
                )
            )
    return warnings


_QUOTE_RUN_RE = re.compile(r"'{2,}")
# A bold's closing is always three quotes, so a span is only suspect when
# it holds that many: `''` alone is a Python/SQL/shell empty string
# (`name = ''`, `O''Brien`), which a code review of #115 showed the
# two-quote form flagging.
_BOLD_CLOSE_RE = re.compile(r"'{3,}")
_LEADING_QUOTE_RUN_RE = re.compile(r"^\s*'{2,}")


def _check_broken_inline_markup_in_render(
    facts: PreviewFacts, tracwiki: str = ""
) -> list[dict]:
    """Wiki emphasis and code-span markup that collided and left its
    debris in the render (ticket #115).

    The motivating shape is a code span right before a closing ``'''``:
    Trac closes the bold first, the span swallows the quotes, the next
    backtick comes out as literal text, and the bold flips for the rest
    of the line. `literal_markup_in_render` looks only for five other
    patterns, so the check reported clean on it.

    Four patterns, one finding per pattern, named in
    ``evidence["pattern"]``. Prose patterns read ``facts.prose_text``
    (which excludes ``<pre>``/``<code>``); span patterns read
    ``facts.inline_code_spans`` (``<code>`` NOT inside a ``<pre>``, so
    a code block is never scanned).

    * ``backtick_in_prose``: a backtick outside any code element. A
      triple backtick is left to the existing Markdown-fence error.
    * ``code_span_with_quote_run``: a span holding ``'''`` or more (the
      ticket's own render has it mid-span, not only at the end) that does
      NOT open with a quote run. ``'''bold'''`` is a page documenting the
      syntax and stays silent, as does a ``''`` empty-string literal.
    * ``empty_code_span``: an empty or blank ``<code>`` element.
    * ``quote_run_in_prose``: a ``''`` or ``'''`` run left as text.
      A run the stored ``tracwiki`` escaped with ``!`` (the converter
      does, ticket #294) is skipped, one per escaped run
      (`_escaped_quote_runs`); ``""`` skips nothing.

    Severity is ``warning``, not ``error``. A sweep of both stores
    (1,020 documents, cache of 2026-09-03) found legitimate hits for
    every pattern -- pages documenting ``'''bold'''`` or a literal
    backtick -- so none clears the zero-legitimate-hit bar for the
    blocking column (Rules/testing/RecallGateEveryTightening).
    """
    prose = facts.prose_text
    hits: list[tuple[str, str, str]] = []  # (pattern, message, matched)

    # "```" belongs to `literal_markup_in_render` (Markdown code fence),
    # which already refuses it; do not report the same debris twice.
    backtick = prose.replace("```", "").find("`")
    if backtick != -1:
        scan = prose.replace("```", "")
        hits.append(
            (
                "backtick_in_prose",
                "a backtick appears as literal text outside any code "
                "span -- a code span did not close where intended.",
                scan[max(0, backtick - 20) : backtick + 20],
            )
        )

    for span in facts.inline_code_spans:
        run = _BOLD_CLOSE_RE.search(span)
        if run and not _LEADING_QUOTE_RUN_RE.search(span):
            hits.append(
                (
                    "code_span_with_quote_run",
                    "a code span holds a run of quotes it did not open "
                    "with -- usually the closing ''' of a bold swallowed "
                    "by the span. Close the bold before the code span.",
                    span[max(0, run.start() - 20) : run.end() + 20],
                )
            )
            break

    if any(not span.strip() for span in facts.inline_code_spans):
        hits.append(
            (
                "empty_code_span",
                "an empty code element -- a code span was cut in two "
                "(a backtick nested inside it).",
                "",
            )
        )

    quotes = None
    escaped_runs = (
        _escaped_quote_runs(tracwiki) if tracwiki else Counter()
    )
    for run_match in _QUOTE_RUN_RE.finditer(prose):
        length = len(run_match.group(0))
        if escaped_runs[length] > 0:
            escaped_runs[length] -= 1
            continue
        quotes = run_match
        break
    if quotes:
        hits.append(
            (
                "quote_run_in_prose",
                f"a run of {len(quotes.group(0))} quotes survived as "
                "literal text -- emphasis markup did not convert.",
                prose[max(0, quotes.start() - 20) : quotes.end() + 20],
            )
        )

    return [
        _warning(
            "broken_inline_markup_in_render",
            "warning",
            message,
            {"pattern": pattern, "matched": matched},
        )
        for pattern, message, matched in hits
    ]


def _bracket_form_for_markdown_link(matched: str) -> str | None:
    """`[label](target)` rewritten as TracWiki's `[target label]`, or
    None when the match is not a Markdown link (ticket #64 section 5).

    The highest-value suggestion in the suite, because this shape is
    the one auto_pm:wiki:Rules/trac/PreferInterTracLinks calls out as
    rendering *three* wrong things from one reference: `[label]` becomes
    a dead LOCAL wiki link, the parenthesised target auto-links on its
    own, and the brackets survive as visible punctuation. That rule
    names the pair of codes it produces -- `literal_markup_in_render`
    plus `missing_local_target` -- so an author who fixes this one
    finding clears both.

    Emitting the corrected string rather than a description is #64
    section 5's point: #59 comment 1 is a check that reported real
    breakage with the wrong diagnosis, and a suggestion showing the
    corrected text cannot mislead that way.
    """
    match = _MARKDOWN_LINK_PARTS_RE.fullmatch(matched)
    if not match:
        return None
    label = match.group("label").strip()
    target = match.group("target").strip()
    if not label or not target:
        return None
    return f"[{target} {label}]"


def _check_target_probes(
    facts: PreviewFacts, probes: dict[str, dict], check_targets: bool
) -> list[dict]:
    """Live-probe results for cross-instance InterTrac targets (row 15),
    plus an explicit note whenever a probeable target existed but wasn't
    actually checked -- capped, disabled, or network-failed must never
    look like a clean pass.

    Both realms since ticket #82: a cross-instance TICKET reference used
    to be invisible here, because it was never probeable and so could not
    reach any branch below. A ticket-realm target whose instance could
    not be confirmed reachable arrives as ERROR -- uncertainty, never a
    broken link.

    **Five codes, one per reason** (three since ticket #83, the fourth
    from ticket #110, the fifth from ticket #267). They used to be one ``target_check_skipped``, and
    they want different answers from ticket #64's blocking gate, so no
    single severity is right for the merged code:

    ``target_check_disabled``
        The caller passed ``check_targets=false``. Nobody asked for this
        check; that is the caller's deliberate choice, not a finding.
    ``target_check_capped``
        More probeable targets than the cap. The DOCUMENT is denser than
        the gate handles, and the author can act -- raise ``target_cap``
        or split the document -- so this is the candidate for #64's
        error column.
    ``target_check_failed``
        The probe could not reach the instance. The CHECKER could not do
        its job, the author can do nothing about it, and blocking here
        would stop all writes while a remote instance is down and charge
        the author for an outage they did not cause. Stays advisory.
    ``target_check_not_allowed``
        The target is on an instance the caller's allowlist does not
        cover (ticket #110), so it was deliberately never fetched. The
        scope is the operator's configuration and the author cannot act
        on it, and blocking would refuse every write on an allowed
        instance (e.g. ``/trac_test``) that links to a disallowed one.
        Stays advisory.
    ``target_check_redirected``
        The target's dispatcher answered with a redirect to another
        origin (ticket #267), which the probe does not follow: what a
        third host says is not a verdict on this link. Not verified, not
        necessarily clean, and the author cannot act on where the remote
        side redirects, so it stays advisory and must never fall into
        the blocking ``target_check_capped``.
    """
    probeable_hrefs: list[str] = [
        a.href
        for a in facts.anchors
        if a.href and is_probeable_href(a.href)
    ]
    if not probeable_hrefs:
        return []

    warnings: list[dict] = []

    if not check_targets:
        warnings.append(
            _warning(
                "target_check_disabled",
                "info",
                f"{len(set(probeable_hrefs))} cross-instance target(s) "
                "found but not checked (check_targets=false).",
                {"hrefs": sorted(set(probeable_hrefs))},
            )
        )
        return warnings

    capped: list[str] = []
    not_allowed: list[str] = []
    redirected: list[str] = []
    failed: list[str] = []
    for anchor in facts.anchors:
        if not anchor.href or not is_probeable_href(anchor.href):
            continue
        outcome = probes.get(anchor.href, {})
        status = outcome.get("status")
        if status == MISSING:
            # Prefer the resolved title Trac attaches to an InterTrac
            # anchor (e.g. "wiki:Page in Automated Project Manager") over
            # the anchor's visible text: for a `[target label]`-style
            # link, `anchor.text` is the LABEL, not the target, and using
            # it here reads as "'label' targets a page that does not
            # exist" -- correct but confusing, since "label" isn't a
            # page name at all (found via live smoke test, ticket #56).
            target_desc = anchor.title or anchor.href or anchor.text
            warnings.append(
                _warning(
                    "missing_cross_instance_target",
                    "error",
                    f"Link labeled '{anchor.text}' targets "
                    f"{target_desc}, which does not exist on the "
                    "remote instance.",
                    {"href": anchor.href, "text": anchor.text},
                )
            )
        elif status == SKIPPED:
            # A skip with a reason is not the cap (tickets #110, #267): a
            # plain SKIPPED stays `target_check_capped`.
            if outcome.get("reason") == NOT_ALLOWED_REASON:
                not_allowed.append(anchor.href)
            elif outcome.get("reason") == REDIRECT_LEFT_ORIGIN_REASON:
                redirected.append(anchor.href)
            else:
                capped.append(anchor.href)
        elif status == ERROR or status is None:
            # `None` is "no result at all" for a target that was
            # supposed to be probed -- the checker's problem, like a
            # failed fetch, and not something the author can act on.
            failed.append(anchor.href)

    if capped:
        warnings.append(
            _warning(
                "target_check_capped",
                # `error`, not `info`, since ticket #64 ruling 2 --
                # which confirmed what the docstring above already
                # argued. This is the only one of the three that the
                # AUTHOR can act on, and letting it pass would mean a
                # link-dense document reports no errors while part of
                # it was never looked at: "no errors" degrading from
                # "nothing was found" to "this was certified clean",
                # which is the exact failure #64 section 3 refuses to
                # ship. Measured population on real content is zero
                # since #80 raised the cap to 50.
                "error",
                f"{len(set(capped))} cross-instance target(s) beyond "
                "the probe cap and not checked -- not verified, not "
                "necessarily clean. Raise target_cap, or split the "
                "document.",
                {"hrefs": sorted(set(capped))},
            )
        )

    if not_allowed:
        warnings.append(
            _warning(
                "target_check_not_allowed",
                "info",
                f"{len(set(not_allowed))} cross-instance target(s) on "
                "instances this caller may not reach, not checked -- "
                "not verified, not necessarily clean.",
                {"hrefs": sorted(set(not_allowed))},
            )
        )

    if redirected:
        warnings.append(
            _warning(
                "target_check_redirected",
                "info",
                f"{len(set(redirected))} cross-instance target(s) "
                "redirect to another origin, not followed -- not "
                "verified, not necessarily clean.",
                {"hrefs": sorted(set(redirected))},
            )
        )

    if failed:
        warnings.append(
            _warning(
                "target_check_failed",
                "info",
                f"{len(set(failed))} cross-instance target(s) could "
                "not be reached (network failure, or the instance did "
                "not answer a liveness control) -- not verified, not "
                "necessarily clean.",
                {"hrefs": sorted(set(failed))},
            )
        )

    return warnings


def _check_missing_intertrac_realm(
    facts: PreviewFacts, local_intertrac_bases: frozenset[str]
) -> list[dict]:
    """A realm-less, slashed InterTrac dispatcher target on a LOCAL
    dispatcher -- ticket #86. Unlike ``_check_target_probes``, this needs
    no live fetch: the shape is provably dead on a dispatcher that
    shares this host's bug, whether or not the target page exists.
    Upstream Trac (``trac.edgewall.org``) resolves the identical shape
    correctly, which is why the check stops at the shape alone only when
    the dispatcher base is one of ``local_intertrac_bases`` -- the caller's
    instance table, not something this function can discover on its own.

    ``local_intertrac_bases`` empty (the caller has no instance table to
    offer, e.g. an offline unit test) degrades to this check never
    firing -- the status quo before ticket #86, not a new failure mode.
    """
    warnings = []
    for anchor in facts.anchors:
        href = anchor.href
        if not href or not is_missing_realm_href(href):
            continue
        base = dispatcher_base(href)
        if base is None or base not in local_intertrac_bases:
            continue
        # Same rationale as `_check_target_probes`: prefer the resolved
        # title Trac attaches to the anchor over the anchor's visible
        # text, which for a `[target label]`-style link is the LABEL,
        # not the target.
        target_desc = anchor.title or href or anchor.text
        warnings.append(
            _warning(
                "missing_intertrac_realm",
                "error",
                f"Link labeled '{anchor.text}' targets {target_desc}, "
                "which is missing the wiki: realm before a slashed page "
                "name -- on this host that dispatches to a 404 whether "
                "or not the page exists. Insert 'wiki:' before the page "
                "name.",
                {"href": href, "text": anchor.text},
            )
        )
    return warnings


def build_warnings(
    markdown_source: str | None,
    tracwiki: str,
    facts: PreviewFacts,
    probes: dict[str, dict],
    check_targets: bool,
    source_format: str = "markdown",
    local_intertrac_bases: frozenset[str] = frozenset(),
    own_prefix: str | None = None,
    known_comment_numbers: frozenset[int] | None = None,
    attachment_names: frozenset[str] | None = None,
    flavor: str = "commonmark",
) -> list[dict]:
    """Run every warning rule and return the combined list.

    Args:
        markdown_source: The caller's original Markdown input (for a
            Markdown flavour profile, #216: its normalised text, the
            Markdown that was converted), or None
            when there is no Markdown source to check against -- the
            verify path (ticket #55) checks a live render, which has no
            corresponding Markdown candidate. The two rules keyed off
            Markdown source rather than ``facts``/``tracwiki`` --
            ``_check_tracwiki_markup_in_markdown`` and
            ``_check_code_block_indentation_loss`` -- are skipped in
            that case.
        tracwiki: The converted TracWiki text (what would be stored).
        facts: Extracted from the rendered HTML (what Trac would display).
        probes: Live-probe results for cross-instance targets, from
            :func:`trac_mcp_server.preview.targets.probe_targets`. Ignored
            when ``check_targets`` is False.
        check_targets: Whether the live probe actually ran.
        source_format: The format the caller DECLARED its input to be,
            'markdown' (the default, and what every caller predating
            ticket #65 meant) or 'tracwiki'. Consulted by the two
            Markdown-source rules, and only to skip them. TracWiki
            markup in TracWiki-declared input is correct content, not a
            defect, and warning about it fires on nearly every write
            once TracWiki authoring is possible (#62); TracWiki-declared
            input is stored verbatim, so there is no conversion step for
            ``_check_code_block_indentation_loss`` to lose anything in
            (ticket #68). Never used to GUESS the format -- the
            declaration is the caller's, and #47 is this project's
            evidence that sniffing content instead is unreliable.
        local_intertrac_bases: InterTrac dispatcher bases (everything
            before ``/intertrac/``) that are ours -- from the caller's
            instance table, ticket #86. Consulted only by
            ``missing_intertrac_realm``, which needs it to tell a local
            dispatcher's bug from upstream Trac resolving the identical
            href shape correctly. Empty (the default) means that check
            never fires, matching the behaviour before ticket #86.
        own_prefix: The rendering instance's own InterTrac prefix (its
            name in the ``[intertrac]`` table other instances use to
            reach it), ticket #105. Consulted by
            ``_check_unconfigured_intertrac_prefix`` to reclassify a
            self-referencing token as ``self_intertrac_prefix``, and by
            ``_check_bare_ref_shadows_prefixed`` to exclude a
            self-prefixed token from counting as a foreign "prefixed
            twin" -- on a host where self-entries are configured, that
            token and a bare same-instance reference name the identical
            ticket, not two different ones. ``None`` (the default)
            leaves both closed and reproduces the pre-#105 behaviour.
        known_comment_numbers: The comment numbers that exist on the
            ticket this write targets, plus the number this write's own
            comment will become (ticket #105). Consulted only by
            ``dangling_comment_ref``, which needs ticket state no other
            rule here does. ``None`` (the default, and every caller
            outside a ticket write) means no ticket context is
            available and that check does not run.
        attachment_names: The file names attached to the wiki page or
            ticket this write targets (ticket #113), for
            ``missing_local_target``: a context-free pre-write render
            marks EVERY ``attachment:`` link missing, so the bare links
            to files in this set are cleared. ``None`` (the default,
            and every caller with no target or no list) means no
            context and anchors stay errors; an empty set is context
            with nothing attached.

    Returns:
        List of warning dicts, each ``{code, severity, message,
        evidence}``. Empty list means clean input, not "not checked" --
        pair with ``target_check_capped``/``target_check_failed``
        for the latter.

        Includes ``literal_markup_in_render``, which reads ``facts``
        and ``tracwiki`` (the latter only to recognise Trac's ``!``
        escapes, ticket #250) and so applies to every caller, pre-write
        and post-write alike (ticket #77).

        Codes named by a ``preview-checks: allow ...`` pragma in either
        source are dropped last, after every rule has run (ticket #58) --
        see ``_PRAGMA_RE``. Scoped to the codes it names, so a page that
        opts out of one warning is still checked for the rest.
    """
    warnings: list[dict] = []
    warnings.extend(_check_escaped_link_targets(facts))
    warnings.extend(_check_link_ref_in_code_span(facts))
    if markdown_source is not None and source_format != "tracwiki":
        warnings.extend(
            _check_tracwiki_markup_in_markdown(markdown_source)
        )
        warnings.extend(
            _check_code_block_indentation_loss(
                markdown_source, tracwiki
            )
        )
        warnings.extend(_check_list_item_split(markdown_source, flavor))
    warnings.extend(
        _check_missing_local_target(facts, tracwiki, attachment_names)
    )
    warnings.extend(_check_forbidden_local_target(facts))
    warnings.extend(_check_captured_punctuation(facts))
    warnings.extend(
        _check_unconfigured_intertrac_prefix(
            tracwiki, facts, own_prefix
        )
    )
    warnings.extend(_check_pr_number_as_ticket(tracwiki, facts))
    warnings.extend(
        _check_bare_ref_shadows_prefixed(tracwiki, facts, own_prefix)
    )
    warnings.extend(
        _check_dangling_comment_ref(tracwiki, known_comment_numbers)
    )
    warnings.extend(_check_target_probes(facts, probes, check_targets))
    warnings.extend(
        _check_missing_intertrac_realm(facts, local_intertrac_bases)
    )
    # Last (ticket #77), so the verify path's warning ordering stays
    # byte-identical to what `build_verify_warnings` produced when it
    # appended this itself.
    warnings.extend(_check_literal_markup_in_render(facts, tracwiki))
    warnings.extend(
        _check_broken_inline_markup_in_render(facts, tracwiki)
    )

    allowed = _allowed_codes(markdown_source, tracwiki)
    if allowed:
        # A finding that replaces an older code (`replaces_code`, ticket
        # #163) is passed by a pragma for either, so a page that opted
        # out of the old code is not refused by the rename.
        warnings = [
            w
            for w in warnings
            if w["code"] not in allowed
            and w.get("evidence", {}).get("replaces_code")
            not in allowed
        ]
    return warnings
