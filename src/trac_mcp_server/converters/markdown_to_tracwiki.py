"""Markdown to TracWiki conversion using mistune AST rendering."""

import bisect
import html.entities
import re
import string
from collections.abc import Callable, Mapping
from types import FunctionType
from typing import Any, Literal, cast

import mistune
from mistune._inline import links as mistune_links
from mistune.helpers import parse_link, parse_link_label
from mistune.plugins import Plugin
from mistune.util import unikey

from .common import (
    _LIST_MARKER_RE,
    SCHEME_RE,
    TRACLINK_SCHEMES,
    ConversionResult,
    Stash,
    fence_processor,
    trac_continuation_bound,
)
from .flavors import (
    DEFAULT_FLAVOR,
    apply_flavor,
    code_span_markup,
    flavor_plugins,
    has_gemini_code_marker,
    inline_math_markup,
    protect_syntax,
    restore_syntax,
)


def _require_mistune_34(
    specification: Mapping[str, str] | dict, version: str
) -> None:
    # mistune 3.4 resolves a link at its closing `]` (the `link_close`
    # rule, #263); `_bracket_rule` pushes its `[` opener on that
    # assumption. On 3.2/3.3 (installed with --no-deps, or a distro
    # package) it would fail mid-conversion, or corrupt output under -O.
    if "link_close" not in specification:
        raise ImportError(
            "trac_mcp_server's Markdown converter needs mistune 3.4 "
            f"(found {version}): its bracket rules use the `link_close` "
            "rule mistune 3.4 added; pyproject.toml declares "
            "mistune>=3.4.0,<3.5 (Trac #310)"
        )


_require_mistune_34(
    mistune.inline_parser.InlineParser.SPECIFICATION,
    getattr(mistune, "__version__", "unknown"),
)

# GitHub-style heading slug, mirrored from auto-pm's docs_linkcheck rule
# (lowercase, whitespace runs → single dash, drop everything that isn't
# alphanumeric / dash / underscore). Inline TracWiki markers produced by
# the renderer pipeline (`backticks`, `'''bold'''`, `''italic''`) are
# stripped before the rule runs so the slug derives from the *visible*
# heading text, not its render-side decoration.
_SLUG_DROP_RE = re.compile(r"[^\w\- ]+")
_SLUG_WS_RE = re.compile(r"\s+")

# The empty macro written before `!` where a bare `!` would show (`bare_colon`
# in `_bracket_prefix_kind`), and the escape it makes.
_SPAN_MARKER = "[[span()]]"
_SPAN_ESCAPE = _SPAN_MARKER + "!"
# Around a `!` that would escape an emphasis token (`_bang_wraps`, #335).
_SPAN_OPEN, _SPAN_CLOSE = "[[span(", ")]]"

# Double-bracket syntax ([[Page]], [[Page|Label]], [[TOC]], ...) typed
# directly in Markdown source. Stashed before parsing starts, so a
# macro/link name that happens to be CamelCase-shaped (e.g. [[PageOutline]])
# never has the CamelCase pass below stuff a `!` inside the brackets.
_BRACKET_SYNTAX_RE = re.compile(r"\[\[[^\]\n]*\]\]")
_BRACKET_SYNTAX_STOP_RE = re.compile(r"[\]\n]")


def _sub_bracket_syntax(repl, text: str) -> str:
    """`_BRACKET_SYNTAX_RE.sub(repl, text)` in linear time (#289)."""
    parts: list[str] = []
    done = 0
    pos = 0
    while True:
        start = text.find("[[", pos)
        if start == -1:
            break
        stop = _BRACKET_SYNTAX_STOP_RE.search(text, start + 2)
        if stop is None:
            break
        if text.startswith("]]", stop.start()):
            match = _BRACKET_SYNTAX_RE.match(text, start)
            # Cannot miss: no `]` or newline in (start+2, stop), and
            # `]]` at stop -- exactly what the pattern requires.
            assert match is not None
            parts.append(text[done:start])
            parts.append(repl(match))
            done = pos = match.end()
        else:
            pos = stop.start()
    parts.append(text[done:])
    return "".join(parts)


# Info string of the fence the removed TracWiki -> Markdown converter wrote
# around source it could not convert (#214 deleted that converter). Markdown
# pulled from Trac before #210 still carries it. Converting it would write
# `{{{#!tracwiki-unconverted`, a processor Trac does not have: an error box
# on the page and no warning, so `block_code` refuses it instead.
_LEGACY_EXPORT_FENCE_INFO = "tracwiki-unconverted"

# Mirrors Trac 1.6's `WikiParser._startblock_re` (trac/wiki/parser.py:142):
# `.match()` is start-anchored, leading whitespace is allowed, and the opener
# is either `{{{` followed by a `#!processor` or `{{{` alone to the end of the
# line.  `{{{ not an opener` does not match and starts no level.
_TRAC_STARTBLOCK_RE = re.compile(
    r"\s*\{\{\{(?:(\s*)#\!([\w+-][\w+-/]*)|\s*$)"
)


def _depth_refusal(
    where: str,
    problem: tuple[str, int, str],
    *,
    block: str,
    rest: str,
    container: str,
    ticket: int,
) -> ValueError:
    """Build the refusal for a body whose `{{{` / `}}}` lines do not balance.

    Shared by `block_code` (#293) and `block_math` (#316). `where` names the
    block ("code block 2 (```py)"), `block` the Trac block it is emitted in
    ("code block", "math block"), `rest` what a stray closer exposes ("the
    fence", "the formula") and `container` what the message tells the author
    to balance inside.
    """
    kind, number, text = problem
    if kind == "stray":
        what = (
            f"{where}, line {number} of its body, {text!r}, is a "
            f"`}}}}}}` with no `{{{{{{` open before it, so Trac would "
            f"close the {block} there and render the rest of "
            f"{rest} as wiki markup"
        )
    else:
        what = (
            f"{where}, line {number} of its body, {text!r}, opens a "
            "`{{{` block that nothing closes, so Trac would "
            f"swallow the rest of the page into the {block}"
        )
    return ValueError(
        f"markdown_to_tracwiki: {what}, with no warning "
        f"(ticket #{ticket}). Balance every `{{{{{{` opener line inside "
        f"{container} with its own `}}}}}}` line, or declare the source "
        'as TracWiki (format="tracwiki") so nothing converts.'
    )


def _fence_body_depth_problem(code: str) -> tuple[str, int, str] | None:
    """Find where a fence body would unbalance Trac's blocks.

    Returns ``None`` for a balanced body, else ``(kind, line_number, text)``:
    the first stray closer (``kind`` ``"stray"``, a closer with no open
    level), or else the last opener still open at the end of the body
    (``kind`` ``"unclosed"``). ``line_number`` is 1-based and counts the
    lines of ``code.splitlines()``, the walk Trac's own
    ``Formatter.format`` makes (formatter.py:1309), so a ``U+2028`` or
    ``U+0085`` in the body starts a line here as it does there.

    Uses Trac's own rule (formatter.py:1181 and 1315-1319 of Trac 1.6): a
    line opens a level iff it has no ``}}}`` AND `_TRAC_STARTBLOCK_RE`
    matches it; otherwise it closes a level iff ``line.strip() == "}}}"``.
    A line holding both ``{{{`` and ``}}}`` is neither (ticket #293).
    """
    openers: list[tuple[int, str]] = []
    for number, line in enumerate(code.splitlines(), start=1):
        if "}}}" not in line and _TRAC_STARTBLOCK_RE.match(line):
            openers.append((number, line))
        elif line.strip() == "}}}":
            if not openers:
                return ("stray", number, line)
            openers.pop()
    if openers:
        number, line = openers[-1]
        return ("unclosed", number, line)
    return None


# Bare inline code span (`` `...` ``) typed directly in the Markdown
# source. Stashed the same way `[[...]]` is below -- must run on the raw
# source before mistune ever sees a backtick. mistune's own table-row
# splitter (`CELL_SPLIT` in its bundled `table` plugin) has no concept of
# code spans: it splits a row on every literal "|" it finds, including
# ones meant to sit *inside* a backticked cell documenting table markup
# itself (e.g. `` `||||` ``), so the cell count no longer matches the
# header and the whole block silently falls back to a plain paragraph
# instead of a table (ticket #45). Stashing the span's body means the
# pipe characters simply aren't there yet when mistune's block-level
# table matcher runs; the original body -- pipes and all -- is restored
# verbatim afterwards, once the table's cell structure has already been
# fixed using the correct (higher) column count. A span is a run of N
# backticks, a body on one line, and a run of exactly N (CommonMark): a
# multi-backtick span (``a`b``, ticket #300) is stashed whole too, because
# matching only its inner `a` cut it in two. The body of an N > 1 span has
# CommonMark's one space of padding on each side removed (`stash_code_span`).
_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`)([^\n]*?[^`\n])\1(?!`)")

# Trac's own WikiCamelCase auto-link pattern: a word with two or more
# "humps" (uppercase letter, then a lowercase run), e.g. WiFi, LoRa,
# PageOutline. Deliberately excludes pure-acronym runs like IPAddress (no
# lowercase between the leading capitals) to match Trac's real behavior.
# `(?<!!)` skips words the author already escaped by hand.
_CAMELCASE_RE = re.compile(r"(?<!!)\b[A-Z][a-z]+(?:[A-Z][a-z]+)+\b")

# Matches exactly the "!" a `_CAMELCASE_RE` substitution would have added
# (a "!" directly before a CamelCase-shaped word), so `link()` can undo it
# for its own `text` argument -- see `_unescape_camelcase`.
_CAMELCASE_ESCAPE_RE = re.compile(r"!(?=[A-Z][a-z]+(?:[A-Z][a-z]+)+\b)")

# Trac's inline on/off toggles, in the order `WikiParser._pre_rules` tries
# them (trac/wiki/parser.py, Trac 1.6): bold-italic `'''''`, bold `'''`,
# italic `''`, bold `**`, italic `//`, underline `__`, strike-out `~~`,
# subscript `,,` and superscript `^`. Markdown has none of them as syntax
# (the converter writes `''` and `'''` itself, but never through
# `text()`), so one in prose is literal text; Trac shows a token with a
# leading `!` as typed and drops the `!` (ticket #294). The alternation order
# is Trac's, so a run of seven quotes is `'''''` then `''`, as Trac reads it.
_TRAC_TOGGLE_RE = re.compile(r"'''''|'''|''|\*\*|//|__|~~|,,|\^")

# Trac's changeset and log links, which read `r12` anywhere in prose
# (ticket #257). Trac 1.6 compiles, in `trac/versioncontrol/web_ui/changeset.py`,
# `(?:\b|!)r[0-9]+\b(?!:[0-9])(?:/[a-zA-Z0-9_/+-]+)?` and, in `log.py`,
# `(?:\b|!)r<RANGES>\b(?:/[a-zA-Z0-9_/+-]+)?` with RANGES
# `[0-9]+(?:[-:][0-9]+)?(?:,<ZWSP>?[0-9]+(?:[-:][0-9]+)?)*`. Both start at
# `\br` + digits, and the `!` is consumed before either, so the union of
# where one goes is `\br[0-9]+\b`, written with Python's default Unicode
# `\b` as Trac compiles it. Measured on Trac 1.6, linked: `r12`, `r0`,
# `(r12)`, `-r12-`, `r12.`, `r1:3`, `r1:3/p`, `r1-3` and `r1,3` (only `r1`
# links), `r12/path`. Not matched, so untouched: `xr12`, `r12x`, `_r12`,
# `R12`. Markdown has neither as syntax, so a match is literal text.
_REVISION_SHORT_RE = re.compile(r"\br[0-9]+\b")

# Trac's report link, `!?\{[a-zA-Z.+-]*?\s*[0-9]+\}` in
# `trac/ticket/report.py` (Trac 1.6), anywhere in prose (ticket #257). `\s`
# is `[^\S\n]` here, line-local. Measured on Trac 1.6, linked: `{1}`,
# `x{1}y`, `{trac 1}`, `{trac1}`, `{rookery 1}`, `{{1}}` (the inner one);
# matched but resolved to text, so escaped all the same (the `!` is
# consumed): `{abc 1}`, `{ 1}`. Not matched: `{auto_pm 1}`, `{1,2}`.
_REPORT_SHORT_RE = re.compile(r"\{[a-zA-Z.+-]*?[^\S\n]*[0-9]+\}")

# A bare absolute URL sitting directly in prose (no Markdown link syntax
# around it, no backticks). A resolved `[text](url)`/autolink never
# reaches `text()` at all -- mistune hands its url straight to `link()`
# -- so any URL text() sees here is one mistune left as literal prose. A
# CamelCase-shaped path segment inside it is part of the address, not a
# word Trac's WikiCamelCase grammar should ever see (ticket #44).
_URL_IN_TEXT_RE = re.compile(r"(?:https?|ftps?)://\S+", re.IGNORECASE)

# A bare, unbracketed TracLink sitting directly in prose -- the form
# `Rules/trac/PreferInterTracLinks` on the auto_pm store makes the
# *preferred* way to write a cross-instance reference, e.g.
# `auto_pm:wiki:Rules/trac/RenderVerify` or plain `wiki:SomePage`. Trac
# auto-links these without any bracket syntax, so a WikiPageNames-shaped
# final segment escaped here becomes part of the address and resolves to
# a page that does not exist -- the same destructive case as the bare-URL
# and single-bracket forms above, reached through the one form neither of
# them covers (ticket #44, reopened).
#
# Anchored on a *known* Trac realm (`TRACLINK_SCHEMES`) rather than on
# "anything colon-shaped", with the InterTrac prefix as the optional
# leading segment. That is what keeps the skip from swallowing ordinary
# prose: a CamelCase word must still be escaped when it stands alone
# (`RenderVerify`) or trails a non-realm colon, and only `realm:target` /
# `prefix:realm:target` buys its way out. The two-segment InterTrac page
# form (`prefix:PageName`, no realm) is deliberately NOT matched -- it is
# textually indistinguishable from prose such as `Note:SomeThing`, and
# the store's own rule requires the explicit `wiki:` realm for a wiki
# page anyway.
#
# The prefix starts only at the head of its `[\w.+-]` run (`(?<![\w.+-])`;
# the `\b` stays for the no-prefix branch, or `log:` would match inside
# `changelog:`). Unguarded, `a.a.a...` restarted the scan at every `a` and
# ran to the end of the run: quadratic (ticket #289). The same guard as in
# `preview/checks.py`, with the same accepted differences: a prefix is no
# longer recognised when `-`, `.` or `+` comes right before it
# (`a -x:wiki:P`), when its run is headed by a digit, `_` or a non-ASCII
# letter (`1a.b:wiki:X` read `b:wiki:X`, `é.x:wiki:P` read `x:wiki:P`;
# the realm alone still matches). The store corpus showed no difference.
_BARE_TRACLINK_RE = re.compile(
    r"\b(?:(?<![\w.+-])[A-Za-z][\w.+-]*:)?"
    rf"(?:{'|'.join(sorted(TRACLINK_SCHEMES))}):"
    r"[^\s\]]+"
)

# Every span `text()` must hand through unescaped, in one pass so the
# scan stays single-shot and the two forms can't overlap-clobber each
# other. The URL branch keeps its own scoped `(?i:...)` -- schemes are
# case-insensitive, Trac's realm names are not, and a global IGNORECASE
# here would quietly let `Wiki:SomePage` (prose, not a link) out of the
# escape pass.
_ESCAPE_SKIP_RE = re.compile(
    f"(?i:{_URL_IN_TEXT_RE.pattern})|{_BARE_TRACLINK_RE.pattern}"
)

# An unresolved single-bracket TracWiki/InterTrac link typed directly in
# Markdown source: `[scheme:target label]`, `[prefix:realm:target label]`,
# `[url]`, `[url label]`. Not valid Markdown link syntax (no trailing
# "(url)"), so mistune would otherwise render the brackets and their
# contents as literal text -- both the target and the label arriving at
# text() as plain prose, where the CamelCase pass would turn a
# WikiPageNames-shaped word in the target into a dead link, and put a
# stray "!" in the visible label (ticket #44).
#
# Stashed on the *raw* source, like `[[...]]` below, rather than handled
# from within text(): mistune's link-scanner splits an unresolved "[...]"
# into separate text() fragments (a lone "[" as one call, the rest as
# another), so the target-plus-label span never arrives at text() as one
# contiguous string to recognize -- the brackets have to be protected
# before that split happens. The `(?!\()` guard excludes anything
# immediately followed by "(", which is a real Markdown link whose label
# merely looks scheme-shaped (`[wiki:Page](url)`) -- must reach mistune's
# link parser untouched.
_SINGLE_BRACKET_LINK_RE = re.compile(
    r"\[(?:[A-Za-z][\w+.-]*:)+[^\s\]]+(?:[ \t]+[^\]\n]+)?\](?!\()"
)
_SINGLE_BRACKET_SCHEME_RE = re.compile(r"[A-Za-z][\w+.-]*")
_SINGLE_BRACKET_TARGET_STOP_RE = re.compile(r"[\s\]]")
_SINGLE_BRACKET_LABEL_STOP_RE = re.compile(r"[\]\n]")


def _sub_single_bracket_link(repl, text: str) -> str:
    r"""`_SINGLE_BRACKET_LINK_RE.sub(repl, text)` in linear time (#289).

    The regex restarts at every `[` and reads to the end of a whitespace-
    free run, so `[a:` repeated was quadratic (16 s at 48 KB). What an
    opener at `start` needs, and why a failed one lets the scan skip ahead:

    * A scheme group first: a letter, a run of `[\w+.-]`, then `:`. The
      run holds no `[`, so a failure here (no letter, or the run ends
      without `:`) resumes at the character that ended it: no `[` lies
      between.
    * Then a target `[^\s\]]+` of at least one character. It cannot
      backtrack to a shorter one (the next element is `]` or whitespace,
      neither of which the target holds), and every further scheme group
      is inside it (their characters are target characters), so it ends
      at `stop`, the first whitespace or `]` after the first group.
    * Then either `]` at `stop`, or a space or tab there and a label
      `[^\]\n]+` of at least one character that ends at the first `]` or
      newline `end` after it (a shorter label would have to end on a
      character that is not `]`; one more whitespace in the run makes no
      difference). `(?!\()` then refuses a `(` right after that `]`.

    Whether that last step succeeds depends on `stop` alone. Every opener
    between `start` and `stop` has the same `stop`, so if the step fails
    for `start` it fails for all of them, whatever their scheme groups
    look like, and the scan resumes at `stop` (never a `[`). The label's
    end is remembered: one scan serves every `stop` inside it. If there is
    no whitespace or `]` after the first group, no later opener has one
    either, and the scan ends. A match is built by the regex itself at the
    opener found here.
    """
    parts: list[str] = []
    done = 0
    pos = 0
    label_from = label_to = -1
    while True:
        start = text.find("[", pos)
        if start == -1:
            break
        scheme = _SINGLE_BRACKET_SCHEME_RE.match(text, start + 1)
        if scheme is None:
            pos = start + 1
            continue
        if not text.startswith(":", scheme.end()):
            pos = scheme.end()
            continue
        first_group_end = scheme.end() + 1
        found = _SINGLE_BRACKET_TARGET_STOP_RE.search(
            text, first_group_end
        )
        if found is None:
            break
        stop = found.start()
        ok = False
        if stop > first_group_end:
            if text[stop] == "]":
                ok = not text.startswith("(", stop + 1)
            elif text[stop] in " \t":
                if not label_from <= stop + 1 <= label_to:
                    end_found = _SINGLE_BRACKET_LABEL_STOP_RE.search(
                        text, stop + 1
                    )
                    label_from = stop + 1
                    label_to = (
                        end_found.start() if end_found else len(text)
                    )
                ok = (
                    label_to > stop + 1
                    and text[label_to : label_to + 1] == "]"
                    and not text.startswith("(", label_to + 1)
                )
        if ok:
            match = _SINGLE_BRACKET_LINK_RE.match(text, start)
            # Cannot miss: the steps above are the pattern's.
            assert match is not None
            parts.append(text[done:start])
            parts.append(repl(match))
            done = pos = match.end()
        else:
            pos = stop
    parts.append(text[done:])
    return "".join(parts)


# The character references CommonMark decodes in text (spec section
# "Entity and numeric character references"): a name ending in ";", or
# "&#" with 1-7 decimal / "&#x" with 1-6 hex digits, ending in ";".
# mistune leaves them raw in text tokens, and Trac would show them
# literally (ticket #239). `html.unescape` is not used: it also decodes
# semicolon-less legacy names (`&copy 2020`) that CommonMark keeps literal,
# and the legacy prefix of an unknown name (`&notanentity;` ->
# `¬anentity;`). A name is decoded only when `name;` is a key of HTML5's
# entity table; a number follows CommonMark (code point 0, above U+10FFFF
# or a surrogate gives U+FFFD, no windows-1252 remapping). The decoded
# text goes into TracWiki as typed, so it is used only when every
# character in it is Trac-safe (`_is_trac_safe`); otherwise the reference
# stays as typed, which Trac shows literally.
_CHAR_REF_RE = re.compile(
    r"&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});"
)

# ASCII characters a decoded reference may produce. Every other ASCII
# character (# ' ` | { } [ ] ! = * - ^ , ~ _ / : and so on) can form
# TracWiki markup, and every control or line-breaking character can break
# Trac's line-based syntax (a heading, a table row, a list item) or vanish,
# so a reference to one stays literal, exactly as it rendered before #239.
# `&`, `<`, `>` and `"` are safe because Trac escapes them in text.
_TRAC_SAFE_ASCII = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    ' &<>"'
)


def _is_trac_safe(decoded: str) -> bool:
    """True when every character of `decoded` is safe in TracWiki text.

    Code points from U+00A0 up are safe, except the line and paragraph
    separators U+2028 and U+2029; below that only `_TRAC_SAFE_ASCII` is.
    """
    for ch in decoded:
        cp = ord(ch)
        if cp < 0xA0:
            if ch not in _TRAC_SAFE_ASCII:
                return False
        elif cp in (0x2028, 0x2029):
            return False
    return True


def _decode_char_ref(m: re.Match[str]) -> str:
    """Replacement for one `_CHAR_REF_RE` match (see the comments there)."""
    ref = m.group(0)
    if ref[1] == "#":
        digits = ref[2:-1]
        if digits[0] in "xX":
            cp = int(digits[1:], 16)
        else:
            cp = int(digits)
        if cp == 0 or cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
            cp = 0xFFFD
        decoded = chr(cp)
    else:
        named = html.entities.html5.get(ref[1:])
        if named is None:
            return ref
        decoded = named
    return decoded if _is_trac_safe(decoded) else ref


def _last_ampersand_tail(raw: str) -> str:
    """The part of `raw` from its last `&` when that is within the last 40
    characters, else `""` (at most 40 characters are looked at, so a merge
    costs the same however long the run is)."""
    tail = raw[-40:]
    i = tail.rfind("&")
    return tail[i:] if i >= 0 else ""


def _joins_into_char_ref(prev: str, nxt: str) -> bool:
    """True when `prev` followed by `nxt` reads as a character reference
    (per `_CHAR_REF_RE`) that starts in `prev` and ends in `nxt`.

    Only the tail of `prev` from its last `&` and the first 40 characters
    of `nxt` are looked at, enough for the longest reference, so a merge
    costs the same however long the run is.
    """
    tail = _last_ampersand_tail(prev)
    if not tail:
        return False
    m = _CHAR_REF_RE.match(tail + nxt[:40])
    return m is not None and m.end() > len(tail)


def _decode_char_refs(text: str) -> str:
    """Decode CommonMark entity and numeric references in a text token."""
    if "&" not in text:
        return text
    return _CHAR_REF_RE.sub(_decode_char_ref, text)


def _link_is_bracket(url: str) -> bool:
    """True when `link()` writes `url` as a Trac bracket link, False for
    the `[text](url)` fallback (a sentinel such as ``foo:bar``, whose
    label is prose). Wiki page names never contain ":" -- Trac reserves it
    for the resolvers in TRACLINK_SCHEMES -- so a ":" left after the
    known forms means the url is not a page path. `render_tokens` and
    `link()` both call this, so they cannot disagree (ticket #265)."""
    if url.startswith(
        ("http://", "https://", "ftp://", "mailto:", "#", "//")
    ):
        return True
    traclink = SCHEME_RE.match(url)
    if (
        traclink
        and traclink.group("scheme").lower() in TRACLINK_SCHEMES
    ):
        return True
    return ":" not in url


def _trac_unquotes(label: str) -> bool:
    """Trac's own unquote condition for a link label: it is non-empty and
    starts and ends with the same quote character, so a one-character
    ``"`` counts and the quotes are dropped (ticket #265)."""
    return bool(label) and label[0] in "'\"" and label[0] == label[-1]


def _bracket_link(target: str, label: str) -> str:
    """Write a Trac bracket link `target` with `label` (ticket #265).

    Trac ends an unquoted label at the first ``]``, and a label that
    starts and ends with the same quote character (`_trac_unquotes`) shows
    the quotes' content, so a label holding ``]`` or meeting that
    condition is written quoted: ``"label"`` if it has no ``"``, else
    ``'label'`` if it has no ``'``, else the double-bracket form
    ``[[target|label]]``. Trac applies the same unquote to that form, so
    there a label ending in ``]`` or meeting the condition gets one space
    appended before the closing brackets (``"it's [0]" `` shows
    ``"it's [0]"``), and any ``]]`` inside is written ``] ]``. Those two
    padding cases and the split cost one visible space.
    Any other label is written bare."""
    if "]" not in label and not _trac_unquotes(label):
        return f"[{target} {label}]"
    if '"' not in label:
        return f'[{target} "{label}"]'
    if "'" not in label:
        return f"[{target} '{label}']"
    while "]]" in label:
        label = label.replace("]]", "] ]")
    if label.endswith("]") or _trac_unquotes(label):
        label += " "
    return f"[[{target}|{label}]]"


def _unescape_camelcase(text: str) -> str:
    """Undo `text()`'s CamelCase `!`-escaping for a link's display text.

    A TracWiki link's label (the second half of ``[url text]``) is opaque,
    literal text -- Trac never re-parses it for WikiFormatting, so it can
    never trigger the broken auto-link `text()` defends against (ticket
    #27). But `text()` runs on a link's inline children before `link()`
    ever sees them, with no way to know in advance that this particular
    text is headed into a link label rather than plain prose, so any
    CamelCase word in a link's text (e.g. the "SomePage" in `[SomePage]
    (wiki:SomePage)`, or the text mistune's autolink expansion sets equal
    to the url) arrives here already escaped. `link()` undoes it before
    using `text` for anything -- both so the visible label doesn't show a
    spurious "!", and so a `text == url` comparison used to detect
    autolinks (`<wiki:Page>` -> `[wiki:Page]`, not a doubled target) isn't
    broken by the two sides no longer matching.
    """
    return _CAMELCASE_ESCAPE_RE.sub("", text)


def _stash_bracket_syntax(markdown_text: str) -> tuple[str, Stash]:
    """Replace `[[...]]` spans with sentinel placeholders.

    Must run on the *raw* Markdown source, before mistune parses it.
    mistune's link-scanning splits a "[...]" span that doesn't resolve to
    a real link into several separate text fragments (open bracket / inner
    content / close bracket rendered via separate `text()` calls), so
    trying to shield these spans from *within* the per-fragment `text()`
    renderer doesn't work reliably -- by the time `text()` sees "PageOutline"
    on its own, the surrounding brackets that would identify it as
    macro/link syntax are already gone. The placeholder has to exist
    before mistune ever sees the "[" character (ticket #19/#27 interaction).

    Code spans are stashed first, before the macro/bracket passes, so a
    macro- or link-shaped example typed literally inside backticks (e.g.
    `` `[[BR]]` ``) is hidden from those regexes the same way it is hidden
    from mistune's own table-row splitter (ticket #45) -- see `_CODE_SPAN_RE`.

    Single-bracket TracWiki/InterTrac link syntax (`_SINGLE_BRACKET_LINK_RE`,
    ticket #44) is stashed last, after `[[...]]` is already out of the way,
    so a double-bracket span never has its own outer brackets mistaken for
    the single-bracket form's opening/closing pair.
    """
    placeholders = Stash(markdown_text)

    def stash_literal(m: re.Match[str]) -> str:
        return placeholders.add(m.group(0))

    def stash_code_span(m: re.Match[str]) -> str:
        # Only the body is hidden; the backtick runs (and, for N > 1, the
        # padding space mistune strips itself) stay in the text, so a span
        # restored where mistune did not parse a code span (a fenced block,
        # `[[...]]`, a link URL) reads exactly as written (#300 round 1).
        ticks, body = m.group(1), m.group(2)
        lead = trail = ""
        if (
            len(ticks) > 1
            and len(body) > 2
            and body[0] == body[-1] == " "
            and body.strip(" ")
        ):
            lead, trail, body = " ", " ", body[1:-1]
        hidden = placeholders.add(body)
        return f"{ticks}{lead}{hidden}{trail}{ticks}"

    text = _CODE_SPAN_RE.sub(stash_code_span, markdown_text)
    text = _sub_bracket_syntax(stash_literal, text)
    text = _sub_single_bracket_link(stash_literal, text)
    return text, placeholders


def _reject_nul(markdown_text: str) -> None:
    """Raise ValueError for input holding U+0000 (ticket #336): Trac
    cannot store it, and the flavour's math pass uses it for its own
    placeholders (`flavors._protect_math`)."""
    at = markdown_text.find("\x00")
    if at != -1:
        line = len(re.findall(r"\r\n|\r|\n", markdown_text[:at])) + 1
        raise ValueError(
            "markdown_to_tracwiki: the input holds a NUL character "
            f"(U+0000) on line {line}, which Trac cannot store; remove it."
        )


def _stash_for_flavor(
    markdown_text: str, flavor: str
) -> tuple[str, Stash]:
    """`_stash_bracket_syntax`, with the flavour's own syntax (ChatGPT's
    math) kept out of its reach: protected first, put back after, so the
    parser's flavour rules see it whole (#216). For the default flavour
    this is `_stash_bracket_syntax`. Raises ValueError for a NUL."""
    _reject_nul(markdown_text)
    protected, saved = protect_syntax(markdown_text, flavor)
    stashed, placeholders = _stash_bracket_syntax(protected)
    if saved:
        # A stashed span holds the math as written; the text proper gets
        # an inline formula hidden as one more placeholder (#216).
        placeholders[:] = [
            restore_syntax(p, saved) for p in placeholders
        ]
        stashed = restore_syntax(stashed, saved, hide=placeholders)
    return stashed, placeholders


def _restore_bracket_syntax(text: str, placeholders: Stash) -> str:
    """Restore sentinels stashed by `_stash_bracket_syntax` after rendering
    (`Stash.restore`)."""
    return placeholders.restore(text)


# -- Ticket #336: a link's `(...)` tail and a reference definition are
# parsed from the stashed text, where a stashed span hides whatever it
# holds: two unpaired backticks hide the quote that ends a title, and the
# link ran on over the text behind it. So one that holds a placeholder is
# parsed again from the text as typed, with mistune's own parser: it stands
# only if that takes the same whole span, and its url and title are those
# of the second parse. Only the span is restored, so the cost stays linear.


def _typed_parse_link(placeholders: Stash) -> Callable[..., Any]:
    """mistune's `helpers.parse_link` (the tail after a `](`), checked
    against the typed text."""

    def parse(src: str, pos: int, **kwargs: Any) -> Any:
        attrs, end = parse_link(src, pos, **kwargs)
        if end is None or not placeholders.pattern.search(
            src, pos, end
        ):
            return attrs, end
        typed = placeholders.restore(src[pos:end], as_typed=True)
        attrs, typed_end = parse_link(typed, 0, **kwargs)
        if typed_end != len(typed):
            return None, None
        return attrs, end

    return parse


def _link_close_with(parse: Callable[..., Any]) -> Callable[..., int]:
    """mistune's `link_close` rule with `parse` as its `parse_link`. The
    rule reads that name from its module, so its two functions are rebuilt
    over a copy of the module's globals; the module itself is untouched."""
    scope = dict(vars(mistune_links), parse_link=parse)
    for name in ("_close_bracket", "parse_link_close"):
        function = getattr(mistune_links, name)
        scope[name] = FunctionType(
            function.__code__, scope, name, function.__defaults__
        )
    return cast("Callable[..., int]", scope["parse_link_close"])


def _typed_ref_link(
    placeholders: Stash,
) -> Callable[[Any, re.Match[str], Any], int | None]:
    """mistune's `ref_link` rule (a reference definition), checked against
    the typed text. One that is none as typed is read with a NUL for each
    placeholder, which mistune refuses in a title or destination: the
    definition without its title, or no definition.

    No definition either, so the line stays as text: a label that holds a
    placeholder, which no reference can match (each span has its own
    number), and a `^` label, a footnote's (`_reject_unrepresentable_footnotes`
    leaves an orphan as typed)."""

    def rule(block: Any, m: re.Match[str], state: Any) -> int | None:
        last = state.last_token()
        if last and last["type"] == "paragraph":
            # A paragraph's next line, not a definition.
            return block.parse_ref_link(m, state)
        label = m.group("reflink_1")
        if label.startswith("^") or placeholders.pattern.search(label):
            return None
        refs = state.env["ref_links"]
        key = unikey(label)
        known = key in refs
        end = block.parse_ref_link(m, state)
        if end is None or not placeholders.pattern.search(
            state.src, m.end(), end
        ):
            return end
        if not known:
            refs.pop(key, None)
        head = state.src[m.start() : m.end()]
        tail = state.src[m.end() : end]
        for typed, whole in (
            (placeholders.restore(tail, as_typed=True), True),
            (placeholders.pattern.sub("\x00", tail), False),
        ):
            probe = block.state_cls()
            probe.process(head + typed)
            match = block.compile_sc(["ref_link"]).match(probe.src)
            probe_end = block.parse_ref_link(match, probe)
            if probe_end is None or (
                whole and probe_end != len(probe.src)
            ):
                continue
            data = probe.env["ref_links"].get(key)
            if data is not None and not known:
                refs[key] = data
            return end if whole else m.start() + probe_end
        return None

    return rule


def _typed_tails(placeholders: Stash) -> Plugin:
    """mistune plugin: the two checks above for one document's stash."""
    parse = _typed_parse_link(placeholders)

    def plugin(md: Any) -> None:
        md.inline.register("link_close", None, _link_close_with(parse))
        md.block.register(
            "ref_link", None, _typed_ref_link(placeholders)
        )
        # For `_link_forms_at`, which has only the inline state.
        md.before_parse_hooks.append(
            lambda md, state: state.env.update(
                tracwiki_parse_link=parse
            )
        )

    return plugin


# The TracLink resolver allowlist and `scheme:target` pattern live in
# `common`, shared with the link-target checks there (tickets #8, #13, #14,
# #17).


# Trac's quoted-target bracket link: `['Page']` or `["Page"]`, with an
# optional label (`['Page' label]`). Measured on this host:
# `app.config['SERVER_NAME']` and `d["key"]` render wiki links, so Markdown
# prose that subscripts with a string key would become one (and the write
# gate refuses the push). The label is whitespace other than a newline (NBSP
# and U+3000 included) and then at least one character that is not `]`,
# which backtracks as Trac does: `x['a' ] y` is plain text, `x['a'  ] y`
# (two spaces) is a link with an empty label. There is no lookahead for `[`
# or `(`: whether the span is a Markdown link is decided by mistune's link
# parser (`_parse_quoted_bracket`), so chained subscripts (`x['a']['b']`)
# are all caught and `handlers['get'](req, resp)` is too. A span with no
# closing bracket (`y['k'`) is not a link and does not match (ticket #241).
_QUOTED_BRACKET_LINK_RE = re.compile(
    r"""\[(?:"[^"\n]+"|'[^'\n]+')(?:[^\S\n]+[^\]\n]+)?\]"""
)

# mistune's own link-opening pattern (`!?\[`), compiled once: the position
# of a quoted bracket is handed to `InlineParser.parse_link` through a match
# of it.
_LINK_OPEN_RE = re.compile(
    mistune.inline_parser.InlineParser.SPECIFICATION["link"]
)

# mistune 3.4 resolves a link at its closing `]` (a delimiter stack, with a
# `link_close` rule), which is why the bracket rules decide at the `[` with
# `_link_forms_at` (ticket #263).

# Trac's shref (`scheme:target`), as the bracket rules need it. Measured on
# `/trac_test` (ticket #258): the scheme is `LINK_SCHEME`
# `[a-zA-Z][-a-zA-Z0-9+._]*` and may START MID-TOKEN, at any ASCII letter
# (`über:` is read from `b`, `a_b:` from `b`); the target must be non-empty
# and start with `SHREF_TARGET_FIRST` `[\w/?!#@]`, not `_`. Only then does
# Trac's URL pattern take the characters of a bracket after it (`x:a[0]`,
# `x:/[0]`, `https://e.com/a['b']`), and an escape there would only add a
# visible `!`. After an empty target (`Sources:[3]`) or one starting with any
# other character (`x:.[0]`) Trac takes no shref and the bracket links.
_SCHEME_CHARS = frozenset(
    "-+._0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
)
_SHREF_TARGET_FIRST_RE = re.compile(r"[\w/?!#@]")

# A token longer than this is not scanned: bounds the backwards scan so a
# long unbroken run of text costs a constant per quoted bracket.
_SCHEME_RUN_MAX = 2048


def _intraword(src: str, pos: int) -> bool:
    """Whether the character at `pos` follows an alphanumeric one (Unicode
    letters and digits included), as the `_` of `snake_case` does."""
    return pos > 0 and src[pos - 1].isalnum()


def _scheme_run_has_letter(src: str, colon: int, lo: int) -> bool:
    """Whether the maximal run of `LINK_SCHEME` characters just before the
    colon at `colon` (not before `lo`) holds an ASCII letter, so that Trac
    can start a scheme in it."""
    has_letter = False
    i = colon
    while i > lo and src[i - 1] in _SCHEME_CHARS:
        i -= 1
        if src[i].isalpha():
            has_letter = True
    return has_letter


# A CommonMark backslash escape: a `\` before an ASCII punctuation character.
_BACKSLASH_ESCAPE_RE = re.compile(r"\\([!-/:-@\[-`{-~])")


def _bracket_prefix_kind(
    src: str,
    end: int,
    *,
    delimiters_end_token: bool = False,
    unescape: bool = False,
) -> str:
    r"""How Trac reads the token ending at `end`, where a bracket shape
    opens, and so what the shape needs (tickets #241, #249, #258). One of:

    - `"taken"`: the token holds a `scheme:` followed by a target that Trac's
      shref accepts, so the shref already takes the characters after it and
      the bracket is left bare. Any colon counts, not only the first
      (`x:y:[0]` is taken at the second colon; `a:` before `b:` does not
      matter). No `<` or `>` and no `||` (two adjacent pipes; a single `|`
      is allowed in a target) may lie after the colon in the token.
    - `"bare_colon"`: not taken, and the token ends in `scheme:` with nothing
      between the colon and the bracket. Trac's shref cannot start with `[`
      and the plain `!` escape then shows (`Sources:![3]`), so the shape is
      written `[[span()]]!` + shape (an empty `<span>`, measured plain text
      with no warning).
    - `"plain"`: anything else; the plain `!` escape.

    The token T is what lies between `end` and the previous whitespace (or
    the length bound), whatever it holds: `[`, `]`, `>` and `)` do not end
    it, as Trac's shref target may hold them (`(x:a)['b']`, `f(x)y:a[0]`).
    A colon at k in T is a scheme colon when the maximal run of
    `LINK_SCHEME` characters before it holds an ASCII letter.

    With `unescape` the backslash escapes of T are removed first (a `\` before
    ASCII punctuation, left to right so `\\` is one backslash), for a caller
    that classifies on the Markdown source (`Sources\:[3]`); `text()` works
    on text mistune has already unescaped and leaves it off.

    With `delimiters_end_token` a `*` (or `~`) ends the token as whitespace does,
    and so does a `_` unless the character before it is alphanumeric
    (`str.isalnum()`, so Unicode letters and digits count): as in
    CommonMark, an intraword `_` cannot open or close emphasis, while an
    intraword `*` can (`a*x:['a']*`). mistune parses emphasis over the
    whole source and leaves the delimiters in `src`, so the bracket rules
    ask for this boundary. So does `~` (the `~~` of a strikethrough, #294:
    Trac reads `~~x:[0]~~` as a strike-out around the scheme run `x:`,
    measured on Trac 1.6). `text()` classifies the same way on a merged
    run, where the run's start is the boundary (`delimiters_end_token`
    off)."""
    i = end
    floor = max(0, end - _SCHEME_RUN_MAX)
    while i > floor:
        c = src[i - 1]
        if c.isspace() or (
            delimiters_end_token
            and (c in "*~" or (c == "_" and not _intraword(src, i - 1)))
        ):
            break
        i -= 1
    else:
        if i > 0 and not src[i - 1].isspace():
            return "plain"
    t = src[i:end]
    if unescape and "\\" in t:
        t = _BACKSLASH_ESCAPE_RE.sub(r"\1", t)
    # Colons after the last `<`, `>` or `||` only.
    lo = max(t.rfind("<") + 1, t.rfind(">") + 1, t.rfind("||") + 1)
    k = t.find(":", lo)
    while k != -1:
        if (
            k + 1 < len(t)
            and t[k + 1] != "_"
            and _SHREF_TARGET_FIRST_RE.match(t, k + 1)
            and _scheme_run_has_letter(t, k, 0)
        ):
            return "taken"
        k = t.find(":", k + 1)
    if t.endswith(":") and _scheme_run_has_letter(t, len(t) - 1, 0):
        return "bare_colon"
    return "plain"


# mistune's own bracket token (`helpers._INLINE_SQUARE_BRACKET_RE`): a `[` or
# `]` that an even run of backslashes (none included) precedes, so `\[` is not
# one and `\\[` is.
_SQUARE_BRACKET_RE = re.compile(r"(?<!\\)(?:\\\\)*[\[\]]")


def _close_bracket_map(src: str) -> dict[int, int]:
    """The matching `]` of every `[` in `src` that has one, in one linear
    pass, with `parse_link_text`'s semantics: each bracket token is found
    by `_SQUARE_BRACKET_RE`; a token that is exactly `]` closes the
    innermost open one (with none open it is ignored), and every other
    token opens one, a `[` never closed is not in the map. For a `[` at
    `p`, `_close_bracket_map(src).get(p)` is the position of the `]` that
    `parse_link_text(src, p + 1)` stops at (it counts levels from just
    after `p`, which comes to the same pairing).

    The quirk is mistune's and is kept: `parse_link_text` compares the
    whole token with `"]"`, and the token holds the even backslash run
    before the bracket (`\\\\]` is one token), so a `]` after two
    backslashes counts as an opener there, not a closer."""
    closes: dict[int, int] = {}
    opened: list[int] = []
    for m in _SQUARE_BRACKET_RE.finditer(src):
        if m.group(0) != "]":
            opened.append(m.end() - 1)
        elif opened:
            closes[opened.pop()] = m.end() - 1
    return closes


def _bracket_cache(
    state: Any,
) -> tuple[dict[int, int], dict[int, bool]]:
    """The bracket map of `state.src` and the answers of `_link_forms_at`
    so far, computed lazily and kept on the state (one per inline source:
    mistune gives a nested source its own state; the cache is rebuilt if
    `state.src` is not the string it was built for)."""
    cache = getattr(state, "_tracwiki_bracket_cache", None)
    if cache is None or cache[0] is not state.src:
        cache = (state.src, _close_bracket_map(state.src), {})
        state._tracwiki_bracket_cache = cache
    return cache[1], cache[2]


def _link_forms_at(state: Any, open_pos: int) -> bool:
    """Whether a link forms at the `[` at `open_pos` of `state.src`.

    It decides at the `[` what mistune 3.4 decides at the `]`: a mirror of
    its `_close_bracket` and `_parse_reference`, built from mistune's own
    helpers. A `]` followed by a `(` destination `helpers.parse_link`
    accepts is an inline link. Otherwise the reference table
    (`state.env["ref_links"]`) is tried with the explicit `[label]` that
    follows, or else with the bracket's own text, which counts only when it
    holds no nested bracket and is not over-long (then `parse_link_label`
    finds no label). The `]` of a text with nested brackets comes from
    `_close_bracket_map`, not from a scan per call. Code spans, autolinks
    and inline HTML that cross the `]` are not modelled; a wrong "yes" is
    caught by the escape on the opener that survives (`_bracket_rule`).
    """
    closes, answers = _bracket_cache(state)
    answer = answers.get(open_pos)
    if answer is None:
        answer = answers[open_pos] = _link_forms_at_uncached(
            state, open_pos, closes
        )
    return answer


def _link_forms_at_uncached(
    state: Any, open_pos: int, closes: dict[int, int]
) -> bool:
    src = state.src
    label, end = parse_link_label(src, open_pos + 1)
    if label is None or end is None:
        close = closes.get(open_pos)
        if close is None:
            return False
        label, end = None, close + 1
    parse = state.env.get("tracwiki_parse_link", parse_link)
    if src.startswith("(", end) and parse(src, end + 1)[1] is not None:
        return True
    refs = state.env.get("ref_links")
    if not refs:
        return False
    key_label = None
    if src.startswith("[", end):
        key_label, _ = parse_link_label(src, end + 1)
    if not key_label:
        key_label = label
    return key_label is not None and unikey(key_label) in refs


# Trac's numeric changeset and log bracket links, as one pattern (ticket
# #249). Sources, Trac 1.6: trac/versioncontrol/web_ui/changeset.py
#   !?\[(?P<it>[a-zA-Z.+-]*?\s*)(?:[0-9]+|[a-fA-F0-9]{8,})
#       (?:/[^\]]*)?(?:\?[^\]]*)?(?:#[^\]]*)?\]
# and log.py
#   !?\[(?P<it>[a-zA-Z.+-]*?\s*)(?:RANGES|CSET(?:[:-]CSET)?)(?:[/?][^\]]*)?\]
# with CSET `(?:[0-9]+|[a-fA-F0-9]{8,})` and RANGES (trac.util.Ranges.RE_STR)
# `[0-9]+(?:[-:][0-9]+)?(?:,​?[0-9]+(?:[-:][0-9]+)?)*`. Line-local
# adjustments: the prefix whitespace is `[^\S\n]*` and each `[^\]]*` is
# `[^\]\n]*`. Measured on this host (render only): `x[0]`, `rows[12]`,
# `x[1:3]`, `x[0,1]`, `x[1-3]`, `x[deadbeef]`, `x[12/path]`, `x[1:3/p]`,
# `x[12?a]`, `x[12#b]` and `x[trac 12]` render as links; `x[0, 1]`,
# `x[1.5]`, `x[0:]`, `x[:3]`, `x[cafe]` and `x[n-1:n]` do not match; `x[-1]`,
# `x[i+1]`, `x[.5]` and an unknown prefix (`x[abc 12]`, `x[ 12]`, `x[abc12]`)
# match but Trac's resolver yields text. Trac's `!` escape on every shape
# that matches renders plain text with no visible `!`, so every match is
# escaped and the pattern stays an exact mirror (no exclusion rule).
#
# Linear time (the first version took 49 s on `x[1/` + `?#` * 2000 and 32 s
# on `x[` + `a` * 20000). Two changes, neither altering which brackets
# match except for the prefix bound below:
#   - the changeset alternative's three optional tails
#     `(?:/..)?(?:\?..)?(?:#..)?` accept exactly the strings of one tail
#     `(?:[/?#][^\]\n]*)?`, since each tail runs to the first `]`; the
#     three-way split is what made the backtracking cubic. The log
#     alternative keeps its own `[/?]` tail (`#` is not a log tail).
#   - the InterTrac prefix is bounded to 32 characters. Only a KNOWN
#     InterTrac prefix makes a link (measured: an unknown prefix renders as
#     text) and known prefixes are short, so a longer run left bare still
#     renders as text; the bound caps the lazy prefix against the hex run.
# No possessive quantifiers: an id run is followed by a character that is
# never part of an id, so backtracking into it fails at once.
_NUMERIC_BRACKET_LINK_RE = re.compile(
    r"\[[A-Za-z.+-]{0,32}?[^\S\n]*"
    r"(?:"
    r"(?:[0-9]+|[a-fA-F0-9]{8,})(?:[/?#][^\]\n]*)?\]"
    r"|"
    r"(?:[0-9]+(?:[-:][0-9]+)?(?:,​?[0-9]+(?:[-:][0-9]+)?)*"
    r"|(?:[0-9]+|[a-fA-F0-9]{8,})"
    r"(?:[:-](?:[0-9]+|[a-fA-F0-9]{8,}))?)"
    r"(?:[/?][^\]\n]*)?\]"
    r")"
)


def _closes_before_newline(state: Any, opener: int) -> bool:
    """Whether a `]` lies between the `[` at `opener` and the next newline
    of `state.src` (a bracket shape ends at one and holds no newline). The
    next `]` and the next newline are found once and kept on the state
    while the opener's position stays inside the stretch they were found
    for, so a line of many openers costs one find, not one per opener."""
    src = state.src
    cache = getattr(state, "_tracwiki_stops", None)
    if cache is None or cache[0] is not src:
        cache = [src, -1, -1, -1, -1]
        state._tracwiki_stops = cache
    newline_from = opener + 1
    close_from = opener + 2
    if not cache[3] <= newline_from <= cache[4]:
        found = src.find("\n", newline_from)
        cache[3], cache[4] = (
            newline_from,
            found if found != -1 else len(src),
        )
    if not cache[1] <= close_from <= cache[2]:
        found = src.find("]", close_from)
        cache[1], cache[2] = (
            close_from,
            found if found != -1 else len(src),
        )
    return cache[2] < cache[4]


_BRACKET_RULES = ("quoted_bracket", "numeric_bracket")


def _other_rules(
    inline: Any, gate: re.Match[str], state: Any
) -> int | None:
    """What mistune would have done at `gate` had no bracket-shape rule
    matched there: the first of the other rules that matches at the same
    position (the link rule, which takes every `[`), or None."""
    rules = [r for r in inline.rules if r not in _BRACKET_RULES]
    m = inline.compile_sc(rules).match(state.src, gate.start())
    if m is None:
        return None
    return inline.parse_method(m, state)


def _bracket_rule(
    token_type: str, shape_re: re.Pattern[str]
) -> Callable[[Any, re.Match[str], Any], int | None]:
    """Build an inline rule: a Trac bracket-link shape in prose becomes a
    `token_type` token, which the renderer writes with Trac's `!` escape
    (tickets #241, #249).

    Registered `before="link"`: mistune tries rules at the leftmost
    position in rule order, and a rule after `link` never sees a `[` that
    `link` gave up as text. Because it is an inline rule it fires only
    where mistune sees prose: a link or image destination, a reference
    definition, a link title, an autolink, a code span and a
    backslash-escaped bracket are all consumed by their own rules first.

    Real links first: a link mistune would form at the `[` (an inline link
    `["T"](url)`, or a reference link the document defines: `["T"][id]`,
    `["T"]`, `["T"][]`) is converted as before. Anything else is the
    whole shape as ONE token, whatever surrounds it: no opener is pushed,
    so a `]` inside the shape cannot close an outer opener. The rule does
    not ask whether the shape sits in a link label. The renderer does, at
    the one place it is known (the link depth in `render_token`): a quoted
    bracket always gets the `!` (#241), a numeric one gets it everywhere
    except inside a link's children (#249: Trac does not consume the `!`
    inside a bracket-link label, so it would show, and the bare form links
    nothing there). The parser's `in_link` cannot answer that: inline HTML
    such as `<a name=q>` sets it with no link in sight, and on mistune 3.4
    an inner link deactivates the outer opener, so a label that looked
    like a link's is prose after all.

    The escape fallback depends on how Trac reads the token just before the
    match (`_bracket_prefix_kind`, ticket #258): `taken` (a `scheme:` with
    a target Trac's shref accepts, so its URL pattern already takes the
    characters after it) leaves the `[` as text; `bare_colon` (the token
    ends in `scheme:`, where a plain `!` would show) and every other case
    emit the shape token, carrying the kind in its attrs, which the
    renderer writes as `[[span()]]!` + shape or `!` + shape. A real link
    directly after a `word:` (`Note:[1](http://x)`) is not affected, as it
    was not before the rule existed. A shape that arrives as text instead
    (a backslash-escaped `\\[`, which mistune's escape rule takes first)
    is escaped by `text()` with the same classifier.

    mistune 3.4 (#263) decides a link at its `]`: `parse_link` always
    pushes an opener and returns, so it cannot tell. The rule decides at
    the `[` with `_link_forms_at`, and declining means letting mistune push
    its own opener (`parse_link`), because returning None would leave a
    later `]` to close an outer opener early. The rule is registered with a
    leading `!?` so an image opener `![` does not take the `[` first: a
    bang before a real image is the image's, and any other bang is text.
    The opener of a link that does not form after all (an inner link
    deactivates it) survives as a `{token_type}_open` token, which the
    renderer writes like the shape. The prefix check skips emphasis
    delimiters as token boundaries, which 3.4 leaves in the source
    (`delimiters_end_token`).

    What mistune's scanner is given is only a gate (`_QUOTED_BRACKET_GATE`
    and `_NUMERIC_BRACKET_GATE`: the opener and the character after it), not the shape's own pattern, and
    this function matches the shape (`shape_re`) at the opener itself,
    but only when a `]` lies before the next newline, which every shape
    needs. A pattern in mistune's combined regex is tried at every `[` of
    a line, and a shape's label or tail reads to the end of the line when
    no `]` follows: `['a' ` repeated was quadratic inside one `re` call
    (ticket #289, which holds the GIL). Where there is no shape, the rules
    after this one are asked (`_other_rules`), which is what mistune did
    when the shape's pattern did not match.
    """
    full_re = re.compile(_REGISTER_PREFIX + shape_re.pattern)

    def match_shape(
        inline: Any, m: re.Match[str], state: Any
    ) -> re.Match[str] | None:
        src = state.src
        opener = m.start() + (
            1 if src.startswith("!", m.start()) else 0
        )
        if not _closes_before_newline(state, opener):
            return None
        return full_re.match(src, m.start())

    def rule(
        inline: Any, gate: re.Match[str], state: Any
    ) -> int | None:
        m = match_shape(inline, gate, state)
        if m is None:
            return _other_rules(inline, gate, state)
        src = state.src
        br = m.start()
        raw = m.group(0)
        if raw.startswith("!"):
            br += 1
            raw = raw[1:]
            if _link_forms_at(state, br):
                # A real image: its opener takes the bang too.
                link_m = _LINK_OPEN_RE.match(src, m.start())
                assert link_m is not None
                return inline.parse_link(link_m, state)
            inline.process_text("!", state)
        link_m = _LINK_OPEN_RE.match(src, br)
        assert link_m is not None
        if _link_forms_at(state, br):
            index = len(state.tokens)
            pos = inline.parse_link(link_m, state)
            opener = state.tokens[index]
            assert opener["type"] == "text" and opener["raw"] == "["
            opener["type"] = f"{token_type}_open"
            kind = _bracket_prefix_kind(
                src, br, delimiters_end_token=True, unescape=True
            )
            if kind == "bare_colon":
                opener["attrs"] = {"kind": kind}
            return pos
        kind = _bracket_prefix_kind(
            src, br, delimiters_end_token=True, unescape=True
        )
        if kind == "taken":
            return inline.parse_link(link_m, state)
        state.append_token(
            {
                "type": token_type,
                "raw": raw,
                "attrs": {"kind": kind},
            }
        )
        return m.end()

    return rule


# The rules match a leading `!` so an image opener `![` does not take the `[`
# first (see `_bracket_rule`).
_REGISTER_PREFIX = "!?"

# What mistune's scanner is given for each rule (`_bracket_rule`): the
# opener and the one character after it that tells the two shapes apart (a
# quote opens a quoted target; a numeric one starts with anything else but
# `]` or a newline). The shape itself is matched by the rule.
_QUOTED_BRACKET_GATE = _REGISTER_PREFIX + r"""\[(?=["'])"""
_NUMERIC_BRACKET_GATE = _REGISTER_PREFIX + r"""\[(?=[^\]\n"'])"""

_parse_quoted_bracket = _bracket_rule(
    "quoted_bracket", _QUOTED_BRACKET_LINK_RE
)
_parse_numeric_bracket = _bracket_rule(
    "numeric_bracket", _NUMERIC_BRACKET_LINK_RE
)


def _quoted_bracket_links(md: Any) -> None:
    """mistune plugin: `_parse_quoted_bracket` as an inline rule before
    `link`."""
    md.inline.register(
        "quoted_bracket",
        _QUOTED_BRACKET_GATE,
        _parse_quoted_bracket,
        before="link",
    )


def _numeric_bracket_links(md: Any) -> None:
    """mistune plugin: `_parse_numeric_bracket` as an inline rule before
    `link`."""
    md.inline.register(
        "numeric_bracket",
        _NUMERIC_BRACKET_GATE,
        _parse_numeric_bracket,
        before="link",
    )


# The mistune plugin set for every parse of Markdown in this module. The
# converter and the `list_item_split` detector (#125) must agree on what is
# a table, so both read this one list (ticket #142). `table_in_list` and
# `table_in_quote` let a GFM table indented under a list item or after a
# `>` marker parse as a table instead of lazy paragraph text; they are
# addressed by dotted path because a bare name raises ValueError.
_MISTUNE_PLUGINS = [
    "table",
    "strikethrough",
    "mistune.plugins.table.table_in_list",
    "mistune.plugins.table.table_in_quote",
    _quoted_bracket_links,
    _numeric_bracket_links,
]


def _indent_nonblank(lines: list[str], indent: str) -> list[str]:
    """Prefix every non-blank line with `indent`; a blank line stays blank
    rather than picking up trailing whitespace (tickets #75, #112)."""
    return [indent + line if line else line for line in lines]


def _indent_text_lines(
    lines: list[str],
    text_indent: str,
    continuation_indent: str,
    *,
    list_open: bool,
) -> list[str]:
    """Indent the non-blank `lines` of a text run: with `text_indent` while
    Trac still has the list open, with `continuation_indent` (master's text
    column) from the first EMPTY line on, or from the start when `list_open`
    is False (an empty line was already emitted before the run). Trac ends a
    list at an empty line, so the marker + 3 cap (`text_indent`, #178) means
    nothing after one. A blank line stays blank."""
    out: list[str] = []
    for line in lines:
        if not line:
            list_open = False
            out.append(line)
        else:
            out.append(
                (text_indent if list_open else continuation_indent)
                + line
            )
    return out


def _is_paragraph_token(token: dict[str, Any]) -> bool:
    """True for a paragraph-like block token (``paragraph``/``block_text``)."""
    return token.get("type") in ("paragraph", "block_text")


# A line that starts like this is TracWiki passed through verbatim (a
# `{{{#!html` block, a heading, a `||` row, a rule). Ticket #143 review
# (F1): " [[BR]][[BR]]" appended to such a paragraph lands on its last line,
# and `}}} [[BR]][[BR]]` never closes the block (measured on Trac: it
# swallows the rest of the page).
_PASSTHROUGH_LINE_PREFIXES = ("{{{", "}}}", "||", "=", "----")


def _has_passthrough_line(
    text: str, *, first_only: bool = False
) -> bool:
    """True when a line of `text` (only its first non-blank one with
    `first_only`) starts, stripped, like passed-through TracWiki."""
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(_PASSTHROUGH_LINE_PREFIXES):
            return True
        if first_only:
            return False
    return False


def _starts_a_block_in_trac(text: str) -> bool:
    """True when the first line of `text`, stripped, starts a Trac block of
    its own: a ``>`` citation line, or a list marker (``*``, ``-``, ``1.``,
    ``a.``, ``ii.``; Trac's list-marker grammar, `_LIST_MARKER_RE`).
    Directly under a citation either would join the quote or open a nested
    item (#145 review F3, e.g. a Markdown ``\\>`` or ``1\\.``)."""
    first = text.lstrip().split("\n", 1)[0].strip()
    return first.startswith(">") or bool(
        _LIST_MARKER_RE.match(" " + first)
    )


def _item_runs(
    children: list[dict[str, Any]],
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Group a list item's children into runs, in SOURCE order (#112): the
    one grouping `render_token`'s list_item case and `find_list_item_splits`
    share, so the two cannot drift.

    The kinds are ``list`` (one nested list), ``table`` (#142: a GFM table,
    rendered as a ``{{{#!div}}}`` block), ``quote`` (#145: a blockquote,
    only once the item has content and only when it is not empty),
    ``code`` (#144: a fenced block) and ``text`` (every other child,
    adjacent ones merged into one run). Every list,
    table, code block and quote is a run of its own.
    """
    runs: list[tuple[str, list[dict[str, Any]]]] = []
    content_seen = False
    for child in children:
        child_type = child.get("type")
        kind = (
            "list"
            if child_type == "list"
            else "table"
            if child_type == "table"
            else "quote"
            if child_type == "block_quote"
            and content_seen
            and any(
                c.get("type") != "blank_line"
                for c in child.get("children") or []
            )
            else "code"
            if child_type == "block_code"
            else "text"
        )
        if child_type != "blank_line":
            content_seen = True
        if runs and kind == "text" and runs[-1][0] == "text":
            runs[-1][1].append(child)
        else:
            runs.append((kind, [child]))
    return runs


def _ends_with_citation(text: str) -> bool:
    """Whether the last non-empty line of ``text`` is a Trac citation line
    (starts with ``>`` once stripped)."""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    return bool(lines) and lines[-1].startswith(">")


def _item_block_separator(
    prev_kind: str,
    next_kind: str,
    list_seen: bool,
    prev_text: str,
    next_text: str,
) -> Literal[
    "br", "adjacent", "blank", "quote_gap", "between", "marker"
]:
    """How two neighbouring blocks of a list item are separated (#143, #145).

    Trac ends a list at any blank line, so the pre-#143 "blank" is the
    fallback and the other two keep the block inside the ``<li>``:

    * ``"br"``: the earlier paragraph's last line ends ``" [[BR]][[BR]]"``
      and the next paragraph follows on the next line. Kinds ``para`` then
      ``para``.
    * ``"adjacent"``: the next paragraph goes on the line after a ``code``
      or ``table`` child, no blank line.
    * ``"blank"``: everything else (a text run after a nested list that
      ``"between"`` refuses, ...).
    * ``"quote_gap"`` (#145): a lone ``>`` line, between two sibling
      blockquotes of one item. Trac shows one blockquote with two paragraphs.
    * ``"between"`` (#176): a ``para`` run directly after a nested list
      (``prev_kind == "list"``): no blank line, its first line at the item's
      marker column + 1, strictly between its marker and the nested list's,
      and every later line at the item's continuation indent.
      Trac then closes the nested list and continues the OUTER item
      (measured on /trac_test), which is innermost again afterwards, so the
      caller resets `list_seen`. Refused (``"blank"``, today's form) when
      the run holds a passthrough line (any line, F1), holds a blank line
      (``"\\n\\n"``: it would end the list) or starts a block in Trac
      (``_starts_a_block_in_trac``: a list marker at that column opens an
      item, ``>`` a citation).
    * ``"marker"`` (#197): a ``quote`` directly after a nested list
      (``prev_kind == "list"``): no blank line, every ``>`` line at the
      item's MARKER column. Such a citation line closes every nested list
      whose marker column is greater, so the quote lands in the outer item
      (measured on /trac_test: several lines, text after it, a second quote
      joined by ``>``, an ordered item, depth 1). The item is innermost
      again afterwards, so the caller resets `list_seen`. Refused
      (``"blank"``, the pre-#197 form) when the nested list's text
      (`prev_text`) holds a blank line (Trac has closed every list there, so
      the ``>`` renders outside the item and the next item starts a new
      list) or ends with a citation line (the ``>`` joins that
      blockquote); measured on /trac_test.

    A ``quote`` (#145) is Trac's citation syntax, ``> `` lines at the item's
    continuation indent: ``"adjacent"`` after the item text (kind ``para``),
    a ``para``/``text`` run, or a ``code``/``table`` child, and a following
    paragraph is ``"adjacent"`` to it too. ``"blank"`` keeps the pre-#145
    form (blank line, two-space-indented quote) where Trac cannot take the
    citation at the continuation indent: once a nested list has appeared and
    no paragraph or quote has closed it since (it would attach to the
    innermost nested item, #112/#125; a ``"between"`` run closes it, #176,
    and so does a quote directly after the list, ``"marker"``, #197), and
    after a run with a passthrough line (F1 below). Where the list was seen
    but the quote does not directly follow it (after a ``code`` or ``table``
    child that attached to the nested item, a ``text`` run, ...) it stays
    ``"blank"``: unmeasured.

    Review fixes (#145): a ``quote`` is also ``"blank"`` after a run whose
    text already holds a blank line, and a paragraph after a quote is
    ``"blank"`` when its first line starts a block of its own in Trac
    (``_starts_a_block_in_trac``: ``>`` would join the quote, a list marker
    would open a nested item). ``plain_quote`` is the kind of a quote that
    kept the pre-#145 form; whatever follows it is ``"blank"``, as before.

    Kinds are ``para`` (a paragraph, or a run starting with one), ``code``,
    ``table``, ``quote``, ``plain_quote``, ``list`` and ``text`` (any other
    block). The texts
    are the rendered TracWiki on either side of the boundary (`prev_text` may be
    empty for a ``code``/``table`` child, which cannot hold a passthrough
    line at its end).

    Review fixes: a boundary with a passthrough line (`_has_passthrough_line`;
    ANY line of either paragraph for ``"br"``, the first line of the next run
    for ``"adjacent"``) stays ``"blank"`` (F1). `list_seen` says a nested list
    came earlier in the item: ``"adjacent"`` then becomes ``"blank"``, since
    Trac attaches a block with no blank line to the innermost open item, the
    nested one (F2). ``"br"`` inside one run is unaffected: the run itself is
    already where it is.
    """
    if next_kind == "quote":
        if list_seen:
            if (
                prev_kind == "list"
                and "\n\n" not in prev_text
                and not _ends_with_citation(prev_text)
            ):
                return "marker"
            return "blank"
        if prev_kind == "quote":
            return "quote_gap"
        if prev_kind in ("code", "table"):
            return "adjacent"
        if (
            prev_kind in ("para", "text")
            and not _has_passthrough_line(prev_text)
            and "\n\n" not in prev_text
        ):
            return "adjacent"
        # A list, a quote that kept the pre-#145 form, or a run that
        # already holds a blank line (the list ended there; unmeasured).
        return "blank"
    if next_kind != "para":
        return "blank"
    if prev_kind == "list":
        if (
            _has_passthrough_line(next_text)
            or "\n\n" in next_text
            or _starts_a_block_in_trac(next_text)
        ):
            return "blank"
        return "between"
    if prev_kind == "quote":
        if (
            list_seen
            or _has_passthrough_line(next_text, first_only=True)
            or _starts_a_block_in_trac(next_text)
        ):
            return "blank"
        return "adjacent"
    if prev_kind == "para":
        if _has_passthrough_line(prev_text) or _has_passthrough_line(
            next_text
        ):
            return "blank"
        return "br"
    if prev_kind in ("code", "table"):
        if list_seen or _has_passthrough_line(
            next_text, first_only=True
        ):
            return "blank"
        return "adjacent"
    return "blank"


def _heading_slug(rendered_text: str) -> str:
    """Return the GitHub-style anchor slug for a rendered heading text.

    Used by :meth:`TracWikiRenderer.heading` to emit an explicit Trac
    heading anchor (``== Heading == #heading``) so cross-page links
    written as Markdown ``[text](#heading)`` resolve after conversion.
    Without this, Trac auto-generates a heading id by stripping
    whitespace + non-alphanumerics WITHOUT lowercasing — ``#Heading``
    or ``#WikiTaskIndexPageSchema`` — which never matches the
    Markdown source's ``#heading`` / ``#wiki-task-index-page-schema``.
    """
    cleaned = rendered_text
    # Strip TracWiki inline markers our own renderer emits before us.
    cleaned = (
        cleaned.replace("'''", "").replace("''", "").replace("`", "")
    )
    cleaned = _SLUG_DROP_RE.sub("", cleaned)
    cleaned = cleaned.strip().lower()
    cleaned = _SLUG_WS_RE.sub("-", cleaned)
    return cleaned


# -- Ticket #300: the Image macro's values.


def _macro_value(value: str) -> str | None:
    """`value` as an Image macro argument value, or None if it cannot be
    written. Measured on Trac 1.6: the macro splits its arguments on commas
    and reads a quote character as a quote (an unquoted `it's` is read as
    `it`), so a value holding either is wrapped in `"`, or in `'` when it
    holds a `"`. There is no escape. A value with `]]` ends the macro, and
    one holding both quote characters has no quoted form."""
    if "]]" in value:
        return None
    if "," not in value and "'" not in value and '"' not in value:
        return value
    if '"' not in value:
        return f'"{value}"'
    if "'" not in value:
        return f"'{value}'"
    return None


def _image_link_target(url: str) -> str | None:
    """A link's url as an Image macro `link=` value, mapped as `link()`
    maps it, or None if it cannot be written. A quoted `link=` value drops
    the link (measured), so the value is never quoted: a comma in an
    http, https or ftp target is written `%2C`, and a target that is
    anything else with a comma, holds whitespace, a quote or `]]`, or is a
    `#fragment` or `//` target has no form."""
    if url.startswith(("http://", "https://", "ftp://")):
        target = url.replace(",", "%2C")
    elif url.startswith("mailto:"):
        target = url
    elif url.startswith(("#", "//")):
        return None
    else:
        traclink = SCHEME_RE.match(url)
        if traclink:
            if traclink.group("scheme").lower() not in TRACLINK_SCHEMES:
                return None
            target = url
        elif ":" in url:
            return None
        else:
            target = f"wiki:{url}"
    if "," in target or "]]" in target:
        return None
    if re.search(r"""\s|['"]""", target):
        return None
    return target


# -- Ticket #300: emphasis next to a literal quote.
#
# `emphasis` and `strong` write private-use sentinels, not quotes, because
# whether a span can be written as ''x'' is decided by what stands next to
# it, and the right-hand neighbour is not known when `strong()` runs. A
# literal `'` that touches a span's own token makes Trac read a different
# toggle (`*'a'*` as `'''a'''`, `*x*'s` as `''x'''s`), so that span is
# written with Trac's WikiCreole tokens, `//` and `**`, instead.
# `_resolve_emphasis` is the final pass; `_choose_sentinels` picks characters
# the input does not hold, so nothing typed can be mistaken for one.
_DEFAULT_SENTINELS = "\ue000\ue001\ue002\ue003"


def _choose_sentinels(*texts: str) -> str:
    """Four private-use characters (emphasis open and close, strong open
    and close) that occur in none of `texts`, nor in what `text()` makes
    of them: it decodes character references, so `&#xE000;` is the
    character itself by then (ticket #300, review round 1)."""
    joined = "".join(texts)
    used = set(joined) | set(_CHAR_REF_RE.sub(_decode_char_ref, joined))
    chosen: list[str] = []
    code = 0xE000
    while len(chosen) < 4:
        char = chr(code)
        if char not in used:
            chosen.append(char)
        code += 1
    return "".join(chosen)


_EXCERPT_CHARS = 40


def _ends_in_link_shape(content: str) -> bool:
    """True when the last whitespace-delimited word of `content` holds a
    `:` followed by a non-space character (`ticket:12`, `Note:done'`).
    Trac reads that word as a short link whose target takes the closing
    `//` (measured on Trac 1.6, ticket #300)."""
    words = content.split()
    return bool(words) and re.search(r":\S", words[-1]) is not None


def _excerpt(content: str) -> str:
    """`content` cut to `_EXCERPT_CHARS` for a warning."""
    if len(content) <= _EXCERPT_CHARS:
        return content
    return content[:_EXCERPT_CHARS] + "..."


# -- Ticket #335: emphasis next to a literal `!`.
#
# Trac reads a `!` directly before a toggle token as an escape, so it is
# written `[[span(!)]]`. After a short link or URL the macro is swallowed by
# the link's target, so the link goes into the macro with the `!` (measured
# on Trac 1.6). Every pattern here is linear (#289).

# Spans in which a `:` starts no short link: backticks, inline braces, a
# macro, a bracket link.
_BANG_MASK_RE = re.compile(
    r"`[^`\n]*`"
    r"|\{\{\{[^{}\n]*\}\}\}"
    r"|\[\[[^\[\]\n]*(?:\[(?!\[)[^\[\]\n]*)*\]\]"
    r"|\[[A-Za-z][\w+.-]*:[^\[\]\s]+(?:[ \t][^\[\]\n]*)?\]"
)
_BANG_WORD_RE = re.compile(r"[^\s|<>]+")
_LINK_COLON_RE = re.compile(r"""(?<=[A-Za-z0-9_.+-]):(?=[\w/?!#@"'])""")
_SCHEME_CHARS = frozenset(string.ascii_letters + string.digits + "_.+-")


def _bang_wraps(
    text: str, sentinels: str
) -> tuple[dict[int, int], dict[int, str]]:
    """What to do with each `!` run directly before a sentinel in `text`.

    Returns the wraps, start -> end of a range to put inside `[[span(`
    `)]]`, and the kept runs, which cannot be written safely: index of the
    run's last `!` -> excerpt for the warning. A link that holds `,`, `[`,
    `]`, `"`, a backtick, a masked span or an emphasis token cannot be a
    macro argument; it and the later runs of its word are kept."""
    masked = _BANG_MASK_RE.sub(lambda m: "\x00" * len(m[0]), text)
    run_re = re.compile(f"(?<!!)!+(?=[{sentinels}])")
    unwritable_re = re.compile(f'[,\\[\\]"`\x00{sentinels}]')
    wraps: dict[int, int] = {}
    kept: dict[int, str] = {}
    for word in _BANG_WORD_RE.finditer(masked):
        base = word.start()
        excerpt = None  # set by the first kept run of the word
        for run in run_re.finditer(masked, word.start(), word.end()):
            start, end = run.span()
            if excerpt is None:
                colon = _LINK_COLON_RE.search(masked, base, start)
                if colon:
                    link = colon.start()
                    while (
                        link > 0 and masked[link - 1] in _SCHEME_CHARS
                    ):
                        link -= 1
                    while link > 0 and masked[link - 1] == "!":
                        link -= 1
                    if unwritable_re.search(masked, link, start):
                        excerpt = _excerpt(
                            "".join(
                                ch
                                for ch in text[link:end]
                                if ch not in sentinels
                            )
                        )
                    else:
                        start = link
            if excerpt is None:
                wraps[start] = end
            else:
                kept[end - 1] = excerpt
            base = end
    return wraps, kept


def _resolve_emphasis(
    text: str, sentinels: str
) -> tuple[str, list[str], list[str]]:
    """Replace the emphasis sentinels in `text` by their tokens.

    A pair is written with quotes (two for italic, three for bold) unless
    a literal `'` touches one of its tokens: the first or last character
    of its content, the character before the opener or the one after the
    closer. A neighbouring sentinel is another converter-written token, not
    a quote. Then it is written `//` / `**` if that is safe. Measured on
    Trac 1.6, the creole form is wrong for italic when the content holds
    `://` (the URL takes the closing `//`), when `:` or `/` is right before
    the opener, when `/` is the first or last content character or right
    after the closer, or when the last word holds `:` and a character after
    it (`ticket:12`: Trac's short link takes the closing `//`); and for bold when `*` touches either token or is the
    first or last content character. Such a pair keeps its quotes, and the
    second item returned says so: one excerpt of the span's content per
    pair. A sentinel with no partner is written as its quotes.

    A `!` directly before any sentinel is put in `[[span(` `)]]`
    (`_bang_wraps`, #335), which also ends a link before it. The third item
    returned is one excerpt per run that could not be wrapped; such a run
    beside a pair's token makes the creole form unsafe too."""
    if not any(ch in text for ch in sentinels):
        return text, [], []
    wraps, kept = _bang_wraps(text, sentinels)
    wrap_lasts = {end - 1 for end in wraps.values()}
    opens = {sentinels[0]: 0, sentinels[2]: 1}
    closes = {sentinels[1]: 0, sentinels[3]: 1}
    stack: list[tuple[int, int]] = []  # (kind, index of the opener)
    pairs: list[tuple[int, int, int]] = []
    for i, ch in enumerate(text):
        if ch in opens:
            stack.append((opens[ch], i))
        elif ch in closes:
            kind = closes[ch]
            for depth in range(len(stack) - 1, -1, -1):
                if stack[depth][0] == kind:
                    pairs.append((stack[depth][1], i, kind))
                    del stack[depth:]
                    break
    quotes = ("''", "'''")
    creole = ("//", "**")
    replacement: dict[int, str] = {}
    for i, ch in enumerate(text):
        if ch in opens:
            replacement[i] = quotes[opens[ch]]
        elif ch in closes:
            replacement[i] = quotes[closes[ch]]
    hazards: list[str] = []
    for o, c, kind in pairs:
        before = text[o - 1] if o > 0 else ""
        after = text[c + 1] if c + 1 < len(text) else ""
        first, last = text[o + 1], text[c - 1]
        if "'" not in (before, after, first, last):
            continue
        content = "".join(
            ch for ch in text[o + 1 : c] if ch not in sentinels
        )
        # A `!` left unwrapped beside either token is Trac's escape.
        tail = c - 1
        while tail > o and text[tail] in sentinels:
            tail -= 1
        bang = tail in kept or o - 1 in kept
        if kind == 0:
            unsafe = (
                bang
                or "://" in content
                or content[-1:] == ":"
                or (
                    tail not in wrap_lasts
                    and _ends_in_link_shape(content)
                )
                or before in (":", "/")
                or first == "/"
                or last == "/"
                or after == "/"
            )
        else:
            unsafe = bang or "*" in (before, after, first, last)
        if unsafe:
            hazards.append(_excerpt(content))
            continue
        replacement[o] = replacement[c] = creole[kind]
    out = "".join(
        (_SPAN_OPEN if i in wraps else "")
        + replacement.get(i, ch)
        + (_SPAN_CLOSE if i in wrap_lasts else "")
        for i, ch in enumerate(text)
    )
    if any(ch in out for ch in sentinels):
        raise ValueError(
            "markdown_to_tracwiki: an emphasis sentinel survived to "
            "converter output -- the resolve pass has a bug; failing "
            "loudly instead of emitting corrupted content (ticket #300)"
        )
    return out, hazards, list(kept.values())


class TracWikiRenderer(mistune.BaseRenderer):
    """Renderer that converts Markdown AST to TracWiki syntax."""

    NAME = "tracwiki"

    def __init__(
        self,
        heading_anchors: bool = False,
        placeholders: Stash | None = None,
        sentinels: str = _DEFAULT_SENTINELS,
    ):
        """Initialize renderer with state tracking for table rendering.

        Args:
            heading_anchors: When True, emit an explicit ``#slug`` anchor on
                each heading so Markdown-source cross-references resolve after
                conversion.  Default is False: plain ``= Heading =`` syntax,
                because Trac auto-generates heading anchors and explicit slugs
                like ``#4-non-goals`` cause ``#4`` to be misread as a ticket
                reference.
            placeholders: The sentinel table built by `_stash_bracket_syntax`
                for the document being rendered, if any. `heading()` needs it
                to resolve a `\\x01WK<tag>n\\x01` sentinel (code span, `[[...]]`,
                or single-bracket link body) back to real text before
                slugifying -- the global restore pass that undoes stashing
                for everything else only runs once, after the whole document
                has been rendered, which is too late for a slug computed
                mid-render (ticket #45 regression guard).
        """
        super().__init__()
        # Emphasis open/close and strong open/close (ticket #300).
        self._sentinels = sentinels
        # Warnings the renderer raises while writing (a dropped link title,
        # an image value that cannot be written), in order of appearance
        # (ticket #300).
        self.notes: "list[str]" = []
        self._heading_anchors = heading_anchors
        self._placeholders = (
            placeholders if placeholders is not None else Stash()
        )
        # Track column alignments for current table
        self._table_alignments: list[str | None] = []
        # Last character emitted by the immediately preceding sibling,
        # updated by render_token() after every call. Lets linebreak()
        # tell whether "[[BR]]" would land directly against a non-space
        # character (ticket #29).
        self._last_char = "\n"
        # True while a list item's blockquote child renders (ticket #145):
        # `block_quote()` then emits Trac citation lines, `> `-prefixed, at
        # every nesting level, instead of the two-space-indented form.
        self._citation = False
        # How many `link` tokens' children are being rendered (maintained by
        # `render_token`): a numeric bracket shape inside a link label is
        # written without the `!` escape (#249).
        self._link_depth = 0
        # (name, opener) of each code fence `block_code` wrote as a plain
        # `#!text` block because Trac does not highlight the language, in
        # order of appearance, with repeats (ticket #240). The name is as
        # typed, so it may still hold placeholder sentinels.
        self.downgraded_fences: list[tuple[str, str]] = []
        # How many `block_code` calls this renderer has made, so a refusal
        # can say which code block of the document it is (ticket #293).
        self._code_blocks = 0
        # Same for `block_math` (ticket #316).
        self._math_blocks = 0
        # What `block_html` and `inline_html` did with each HTML comment,
        # in order of appearance, with repeats (ticket #294): "written" (a
        # `{{{#!comment}}}` block), "inline" (dropped), "dropped" (a block
        # whose body would break the `{{{#!comment}}}`) and "unterminated"
        # (no `-->`: the comment runs to the end of its block).
        self.html_comment_events: list[str] = []

    def render_tokens(self, tokens: Any, state: Any) -> str:
        """Render sibling tokens, a run of text tokens as one (ticket #257).

        mistune splits one stretch of prose into several `text` tokens
        wherever its inline scanner stopped: at an escaped character
        (``r12\\_x`` arrives as ``r12``, ``_``, ``x``; ``x\\{1}`` as ``x``,
        ``{``, ``1}``) and at a bare ``_`` or ``[``. `text()` escapes what
        Trac would read in its input, but Trac reads the joined output, so a
        shape split across tokens was either missed (``x{1}``, a report
        link) or escaped on a piece that is no match in the whole
        (``!r12_x``, where Trac shows the ``!``). Each run of consecutive
        ``{"type": "text"}`` siblings is merged into one token (their
        ``raw`` concatenated) here, on the finished AST, so `text()` sees
        the whole run. Done at render time and not in a mistune hook so it
        holds for every mistune release the project allows. The tokens are
        copied, not changed: the AST is also walked by
        `find_list_item_splits`. A run is not extended where joining two pieces
        would create a character reference (``\\&amp; x`` is ``&``,
        ``amp; x``, which joined read as the reference ``&amp;`` that the
        backslash kept literal), decided with `_CHAR_REF_RE`. A run also
        continues across an inline HTML comment, which renders as nothing,
        so Trac sees the same joined text; the comment is still rendered,
        after the merged text.
        """
        out: list[dict[str, Any]] = []
        # Dropped inline comments seen since the last text token; they sit
        # after the merged text when emitted, which changes nothing since
        # they render as "".
        held: list[dict[str, Any]] = []
        for token in tokens:
            if self._is_dropped_comment(token) and out:
                if out[-1].get("type") == "text":
                    held.append(token)
                    continue
            if (
                out
                and token.get("type") == "text"
                and out[-1].get("type") == "text"
                and "raw" in token
                and "raw" in out[-1]
                and not _joins_into_char_ref(
                    out[-1]["raw"], token["raw"]
                )
            ):
                out[-1] = {
                    **out[-1],
                    "raw": out[-1]["raw"] + token["raw"],
                }
                continue
            out.extend(held)
            held = []
            out.append(token)
        out.extend(held)
        return "".join(self.render_token(token, state) for token in out)

    @staticmethod
    def _is_dropped_comment(token: Any) -> bool:
        """True for an `inline_html` token that `inline_html` renders as
        nothing (an HTML comment, ticket #294)."""
        return token.get("type") == "inline_html" and str(
            token.get("raw", "")
        ).startswith("<!--")

    def text(self, text: str) -> str:
        """Render plain text.

        Defensively `!`-prefixes bare CamelCase-shaped prose words (Trac's
        own WikiCamelCase auto-link pattern, e.g. WiFi, LoRa) so Trac's
        renderer treats them as literal text instead of attempting a
        broken missing-page link. Markdown has no CamelCase-auto-link
        concept, so any such word reaching this method was never meant as
        a link (ticket #27).

        Literal `[[...]]` syntax typed in the Markdown source never
        reaches this method -- it is
        stashed as sentinel placeholders by `_stash_bracket_syntax` before
        mistune even starts parsing (ticket #19), so a macro/page name
        that happens to be CamelCase-shaped is never escaped inside its
        brackets.

        Two link forms DO still reach this method as literal text, and
        both are located and skipped inline via `_ESCAPE_SKIP_RE`
        (ticket #44):

        - a bare absolute URL, which can't be pre-stashed the way
          `[[...]]` is without risking a real Markdown link's own
          `(url)` destination (`_URL_IN_TEXT_RE`);
        - a bare, unbracketed TracLink/InterTrac reference such as
          `auto_pm:wiki:Rules/trac/RenderVerify`, which carries no
          bracket syntax at all to pre-stash (`_BARE_TRACLINK_RE`).
        The single-bracket TracWiki/InterTrac link form is handled
        earlier, by pre-stashing (`_SINGLE_BRACKET_LINK_RE`) rather than
        here -- mistune splits an unresolved "[...]" into separate
        text() calls (the "[" on its own), so this method never sees
        that span whole.

        Entity and numeric character references (``&amp;``, ``&#x20;``)
        are decoded first, as CommonMark does in text; code spans and
        code blocks never reach this method, so theirs stay as typed
        (ticket #239). A reference is decoded only when the result is
        Trac-safe (`_is_trac_safe`): one that would decode to markup
        (``&#35;``, ``&#124;``) or to a control or line break stays as
        typed. A token that began with a reference at the start of a
        line has its leading spaces stripped after decoding, since two
        would make Trac render a blockquote and HTML collapses them
        there anyway. Decoding comes before the CamelCase escape, so a
        reference that spells a CamelCase word still gets its ``!``.

        Trac's inline toggles (`_TRAC_TOGGLE_RE`: ``''``, ``'''``, ``**``,
        ``//``, ``__``, ``~~``, ``,,``, ``^``) are escaped the same way, after
        the CamelCase pass and outside the same URL and TracLink spans, since
        Markdown prose has none of them as syntax (ticket #294). Not inside a
        link's label (`_link_depth`): Trac formats nothing there, so the
        token already shows as typed and a ``!`` would show too.

        A changeset or log shape (``r12``, `_REVISION_SHORT_RE`) and a report
        shape (``{1}``, `_REPORT_SHORT_RE`) get the same escape, under the
        same two skips, since Trac links them anywhere in prose (ticket
        #257). They are matched on a whole run of text, not on a mistune
        fragment: `render_tokens` merges adjacent text tokens first.
        """
        typed = text
        text = _decode_char_refs(text)
        if typed.startswith("&") and self._last_char == "\n":
            text = text.lstrip(" ")

        def escape(segment: str) -> str:
            segment = _CAMELCASE_RE.sub(
                lambda m: f"!{m.group(0)}", segment
            )
            # Inside a link's label Trac formats nothing: a token shows as
            # typed already, and a `!` there would show too (ticket #294).
            if self._link_depth:
                return segment
            segment = _TRAC_TOGGLE_RE.sub(
                lambda m: f"!{m.group(0)}", segment
            )
            # A `!` typed in Markdown is a literal character, not an
            # escape: `x!r12` gives `x!!r12` (ticket #257).
            segment = _REVISION_SHORT_RE.sub(
                lambda m: f"!{m.group(0)}", segment
            )
            return _REPORT_SHORT_RE.sub(
                lambda m: f"!{m.group(0)}", segment
            )

        # Bracket shapes first, over the whole run: a shape to be escaped is
        # written as its prefix and the shape exactly, with no other escape
        # inside it (Trac does not process markup in an escaped bracket
        # token), and a URL or TracLink inside it does not cut it.
        shapes = self._bracket_shapes(text)
        starts = [sh[0] for sh in shapes]
        items: list[tuple[int, int, str]] = [
            (lo, hi, prefix + text[lo:hi]) for lo, hi, prefix in shapes
        ]
        for m in _ESCAPE_SKIP_RE.finditer(text):
            j = bisect.bisect_right(starts, m.start())
            if j and shapes[j - 1][1] > m.start():
                continue
            if j < len(shapes) and shapes[j][0] < m.end():
                continue
            items.append((m.start(), m.end(), m.group(0)))
        items.sort()
        out: list[str] = []
        last = 0
        for lo, hi, written in items:
            out.append(escape(text[last:lo]))
            out.append(written)
            last = hi
        out.append(escape(text[last:]))
        return "".join(out)

    def _bracket_shapes(self, text: str) -> list[tuple[int, int, str]]:
        """The bracket shapes of the merged run `text` that are written
        with an escape, as `(start, end, prefix)` in order (ticket #258,
        route 2: a backslash-escaped bracket, `x\\[1]`, which mistune's
        escape rule emits as text so neither bracket rule sees it). Each
        shape is classified (`_bracket_prefix_kind`) on everything before
        it, the run's start counting as a token boundary. The escape is the
        renderers' (`_bracket_escape`); a shape after a `taken` scheme run
        is left as it is and is not listed, and none is listed inside a
        link's label, where a shape is written bare and `link()` quotes the
        label, since Trac ends an unquoted label at the first `]`
        (`_bracket_link`, ticket #265). A shape the bracket
        rules took is a non-text token and never arrives here, so none is
        escaped twice."""
        if self._link_depth or "[" not in text:
            return []
        shapes: list[tuple[int, int, str]] = []
        close = newline = -1
        p = text.find("[")
        while p != -1:
            # Shapes end at a `]` before the next newline: skip the
            # opener otherwise, so a line of `['a' ` costs one find, not
            # one rescan per opener (as in `_closes_before_newline`).
            if newline < p + 1:
                newline = text.find("\n", p + 1)
                newline = len(text) if newline == -1 else newline
            if close < p + 2:
                close = text.find("]", p + 2)
                close = len(text) if close == -1 else close
            m = None
            if close < newline:
                m = _NUMERIC_BRACKET_LINK_RE.match(text, p)
                if m is None:
                    m = _QUOTED_BRACKET_LINK_RE.match(text, p)
            if m is None:
                p = text.find("[", p + 1)
                continue
            kind = _bracket_prefix_kind(text, p)
            if kind != "taken":
                shapes.append((p, m.end(), self._bracket_escape(kind)))
            p = text.find("[", m.end())
        return shapes

    def strikethrough(self, text: str) -> str:
        """Render ``~~text~~`` as Trac's strike-out toggle (ticket #294).
        GFM and LLM Markdown use it constantly, and `html_to_markdown`
        writes ``<del>`` as ``~~``; before the plugin was enabled the pair
        reached `text()` as literal prose and Trac struck it through by
        accident. Children render as emphasis's do. A ``~~`` that pairs
        with nothing is still literal and gets the toggle escape."""
        return f"~~{text}~~"

    def emphasis(self, text: str) -> str:
        """Render italic text (single emphasis).

        The tokens are sentinels, resolved by `_resolve_emphasis` once the
        whole document is written and a literal quote next to one is
        visible (ticket #300)."""
        return f"{self._sentinels[0]}{text}{self._sentinels[1]}"

    def strong(self, text: str) -> str:
        """Render bold text (double emphasis); see `emphasis`."""
        return f"{self._sentinels[2]}{text}{self._sentinels[3]}"

    def _quote_forms(self, text: str) -> str:
        """`text` with every emphasis sentinel as its quote token (``''``,
        ``'''``): for the places that read the output for quotes (a link
        label, a heading's slug), which saw those tokens before #300."""
        return text.translate(
            {
                ord(self._sentinels[0]): "''",
                ord(self._sentinels[1]): "''",
                ord(self._sentinels[2]): "'''",
                ord(self._sentinels[3]): "'''",
            }
        )

    def _bracket_escape(self, kind: str) -> str:
        """The escape written before a bracket shape: `[[span()]]!` for a
        shape directly after a bare `scheme:` (`bare_colon`, where a plain
        `!` shows and Trac's shref cannot take the bracket; ticket #258),
        else `!`. Inside a link's label none: Trac formats nothing there, so
        a `!` shows (`[http://e.com see x!['a'] y]` shows `see x!['a'`, and
        a macro cannot sit there either), and the bare shape links nothing. The
        shape is bare AND its label is quoted by `link()` (`_bracket_link`):
        Trac ends an unquoted label at the first `]` (ticket #265)."""
        if self._link_depth:
            return ""
        if kind == "bare_colon":
            return _SPAN_ESCAPE
        return "!"

    def quoted_bracket(self, text: str, kind: str = "plain") -> str:
        """Render a quoted-target bracket link shape found in prose
        (`_parse_quoted_bracket`, ticket #241) with Trac's `!` escape, so
        Trac shows ``x['KEY']`` as text instead of a wiki link; bare inside
        a link's label (`_bracket_escape`). A `!` typed in Markdown is a
        literal character, so it is not an escape already: ``Wow!['a']``
        gives ``Wow!!['a']``. `kind` is the shape's class from
        `_bracket_prefix_kind` (`bare_colon` is written `[[span()]]!`).
        Character references in the span are decoded, as `text()` does
        (`_decode_char_refs`), and the escape is written only if the
        decoded text is still a shape (`_decoded_shape`)."""
        return self._decoded_shape(text, kind, _QUOTED_BRACKET_LINK_RE)

    def numeric_bracket(self, text: str, kind: str = "plain") -> str:
        """Render a numeric changeset or log bracket shape found in prose
        (`_parse_numeric_bracket`, ticket #249) with Trac's `!` escape, so
        Trac shows ``x[0]`` as text instead of a changeset link; bare
        inside a link's label, where `link()` also quotes the label
        (`_bracket_escape`, `_bracket_link`). See `quoted_bracket` for
        `kind` and the decoding."""
        return self._decoded_shape(text, kind, _NUMERIC_BRACKET_LINK_RE)

    def _decoded_shape(
        self, text: str, kind: str, shape_re: re.Pattern[str]
    ) -> str:
        """`text` with its character references decoded, behind the escape
        for `kind` only if what is left still matches `shape_re` whole:
        `d["say &quot;hi&quot;"]` decodes to `d["say "hi""]`, which is no
        shape, and a `!` before it would show (#258 review)."""
        text = _decode_char_refs(text)
        if not shape_re.fullmatch(text):
            return text
        return f"{self._bracket_escape(kind)}{text}"

    def quoted_bracket_open(
        self, text: str, kind: str = "plain"
    ) -> str:
        """Render the `[` of a quoted bracket shape that mistune 3.4 left
        as text (`_bracket_rule`, ticket #263): the rule let mistune open a
        link there, and none formed, so the shape that follows is plain
        text in the AST and the opener alone carries the escape."""
        return f"{self._bracket_escape(kind)}{text}"

    def numeric_bracket_open(
        self, text: str, kind: str = "plain"
    ) -> str:
        """Render the `[` of a numeric bracket shape that mistune 3.4 left
        as text (`_bracket_rule`, ticket #263); see `quoted_bracket_open`."""
        return f"{self._bracket_escape(kind)}{text}"

    def codespan(self, text: str) -> str:
        """Render inline code (`code_span_markup`, ticket #300).

        The text may still hold stashed placeholders: the stash hides a
        span's body, and what the writer needs to see is the restored
        text. The finished markup goes back out as a placeholder of its
        own, so a later text pass (CamelCase unescape in `link`, bracket
        quoting) never reads inside it, as in the base."""
        markup = code_span_markup(
            _restore_bracket_syntax(text, self._placeholders)
        )
        return self._placeholders.add(markup)

    def inline_math(self, text: str) -> str:
        """Render inline math from a flavour's math rule (#216).

        Trac on this host has no math processor, so a formula is a code
        span, or `{{{ }}}` when it holds a backtick (a code span cannot).
        """
        return inline_math_markup(text)

    def block_math(self, text: str) -> str:
        """Render display math from a flavour's math rule (#216).

        `{{{#!latex}}}`: no math processor is installed, and Trac accepts
        `latex` as a highlighting language, so the formula shows as source.

        A body whose `{{{` / `}}}` lines do not balance is refused with a
        `ValueError`, as in `block_code` (#316): a stray `}}}` would close
        the block early and an unclosed `{{{` would swallow the page.
        """
        self._math_blocks += 1
        problem = _fence_body_depth_problem(
            _restore_bracket_syntax(text, self._placeholders)
        )
        if problem is not None:
            raise _depth_refusal(
                f"display math block {self._math_blocks}",
                problem,
                block="math block",
                rest="the formula",
                container="the formula",
                ticket=316,
            )
        return f"{{{{{{#!latex\n{text}\n}}}}}}\n\n"

    def linebreak(self) -> str:
        """Render line break.

        Trac's wiki-link grammar treats a colon-valued token immediately
        followed by "[[BR]]" (no space) as a candidate `wikiname:target`
        TracLink, greedily consuming the "[[BR]]" into the failed
        link-target parse instead of recognizing it as a macro -- it
        renders as the literal string "[[BR]]" rather than a line break.
        Inserting a leading space when the preceding character isn't
        already whitespace avoids the collision (ticket #29).
        """
        if self._last_char and not self._last_char.isspace():
            return " [[BR]]\n"
        return "[[BR]]\n"

    def softbreak(self) -> str:
        """Render soft break."""
        return "\n"

    def blank_line(self) -> str:
        """Render blank line."""
        return ""

    def heading(self, text: str, level: int, **attrs) -> str:
        """Render heading.

        TracWiki heading syntax uses leading = markers (trailing = optional).
        We produce the canonical form with trailing markers AND an explicit
        anchor (``#slug``) so Markdown-source cross-references like
        ``[text](#some-heading)`` resolve after conversion. Trac's default
        heading id (whitespace + punctuation stripped, case preserved) does
        NOT match the Markdown slug rule (lowercase + whitespace→dash);
        emitting an explicit anchor makes the Markdown slug authoritative.

            = H1 = #h1
            == H2 == #h2

        If the heading text slugifies to empty (e.g. punctuation-only),
        the explicit anchor is omitted and Trac's default id applies.

        When ``self._heading_anchors`` is False (set via ``--heading-anchors
        off`` on the CLI), the slug computation is skipped entirely and plain
        ``= Heading =`` syntax is emitted — useful when the caller does not
        need Markdown cross-reference compatibility.
        """
        marker = "=" * level
        # --heading-anchors off: skip slug computation, emit plain heading.
        if not self._heading_anchors:
            return f"{marker} {text} {marker}\n"
        # Resolve any stash sentinel (code span, [[...]], single-bracket
        # link) still in `text` at this point -- the global restore pass
        # for everything else runs once, after the whole document is
        # rendered, too late for a slug computed here mid-render.
        # The `[[span()]]` marker the converter wrote before a bracket shape
        # (`_bracket_escape`) is not heading text. Dropped before the
        # restore pass, so a `[[span()]]` typed in the Markdown (a
        # sentinel by now) keeps its word in the slug.
        slug = _heading_slug(
            _restore_bracket_syntax(
                self._quote_forms(text.replace(_SPAN_MARKER, "")),
                self._placeholders,
            )
        )
        if slug:
            return f"{marker} {text} {marker} #{slug}\n"
        return f"{marker} {text} {marker}\n"

    def _render_text_run(
        self, children: list[dict[str, Any]], state: Any
    ) -> str:
        """Render a list item's run of plain blocks (ticket #143).

        Concatenates the children exactly as ``render_tokens`` does, except
        at a paragraph-to-paragraph boundary: the blank line between them
        would end the Trac list (Trac ends a list at any blank line), so the
        earlier paragraph's last line ends ``" [[BR]][[BR]]"`` and the next
        paragraph follows on the next line. The leading space is always
        there: ``Done![[BR]]`` is Trac's ``!`` escape of the first macro,
        and ``wiki:Foo[[BR]]`` reads as one link target (#29). Any other
        neighbour of a paragraph (blockquote, heading)
        keeps today's blank line, and so does a paragraph with a line of
        passed-through TracWiki (``_item_block_separator``, review F1).
        """
        pieces: list[str] = []
        prev_paragraph = False
        for child in children:
            if child.get("type") == "blank_line":
                continue  # renders as "" and must not split two paragraphs
            rendered = self.render_tokens([child], state)
            # A `{{{#!comment}}}` block (#294) starts only at the start of a
            # line; a tight item's text ends with no newline, so the block
            # would land on that text's line and render as visible text.
            if (
                rendered.startswith("{{{#!comment")
                and pieces
                and not pieces[-1].endswith("\n")
            ):
                rendered = "\n" + rendered
            is_paragraph = _is_paragraph_token(child)
            if (
                is_paragraph
                and prev_paragraph
                and pieces
                and _item_block_separator(
                    "para", "para", False, pieces[-1], rendered
                )
                == "br"
            ):
                pieces[-1] = pieces[-1].rstrip() + " [[BR]][[BR]]\n"
            pieces.append(rendered)
            prev_paragraph = is_paragraph and bool(rendered.strip())
        return "".join(pieces)

    def _render_after_run(
        self, kind: str, run: list[dict[str, Any]], state: Any
    ) -> tuple[str, str]:
        """Render one non-quote run of a list item that follows the item's
        own text, and name its kind for `_item_block_separator`: a ``text``
        run that starts with a paragraph is ``para`` (ticket #143). The
        rendering is the TracWiki before the global bracket restore, which is
        what the separator's predicates see. One method for the writer and
        for `find_list_item_splits` (#176), so the two cannot disagree."""
        rendered = self._render_text_run(run, state).strip("\n")
        if rendered:
            first = next(
                (c for c in run if c.get("type") != "blank_line"), {}
            )
            if kind == "text" and _is_paragraph_token(first):
                kind = "para"
        return kind, rendered

    def paragraph(self, text: str) -> str:
        """Render paragraph."""
        return f"{text}\n\n"

    def block_text(self, text: str) -> str:
        """Render block text."""
        return text

    def block_code(self, code: str, info: str | None = None) -> str:
        """Render code block.

        TracWiki syntax:
        {{{#!language
        code
        }}}

        Language identifiers are mapped from Markdown to TracWiki equivalents
        (e.g., 'bash' -> 'sh'). A language Trac does not highlight is
        written as `{{{#!text lang=NAME`, never as a processor Trac lacks
        (error box) or owns (div, span, comment, default); see
        `common.fence_processor` (ticket #240).

        A {{{ }}} block nested inside another arrives here as one
        `block_code` call whose `code` still contains the inner block's
        delimiters as literal text -- Trac renders the outer block
        verbatim, so those delimiters are content, not a construct of
        their own (ticket #72), and are emitted back unchanged. A helper
        used to rewrite a quoted backtick fence found in that literal
        text into a `{{{ }}}` block (ticket #51); removed rather than
        kept, since by ticket #88 it had become a pure source of
        corruption -- rewriting fences the author quoted on purpose, that
        were never a real nested block at all.

        Refuses (`ValueError`) a body whose `{{{` / `}}}` lines do not
        balance by Trac's own block-depth rule: a stray `}}}` would close
        the block early and the rest of the fence would render as wiki
        markup, and an unclosed `{{{` opener would swallow the rest of the
        page into the block, both with no warning (ticket #293). Balanced
        nesting stays legitimate (tickets #72, #88).

        Ends with a blank line (two trailing newlines), like `paragraph()`
        and `table()`, so a sibling block immediately following in the
        Markdown source stays separated after conversion rather than
        running together with this one on the next read (ticket #53). Any
        caller that needs this block's own trailing whitespace collapsed
        -- `list_item()`, `block_quote()` -- already `rstrip("\\n")`s its
        children's combined text before using it, so the extra newline
        here never leaks into their output.
        """
        if info and info.strip() == _LEGACY_EXPORT_FENCE_INFO:
            raise ValueError(
                "markdown_to_tracwiki: a "
                f"{_LEGACY_EXPORT_FENCE_INFO} fence is the round-trip "
                "protocol of the TracWiki -> Markdown converter removed in "
                "#214, so this Markdown was exported from Trac before #210; "
                "edit the page as TracWiki instead (wiki_get, or "
                "`trac-mcp wiki-pull PAGE FILE --format tracwiki`)."
            )
        code = code.rstrip("\n")
        self._code_blocks += 1
        # Decide on the text Trac will see: the body still holds the
        # sentinels of any code span or `[[...]]` in it, which can hide a
        # `}}}` (or a `{{{`). Only the check and the message use this; the
        # emitted body is restored by the final pass as before.
        problem = _fence_body_depth_problem(
            _restore_bracket_syntax(code, self._placeholders)
        )
        if problem is not None:
            fence = f"code block {self._code_blocks}"
            if info and info.split():
                shown = _restore_bracket_syntax(
                    info.strip(), self._placeholders
                )
                fence += f" (```{shown})"
            raise _depth_refusal(
                fence,
                problem,
                block="code block",
                rest="the fence",
                container="the fence",
                ticket=293,
            )
        if info and info.split():
            # Map Markdown language to TracWiki processor directive, or
            # to a plain `#!text lang=NAME` block when Trac has none
            # (ticket #240)
            opener, downgraded = fence_processor(info)
            if downgraded is not None:
                self.downgraded_fences.append((downgraded, opener))
            return f"{{{{{{{opener}\n{code}\n}}}}}}\n\n"
        else:
            return f"{{{{{{\n{code}\n}}}}}}\n\n"

    def block_quote(self, text: str) -> str:
        """Render blockquote.

        TracWiki uses two-space indent for quotes.

        Ends with a blank line for the same reason `block_code()` does
        (ticket #53) -- `text.rstrip("\\n")` before quoting means an
        extra trailing newline from a nested child never leaks into the
        quoted lines here.
        """
        lines = text.rstrip("\n").split("\n")
        if self._citation:
            # Ticket #145: a list item's quote is Trac's citation syntax,
            # which keeps it inside the <li>. An empty line is a bare ">"
            # (no trailing space); a nested quote nests the markers
            # ("> > x"), since ">   x" reads back as a plain paragraph.
            quoted = "\n".join(
                f"> {line}" if line else ">" for line in lines
            )
        else:
            quoted = "\n".join(f"  {line}" for line in lines)
        return f"{quoted}\n\n"

    def _render_item_quote(
        self, children: list[dict[str, Any]], state: Any
    ) -> str:
        """Render a list item's blockquote child as citation lines (#145).

        The quote's content is a document of its own, so a list in it
        restarts at depth 0 (``> `` plus the list's own `` * l1``), however
        deep the item is; the list state is put back afterwards.
        """
        old_depth = getattr(state, "list_depth", -1)
        old_citation = self._citation
        state.list_depth = -1
        self._citation = True
        try:
            return self.render_tokens(children, state)
        finally:
            self._citation = old_citation
            state.list_depth = old_depth

    def block_html(self, html: str) -> str:
        """Render block HTML (pass through), except HTML comments.

        A block that starts (after leading whitespace) with ``<!--`` is one
        or more comments, each written as a ``{{{#!comment}}}`` block, which
        Trac renders as nothing; Trac escapes the ``<`` of a comment passed
        through, so the author's note was published as visible text (ticket
        #294). ``#!htmlcomment`` is not used: Trac refuses a body holding
        ``--`` and shows an error on the page, where ``#!comment`` hides it.
        Text after the last ``-->`` in the block passes through as before.

        A body whose ``{{{`` / ``}}}`` lines do not balance
        (`_fence_body_depth_problem`, ticket #293) would end the block early,
        so that comment is dropped instead; each outcome is recorded in
        ``html_comment_events``. A comment with no ``-->`` runs to the end of
        its block (CommonMark), and is written as one, or dropped, the same.
        """
        rest = html.lstrip()
        if not rest.startswith("<!--"):
            return html + "\n"
        blocks: list[str] = []
        # An index, not a shrinking slice: a line of thousands of comments
        # would copy the rest of the block once per comment.
        pos, size = 0, len(rest)
        while rest.startswith("<!--", pos):
            end = rest.find("-->", pos + 2)
            unterminated = end == -1
            if unterminated:
                body, pos = rest[pos + 4 :], size
            else:
                body, pos = rest[pos + 4 : end], end + 3
                while pos < size and rest[pos] in " \t":
                    pos += 1
            block = self._comment_block(body)
            if block:
                blocks.append(block)
            if unterminated:
                self.html_comment_events.append("unterminated")
        tail = self._drop_comments(rest[pos:])
        tail = tail.rstrip() + "\n\n" if tail.strip() else ""
        if not blocks:
            return tail
        # Text on the closing line follows the last block on the next line,
        # not after a blank line: inside a list item a blank line would end
        # the list (measured on Trac 1.6), a plain line continues the item.
        return "\n\n".join(blocks) + ("\n" if tail else "\n\n") + tail

    def _drop_comments(self, text: str) -> str:
        """``text`` without its complete ``<!-- ... -->`` comments, each
        recorded as an inline drop, like `inline_html` (ticket #294). One
        with no ``-->`` stays as text; found by ``find``, so a run of
        openers with no closer is not rescanned."""
        out: list[str] = []
        pos = 0
        while True:
            start = text.find("<!--", pos)
            if start == -1:
                break
            end = text.find("-->", start + 2)
            if end == -1:
                break
            out.append(text[pos:start])
            self.html_comment_events.append("inline")
            pos = end + 3
        out.append(text[pos:])
        return "".join(out)

    def _comment_block(self, body: str) -> str:
        """One HTML comment's body as a ``{{{#!comment}}}`` block (no
        trailing blank line), or ``""`` when its ``{{{`` / ``}}}`` lines do not balance (ticket #294).
        Decided on the restored body, as `block_code` does: a code span or
        ``[[...]]`` in it is still a sentinel here and can hide a ``}}}``."""
        body = body.strip(" \t")
        if body.startswith("\n"):
            body = body[1:]
        body = body.rstrip(" \t")
        if body.endswith("\n"):
            body = body[:-1]
        if _fence_body_depth_problem(
            _restore_bracket_syntax(body, self._placeholders)
        ):
            self.html_comment_events.append("dropped")
            return ""
        self.html_comment_events.append("written")
        if not body:
            return "{{{#!comment\n}}}"
        return f"{{{{{{#!comment\n{body}\n}}}}}}"

    def block_error(self, text: str) -> str:
        """Render block error."""
        return text

    def thematic_break(self) -> str:
        """Render horizontal rule.

        Ends with a blank line for the same reason `block_code()` does
        (ticket #53).
        """
        return "----\n\n"

    def list(self, text: str, ordered: bool, **attrs) -> str:
        """Render list.

        Emits a trailing blank line after the list's own content so it is
        always separated from whatever block follows. This matters when a
        paragraph sits tight against the list in the Markdown source (no
        blank line between them): CommonMark then treats that paragraph as
        a lazy continuation of the *last list item* rather than a sibling
        block, so it never passes through `paragraph()` (which supplies
        its own trailing blank line) -- without this, the separator that
        should terminate that absorbed paragraph gets consumed as the
        separator that terminated the list instead, silently merging it
        into whatever real paragraph comes next (ticket #52). Safe for
        nested lists too: `render_token`'s list-item branch already strips
        all surrounding newlines from each rendered run (a nested list, or
        a continuation paragraph after one) before joining the runs, so
        the extra blank line added here never leaks into a parent item.
        """
        return text + "\n"

    def list_item(self, text: str) -> str:
        """Render list item.

        TracWiki uses space prefix:
        Unordered: ' * item'
        Ordered: ' 1. item'
        Nested: ' * * nested'

        The nesting is handled by tracking depth in the render_token override.
        """
        # Clean up extra newlines from nested content
        text = text.rstrip("\n")
        return text + "\n"

    def link(self, text: str, url: str, title=None) -> str:
        """Render link.

        Markdown: [text](url)
        TracWiki: [url text] for external URLs
                  [url text] for already-resolved TracLinks (wiki:, ticket:, ...)
                  [wiki:page text] for internal wiki pages

        Trac ends an unquoted label at the first ``]`` and reads a label
        that is one quoted string as the quotes' content, so such a label
        is written quoted (`_bracket_link`, ticket #265).

        Refuses non-URL-shaped "links" (e.g., sentinels like ``auto-pm:``)
        so state-marker syntax such as ``[auto-pm: state NEEDS_CODE]``
        is kept as typed instead of getting mangled into a broken
        TracWiki link.
        """
        if title:
            self._note_dropped_link_title(title)

        # The fallback form is prose: its label keeps every prose escape
        # (`render_tokens` did not raise `_link_depth` for it).
        if not _link_is_bracket(url):
            return f"[{text}]({url})"

        # A link's label is opaque to Trac's WikiFormatting -- undo any
        # CamelCase "!"-escaping text() applied before it knew this text
        # was headed into a link rather than plain prose (ticket #27).
        text = _unescape_camelcase(text)

        # Trac formats nothing in a label: its emphasis stays quote tokens
        # (`_trac_unquotes` and `_bracket_link` read them, ticket #300).
        text = self._quote_forms(text)

        # The label is final only with its stashed code spans, macros and
        # links put back: a `]` or `"` inside one decides the quoting
        # (`_bracket_link`), so it must be visible here (ticket #265).
        text = _restore_bracket_syntax(text, self._placeholders)

        # Only a TracLink scheme url can take the short `[target]` form
        # (`<wiki:Page>` autolinks arrive with text == url).
        traclink = SCHEME_RE.match(url)
        if (
            traclink
            and traclink.group("scheme").lower() in TRACLINK_SCHEMES
            and not url.startswith(
                ("http://", "https://", "ftp://", "mailto:")
            )
        ):
            return (
                f"[{url}]" if text == url else _bracket_link(url, text)
            )

        if (
            url.startswith(
                ("http://", "https://", "ftp://", "mailto:", "#", "//")
            )
            or traclink
        ):
            return _bracket_link(url, text)

        # Internal wiki links - add wiki: prefix
        return _bracket_link(f"wiki:{url}", text)

    def _note_dropped_link_title(self, title: str) -> None:
        self.notes.append(
            f'Link title "{title}" dropped: a Trac bracket link has no '
            "title."
        )

    def image(
        self,
        text: str,
        url: str,
        title: str | None = None,
        link: str | None = None,
    ) -> str:
        """Render image.

        Markdown: ![alt](url "title")
        TracWiki: [[Image(url, link=target, alt=alt, title=title)]]

        `text` is the image's alt as plain text (`render_token` passes
        `_plain_text` of its children, not their TracWiki), `link` an
        already mapped `link=` value (`_image_link_target`). A value the
        macro cannot take (`_macro_value`) is left out with a note; a
        src it cannot take keeps the old `[[Image(url)]]` (ticket #300).
        """
        src = _macro_value(url)
        if src is None:
            self.notes.append(
                f'Image "{url}" cannot be written as an Image macro '
                "argument; written as it was before, which Trac may not "
                "read."
            )
            return f"[[Image({url})]]"
        parts = [src]
        if link:
            parts.append(f"link={link}")
        for name, value in (("alt", text), ("title", title)):
            # A line break in the value shows the macro as literal text
            # (measured); a space renders the same title.
            value = " ".join(value.split()) if value else value
            if not value:
                continue
            written = _macro_value(value)
            if written is None:
                self.notes.append(
                    f'Image {name} "{value}" dropped: the Image macro '
                    "cannot hold it (it has `]]`, or both quote "
                    "characters)."
                )
                continue
            parts.append(f"{name}={written}")
        return f"[[Image({', '.join(parts)})]]"

    def _plain_text(self, tokens: "list[dict[str, Any]]") -> str:
        """The plain text of inline tokens, as CommonMark takes an image's
        alt: no markup, character references decoded, a line break a
        space."""
        out: list[str] = []
        for token in tokens:
            kind = token.get("type")
            if kind in ("softbreak", "linebreak"):
                out.append(" ")
            elif kind == "text":
                out.append(_decode_char_refs(str(token.get("raw", ""))))
            elif kind == "inline_html":
                continue
            elif "children" in token:
                out.append(self._plain_text(token["children"]))
            else:
                out.append(str(token.get("raw", "")))
        return " ".join(
            _restore_bracket_syntax(
                "".join(out), self._placeholders
            ).split()
        )

    def _linked_image(self, token: dict[str, Any]) -> str | None:
        """A link whose only child is an image, as the Image macro's own
        `link=`; None for any other link, and for one `link()` would not
        write as a bracket link or whose image src has no form (those
        render as before). A target `_image_link_target` cannot write
        leaves the image with no link, with a note (ticket #300)."""
        children = token.get("children") or []
        if len(children) != 1 or children[0].get("type") != "image":
            return None
        attrs = token.get("attrs") or {}
        url = attrs.get("url", "")
        image = children[0]
        image_attrs = image.get("attrs") or {}
        if (
            not _link_is_bracket(url)
            or _macro_value(image_attrs.get("url", "")) is None
        ):
            return None
        if attrs.get("title"):
            self._note_dropped_link_title(attrs["title"])
        target = _image_link_target(url)
        if target is None:
            self.notes.append(
                f'Image link target "{url}" dropped: it cannot be written '
                "as an Image link= value (a comma, a quote, whitespace, "
                "or a #fragment or // target); the image is written "
                "without its link."
            )
        return self.image(
            self._plain_text(image.get("children") or []),
            image_attrs.get("url", ""),
            image_attrs.get("title"),
            target,
        )

    def newline(self) -> str:
        """Render newline."""
        return ""

    def inline_html(self, html: str) -> str:
        """Render inline HTML (pass through), except an HTML comment, which
        is dropped: TracWiki has no inline comment, and Trac would show the
        escaped ``<!-- ... -->`` as text (ticket #294)."""
        if html.startswith("<!--"):
            self.html_comment_events.append("inline")
            return ""
        return html

    # Table rendering methods for GFM tables
    def table(self, text: str) -> str:
        """Render complete table.

        TracWiki tables use ||cell|| syntax.
        Tables are block elements and should be separated from other content.
        """
        # Reset alignments after table is complete
        self._table_alignments = []
        # Table is a block element, add trailing newlines for paragraph separation
        return text.rstrip("\n") + "\n\n"

    def table_head(self, text: str) -> str:
        """Render table header section.

        Header cells are concatenated by mistune with || between them.
        We strip the trailing || from cells and wrap the whole row.
        """
        # Cells are concatenated with || between them (each cell adds trailing ||)
        # Remove the trailing || and wrap with || on both ends
        text = text.rstrip("|")
        return f"||{text}||\n"

    def table_body(self, text: str) -> str:
        """Render table body section."""
        return text

    def table_row(self, text: str) -> str:
        """Render table row.

        Body cells are concatenated by mistune with || between them.
        We strip the trailing || from cells and wrap the whole row.
        """
        # Cells are concatenated with || between them (each cell adds trailing ||)
        # Remove the trailing || and wrap with || on both ends
        text = text.rstrip("|")
        return f"||{text}||\n"

    def table_cell(
        self, text: str, align: str | None = None, head: bool = False
    ) -> str:
        """Render table cell.

        Args:
            text: Cell content
            align: Alignment ('left', 'center', 'right', or None)
            head: True if this is a header cell

        TracWiki alignment is determined by whitespace:
        - Left aligned: ||text || (text flush left, space right)
        - Right aligned: || text|| (space left, text flush right)
        - Centered: ||  text  || (two spaces both sides; one is none)

        TracWiki header cells use ||= Header =|| syntax.

        Note: Cells are concatenated by mistune. We add || after each cell,
        and table_row/table_head will strip the trailing || and wrap properly.
        """
        # For header cells, wrap with = markers and apply alignment
        if head:
            # Handle empty cells. A bare "" would concatenate directly
            # against the adjacent cell's leading "||", producing "||||" --
            # TracWiki's colspan-2 marker, not two separate cells -- and
            # shifting every following header left by one (ticket #20). A
            # single space keeps the cell genuinely empty without merging.
            if not text:
                cell_content = " "
            else:
                match align:
                    case "left":
                        cell_content = f"={text} ="
                    case "right":
                        cell_content = f"= {text}="
                    case "center":
                        cell_content = f"= {text} ="
                    case _:
                        # No alignment: minimal spacing
                        cell_content = f"={text}="
        else:
            # Apply TracWiki alignment via whitespace for body cells
            # (measured on Trac 1.6, ticket #300): `||x ||` left, `|| x||`
            # right, `||  x  ||` centre, `|| x ||` none, and `||=` opens a
            # header cell, so a body cell starting with `=` is never written
            # flush against its `||`. There is no left-aligned form that
            # does not start with `=`; Trac's td renders left anyway.
            starts_with_equals = text.startswith("=")
            match align:
                case "left":
                    # Left aligned: text flush left, space on right
                    cell_content = (
                        f" {text} "
                        if starts_with_equals
                        else f"{text} "
                    )
                case "right":
                    # Right aligned: space on left, text flush right
                    cell_content = f" {text}"
                case "center":
                    # Centred: two spaces on each side (one on each side
                    # is no alignment). An empty cell keeps the single
                    # space it had (ticket #20).
                    cell_content = f"  {text}  " if text else "  "
                case _:
                    # No alignment: just the text. Same "||||" colspan
                    # hazard as the header branch above applies to an
                    # empty body cell too, so fall back to a single space.
                    cell_content = (
                        f" {text} "
                        if starts_with_equals
                        else text or " "
                    )

        # Add || separator after cell (will be concatenated with next cell)
        return cell_content + "||"

    def render_token(self, token: dict[str, Any], state) -> str:
        """Override token rendering to handle list depth tracking and extract text/attrs.

        Every branch funnels through the ``result = ...`` / fallthrough
        pattern below rather than returning directly, so the single
        bookkeeping line after the ``match`` can update ``self._last_char``
        for whichever token was actually emitted -- children are rendered
        (and update the state themselves) before a branch's own wrapping
        text is appended, so this always reflects the true last character
        of this call's return value, not an intermediate child's (ticket
        #29).
        """
        # Get the token type
        token_type: str = token.get("type") or ""
        func = self._get_method(token_type)
        attrs = token.get("attrs")

        if token_type == "link":
            linked = self._linked_image(token)
            if linked is not None:
                self._last_char = linked[-1]
                return linked

        match token_type:
            # For lists, track ordered state and reset item counter
            case "list":
                ordered = (attrs or {}).get("ordered", False)
                depth = getattr(
                    state, "list_depth", -1
                )  # Start at -1 so first level is 0

                # Save current state
                old_ordered = getattr(state, "list_ordered", False)
                old_depth = depth
                old_item_num = getattr(state, "list_item_num", 0)

                # Set new state
                state.list_ordered = ordered  # pyright: ignore[reportAttributeAccessIssue]  # mistune BlockState dynamic attr
                state.list_depth = depth + 1  # pyright: ignore[reportAttributeAccessIssue]  # mistune BlockState dynamic attr
                # Ticket #150: number from the list's own start (mistune
                # sets `start` only when it is not 1). Trac renders
                # `<ol start="N">` from the FIRST item's number and counts
                # on from there whatever the later items say (measured on
                # /trac_test: ` 5.` / ` 7.` / ` 9.` and ` 3.` / ` 1.` both
                # count up from the first), so consecutive numbers from
                # `start` are what Trac shows.
                start = (attrs or {}).get("start", 1)
                state.list_item_num = start - 1  # pyright: ignore[reportAttributeAccessIssue]  # mistune BlockState dynamic attr

                # Render children
                if "children" in token:
                    text = self.render_tokens(token["children"], state)
                else:
                    text = ""

                # Restore state
                state.list_ordered = old_ordered  # pyright: ignore[reportAttributeAccessIssue]  # mistune BlockState dynamic attr
                state.list_depth = old_depth  # pyright: ignore[reportAttributeAccessIssue]  # mistune BlockState dynamic attr
                state.list_item_num = old_item_num  # pyright: ignore[reportAttributeAccessIssue]  # mistune BlockState dynamic attr

                # Call list renderer with text and ordered flag
                if attrs:
                    result = func(text, **attrs)
                else:
                    result = func(text, False)

            # For list items, we need to determine depth and type
            case "list_item":
                # Ticket #145 review (F2): an item's children are not in
                # the citation of a quote this item sits in. Only the
                # item's own quote runs are (`_render_item_quote`); a first-
                # child quote of a nested item keeps the pre-#145 form.
                outer_citation = self._citation
                self._citation = False

                # Track list depth from state
                depth = getattr(state, "list_depth", 0)

                # Check if parent list is ordered
                ordered = getattr(state, "list_ordered", False)

                # Increment and get item number
                item_num = getattr(state, "list_item_num", 0) + 1
                state.list_item_num = item_num  # pyright: ignore[reportAttributeAccessIssue]  # mistune BlockState dynamic attr

                # Determine marker
                if ordered:
                    marker = f"{item_num}."
                else:
                    marker = "*"

                # Render children - check if there's a nested list
                if "children" in token:
                    children = token["children"]
                    # Split the children into runs, in SOURCE order
                    # (`_item_runs`, shared with `find_list_item_splits`):
                    # a run of non-list blocks, or one nested list. Ticket
                    # #112: collecting "all non-lists, then all lists"
                    # moved a paragraph that follows a sub-list above it.
                    # Ticket #142: a GFM table child is its own run kind
                    # ("table"): `||` rows indented under an item end the
                    # list in Trac (measured on /trac_test), so it is
                    # rendered as a `{{{#!div}}}` block below.
                    # Ticket #144 (and the code-block half of #143): a
                    # fenced code child is its own run kind ("code"), for
                    # the same reason -- it goes under the item text at the
                    # continuation indent with no blank line before it, in
                    # a tight or a loose item alike (Trac strips the indent
                    # back off the body).
                    # Ticket #145: a blockquote child is its own run kind
                    # ("quote"), rendered as Trac citation lines. Not when
                    # it is the item's first non-blank child: no Trac form
                    # exists for a quote with no item text before it (` *`
                    # alone is not an item, ` * > q` renders a literal
                    # ">"), so it stays in the text run, as before. Nor
                    # when it is empty: nothing to cite.
                    runs = _item_runs(children)

                    # The item's own text is the run before the first list.
                    if runs and runs[0][0] == "text":
                        text = self._render_text_run(runs[0][1], state)
                        runs = runs[1:]
                    else:
                        text = ""

                    # Everything after it, in order. A nested list handles
                    # its own newlines; a later non-list run is a
                    # continuation paragraph that follows a sub-list.
                    # Ticket #143: a text run that starts with a paragraph
                    # is marked "para" so the combine step below can leave
                    # out the blank line after a code or table run.
                    # A quote run is rendered in the combine step below
                    # (#145), once its separator has said which form it
                    # takes; its entry carries the tokens, not the text.
                    after_runs: list[
                        tuple[str, str, list[dict[str, Any]]]
                    ] = []
                    for kind, run in runs:
                        if kind == "quote":
                            after_runs.append((kind, "", run))
                            continue
                        kind, rendered = self._render_after_run(
                            kind, run, state
                        )
                        if rendered:
                            after_runs.append((kind, rendered, run))
                else:
                    text = token.get("raw", "")
                    after_runs = []

                # Build TracWiki list item with proper depth
                # TracWiki uses indentation for nesting: 1 space for level 0, +2 spaces per level
                # Depth 0: " * item" (1 space + marker)
                # Depth 1: "   * item" (3 spaces + marker)
                # Depth 2: "     * item" (5 spaces + marker)
                indent = " " * (depth * 2 + 1)
                prefix = f"{indent}{marker}"

                text = text.rstrip("\n")
                # A `{{{#!comment}}}` block (an HTML comment, #294) starts
                # only at the start of a line: after the marker it renders
                # as visible text (measured on Trac 1.6). An item that opens
                # with one is an empty item, as in Markdown, with the block
                # on the next line.
                if text.lstrip().startswith("{{{#!comment"):
                    text = "\n" + text
                continuation_indent = " " * (len(prefix) + 1)
                # Ticket #178: where a TEXT continuation line goes. The item
                # text column (`len(prefix) + 1`) is marker column + 2 for a
                # bullet, within Trac's bound, but marker + 4 for an ordered
                # item numbered 10 or more (+ 5 from 100): Trac continues an
                # ordered item only up to marker + 3 (measured on /trac_test,
                # depth 0 and 1), and a text line past that ends the list. So
                # an ordered item's text lines are capped at marker + 3. Only
                # text: a code or table block joins at any indent (#144), and
                # a `>` citation line stays inside the item at marker + 4
                # (measured), so those keep the text column
                # (`continuation_indent`), except a #197 marker quote,
                # which goes at the item's marker column (`len(indent)`).
                # The cap holds only
                # while Trac still has the list open: a line after an EMPTY
                # line keeps `continuation_indent` (`_indent_text_lines`).
                # For a bullet the bound IS the text column, so the `min` is
                # a no-op there.
                text_indent = " " * min(
                    len(prefix) + 1,
                    trac_continuation_bound(
                        len(indent), ordered=ordered
                    ),
                )

                # A soft break inside the item (or a blank line between two
                # loose paragraphs) lands in `text` as a literal "\n": at
                # column zero it dedents the continuation out of the item
                # into its own paragraph on the way back through Trac's
                # renderer (ticket #75). Indent every line after the first
                # to line up under the item text -- Trac's list grammar
                # only requires "deeper than the marker", not an exact
                # column, but aligning under the text is what the source
                # itself does. A blank line stays blank rather than
                # picking up trailing whitespace.
                if "\n" in text:
                    lines = text.split("\n")
                    text = "\n".join(
                        [lines[0]]
                        + _indent_text_lines(
                            lines[1:],
                            text_indent,
                            continuation_indent,
                            list_open=True,
                        )
                    )

                # Combine the item text with what follows it, in source
                # order. A continuation paragraph after a sub-list goes
                # between the item's marker and the nested marker, with no
                # blank line (`_item_block_separator`'s "between", #176):
                # its first line closes the nested list and continues THIS
                # item.
                # Where that is refused it is set off by a blank line and
                # indented under the item text; Trac renders it as a
                # blockquote (a Trac limit, #112), but the order is the
                # author's.
                parts = [f"{prefix} {text}"]
                prev_kind = "para" if text.strip() else ""
                prev_text = text
                list_seen = False
                for kind, rendered, run in after_runs:
                    emitted_kind = kind
                    if kind == "list":
                        list_seen = True
                        parts.append(rendered)
                    elif kind == "quote":
                        # Ticket #145: citation lines at this item's
                        # continuation indent, directly under what came
                        # before; `_item_block_separator` says when Trac
                        # cannot take them, and the pre-#145 form stays.
                        # Rendered once, in the form chosen.
                        separator = _item_block_separator(
                            prev_kind, kind, list_seen, prev_text, ""
                        )
                        quote_indent = continuation_indent
                        if separator == "blank":
                            parts.append("")
                            rendered = self._render_text_run(
                                run, state
                            ).strip("\n")
                            emitted_kind = "plain_quote"
                        else:
                            rendered = self._render_item_quote(
                                run, state
                            ).strip("\n")
                            if separator == "marker":
                                # #197: directly after a nested list the
                                # `>` goes at this item's MARKER column, no
                                # blank line: that closes the nested
                                # list(s) and the citation stays in this
                                # item (measured). It is innermost again,
                                # so `list_seen` resets; what follows is as
                                # after any citation (a quote
                                # `"quote_gap"` at the continuation indent,
                                # text `"adjacent"`).
                                quote_indent = " " * len(indent)
                                list_seen = False
                            elif separator == "quote_gap":
                                parts.append(continuation_indent + ">")
                        parts.extend(
                            _indent_nonblank(
                                rendered.split("\n"), quote_indent
                            )
                        )
                    elif kind == "code":
                        # Ticket #144. Appended at THIS item's continuation
                        # indent, in source order. Directly after a nested
                        # list that is a Trac limit, parallel to #112's
                        # continuation paragraph: Trac attaches a block to
                        # the innermost open item (measured, F5), so here it
                        # lands on the nested item. After a "between"
                        # paragraph (#176) this item is innermost again
                        # (`list_seen` was reset), so the block joins it.
                        parts.extend(
                            _indent_nonblank(
                                rendered.split("\n"),
                                continuation_indent,
                            )
                        )
                    elif kind == "table":
                        # Wrapped in a `{{{#!div}}}` so Trac keeps the
                        # table inside the <li>, and appended with NO blank
                        # line before it: Trac ends a list at any blank
                        # line, so the loose-item separator used for
                        # continuation paragraphs would split the list.
                        parts.extend(
                            _indent_nonblank(
                                f"{{{{{{#!div\n{rendered}\n}}}}}}".split(
                                    "\n"
                                ),
                                continuation_indent,
                            )
                        )
                    else:
                        # Ticket #143: the blank line (or its absence)
                        # before a text run is `_item_block_separator`'s
                        # call, in one place for this and for the join
                        # inside a run.
                        separator = _item_block_separator(
                            prev_kind, kind, list_seen, "", rendered
                        )
                        if separator == "between":
                            # #176: no blank line. The FIRST line goes one
                            # column past this item's marker, which closes
                            # the nested list; this item is innermost again
                            # (measured C10, Q1, D1, N1), so every later
                            # line is a continuation line at the usual
                            # indent (measured C6: both paragraphs stay in
                            # the item), and what follows behaves as in an
                            # item with no nested list. The later lines go
                            # at `text_indent`, the text column (marker + 3
                            # for an ordered item numbered 10 or more, #178):
                            # a line at marker + 1 after a `[[BR]][[BR]]`
                            # break would leave the item.
                            first, *rest = rendered.split("\n")
                            parts.append(
                                " " * (len(indent) + 1) + first
                            )
                            parts.extend(
                                _indent_nonblank(rest, text_indent)
                            )
                            list_seen = False
                        else:
                            # The #178 cap only while no empty line has
                            # ended the list: not after this separator's
                            # own blank line, nor after one inside the run.
                            if separator != "adjacent":
                                parts.append("")
                            parts.extend(
                                _indent_text_lines(
                                    rendered.split("\n"),
                                    text_indent,
                                    continuation_indent,
                                    list_open=separator == "adjacent",
                                )
                            )
                    prev_kind = emitted_kind
                    prev_text = rendered
                result = "\n".join(parts) + "\n"
                self._citation = outer_citation

            # An image's alt is plain text, not its rendered children
            # (ticket #300).
            case "image":
                result = self.image(
                    self._plain_text(token.get("children") or []),
                    **(attrs or {}),
                )

            # Default rendering: extract text from raw, text, or children, pass attrs
            case _:
                if "raw" in token:
                    text = token["raw"]
                elif "text" in token:
                    # Used by table_cell tokens
                    text = token["text"]
                elif "children" in token:
                    if token_type == "link" and _link_is_bracket(
                        (attrs or {}).get("url", "")
                    ):
                        # The label of a Trac bracket link is where a
                        # bracket shape is written bare (`numeric_bracket`)
                        # and `link()` quotes the label when it holds a `]`
                        # (`_bracket_link`). The fallback form
                        # `[text](url)` is prose, so its label gets every
                        # prose escape and is not counted here.
                        self._link_depth += 1
                        try:
                            text = self.render_tokens(
                                token["children"], state
                            )
                        finally:
                            self._link_depth -= 1
                    else:
                        text = self.render_tokens(
                            token["children"], state
                        )
                else:
                    # No text content, just call with attrs
                    if attrs:
                        result = func(**attrs)
                    else:
                        result = func()
                    if result:
                        self._last_char = result[-1]
                    return result

                # Call function with text and attrs
                if attrs:
                    result = func(text, **attrs)
                else:
                    result = func(text)

        if result:
            self._last_char = result[-1]
        return result


# Markdown footnote syntax (ticket #63).  TracWiki has no footnote construct,
# and this is the one Markdown input the write leg cannot express -- see
# _reject_unrepresentable_footnotes for why it fails the call.
_FOOTNOTE_DEF_RE = re.compile(r"^\[\^([^\]\n]+)\]:", re.MULTILINE)
_FOOTNOTE_REF_RE = re.compile(r"\[\^([^\]\n]+)\](?!:)")


def _markdown_verbatim_mask(text: str) -> str:
    """Return ``text`` with code regions blanked to ``\\x01`` fillers.

    Exists because a check that runs before the converter's own stashing
    has to do its own shielding, or it fires on syntax the author quoted
    rather than wrote.  Newlines are preserved so the mask stays
    line-aligned and ``re.MULTILINE`` anchors still land correctly.

    Covers fenced blocks and inline code spans.  Indented code blocks need no
    handling here: a footnote *definition* is anchored to column 0, so an
    indented line cannot match it, and a bare reference inside one is
    harmless (measured -- it passes through untouched).
    """
    mask = list(text)
    in_fence = False
    fence_char = ""
    fence_len = 0
    pos = 0
    for line in text.split("\n"):
        stripped = line.lstrip()
        is_fence = False
        for ch in ("`", "~"):
            if stripped.startswith(ch * 3):
                run = len(stripped) - len(stripped.lstrip(ch))
                if not in_fence:
                    in_fence, fence_char, fence_len = True, ch, run
                    is_fence = True
                elif ch == fence_char and run >= fence_len:
                    in_fence = False
                    is_fence = True
                break
        if in_fence and not is_fence:
            for k in range(pos, pos + len(line)):
                mask[k] = "\x01"
        elif not in_fence and not is_fence:
            # Inline code spans on an ordinary line.
            i = 0
            while i < len(line):
                if line[i] == "`":
                    j = line.find("`", i + 1)
                    if j == -1:
                        break
                    for k in range(pos + i + 1, pos + j):
                        mask[k] = "\x01"
                    i = j + 1
                else:
                    i += 1
        pos += len(line) + 1
    return "".join(mask)


def _reject_unrepresentable_footnotes(markdown_text: str) -> None:
    """Fail the conversion on a Markdown footnote that would be destroyed.

    Operator decision on ticket #63, option (c).  Wrapping the construct
    verbatim does not work here: a footnote is not a block.  Its reference
    and its definition sit in *different places* in the document, so wrapping
    either half alone breaks the pairing and wrapping the whole document to
    catch both is disproportionate.

    Measured on ticket #63, and the reason the trigger is this narrow -- only
    the PAIR is destructive:

        Text[^1] + [^1]: note   ->  Text[wiki:note ^1]   definition DELETED,
                                                         reference replaced by
                                                         a fabricated wiki link
        Text[^1] alone          ->  unchanged
        [^1]: orphan alone      ->  unchanged

    Only the pair is rejected, so an author who happens to write a bracketed
    caret in prose is unaffected.  The escape hatch is real and costs one
    parameter: declare the source as TracWiki and nothing converts at all.
    """
    masked = _markdown_verbatim_mask(markdown_text)
    defined = {m.group(1) for m in _FOOTNOTE_DEF_RE.finditer(masked)}
    if not defined:
        return
    referenced = {m.group(1) for m in _FOOTNOTE_REF_RE.finditer(masked)}
    both = sorted(defined & referenced)
    if not both:
        return
    names = ", ".join(f"[^{n}]" for n in both)
    raise ValueError(
        "markdown_to_tracwiki: TracWiki has no footnote construct, and "
        f"converting would destroy these: {names}. The definition line is "
        "deleted outright and the reference becomes a link to a page named "
        "after the note text, with no warning -- so this fails the call "
        "instead (ticket #63). Either remove the footnote, or declare the "
        'source as TracWiki (format="tracwiki") so nothing converts.'
    )


def _render_markdown(
    markdown_text: str,
    *,
    heading_anchors: bool,
    flavor: str,
    downgraded_fences: list[tuple[str, str]] | None = None,
    html_comment_events: list[str] | None = None,
    emphasis_hazards: list[str] | None = None,
    bang_hazards: list[str] | None = None,
    notes: list[str] | None = None,
) -> str:
    """Convert Markdown that has already been through the flavour's
    pre-normalisers (`apply_flavor`).

    ``downgraded_fences``, when given, is extended with the
    ``(name, opener)`` of each code fence written as a plain ``#!text``
    block, with placeholders resolved (ticket #240).
    ``html_comment_events``, when given, is extended with what became of
    each HTML comment, in order: ``"written"``, ``"inline"``, ``"dropped"``
    or ``"unterminated"`` (ticket #294).
    ``emphasis_hazards``, when given, is extended with an excerpt of each
    emphasis span that touches a literal quote and could not be written in
    Trac's creole form either (`_resolve_emphasis`, ticket #300).
    ``bang_hazards``, when given, is extended with an excerpt of each
    ``!`` before an emphasis token that could not be wrapped
    (`_bang_wraps`, ticket #335).
    ``notes``, when given, is extended with the renderer's own warnings
    (`TracWikiRenderer.notes`, ticket #300)."""
    # Stash code spans / [[...]] / single-bracket link
    # spans before mistune ever sees a "`" or a "[" (see
    # _stash_bracket_syntax for why this can't happen inside text()).
    # Must run before the renderer is constructed -- heading() needs the
    # placeholder table to resolve a sentinel before slugifying.
    _reject_unrepresentable_footnotes(markdown_text)

    stashed_text, placeholders = _stash_for_flavor(
        markdown_text, flavor
    )

    # Create renderer and parser with table plugin enabled
    sentinels = _choose_sentinels(markdown_text, *placeholders)
    renderer = TracWikiRenderer(
        heading_anchors=heading_anchors,
        placeholders=placeholders,
        sentinels=sentinels,
    )
    markdown = mistune.create_markdown(
        renderer=renderer,
        plugins=[
            *_MISTUNE_PLUGINS,
            *flavor_plugins(flavor),
            _typed_tails(placeholders),
        ],
    )

    # Parse and render
    result: str = markdown(stashed_text)  # pyright: ignore[reportAssignmentType]
    if downgraded_fences is not None:
        downgraded_fences.extend(
            (
                _restore_bracket_syntax(name, placeholders),
                _restore_bracket_syntax(opener, placeholders),
            )
            for name, opener in renderer.downgraded_fences
        )

    if html_comment_events is not None:
        html_comment_events.extend(renderer.html_comment_events)
    if notes is not None:
        notes.extend(renderer.notes)

    result = _restore_bracket_syntax(result, placeholders)
    result, hazards, bangs = _resolve_emphasis(result, sentinels)
    if emphasis_hazards is not None:
        emphasis_hazards.extend(hazards)
    if bang_hazards is not None:
        bang_hazards.extend(bangs)

    # Clean up extra newlines (but preserve double newlines for paragraph separation)
    result = re.sub(r"\n{3,}", "\n\n", result)
    result = result.rstrip("\n")

    if "\x00" in result or f"\x01WK{placeholders.tag}" in result:
        raise ValueError(
            "markdown_to_tracwiki: unrestored placeholder sentinel "
            "survived to converter output -- a stash/restore pass "
            "has a bug; failing loudly instead of emitting corrupted "
            "content (see ticket #51)"
        )

    return result


def markdown_to_tracwiki(
    markdown_text: str,
    *,
    heading_anchors: bool = False,
    flavor: str = DEFAULT_FLAVOR,
) -> str:
    """
    Convert Markdown text to TracWiki format.

    Args:
        markdown_text: Markdown formatted text
        heading_anchors: When True, each heading includes an explicit
            ``#slug`` anchor for Markdown cross-reference compatibility.
            Default is False: Trac auto-generates anchors and explicit slugs
            can be misread as ticket references (e.g. ``#4-non-goals`` → #4).
        flavor: The Markdown flavour profile of the source
            (``converters.flavors.FLAVORS``). The default, ``commonmark``,
            changes nothing; ``chatgpt`` and ``gemini`` normalise pasted
            bot output first (Trac /trac_mcp_server #216). Raises
            ValueError for an unknown name.

    Returns:
        TracWiki formatted text
    """
    markdown_text, _ = apply_flavor(markdown_text, flavor)
    return _render_markdown(
        markdown_text, heading_anchors=heading_anchors, flavor=flavor
    )


_GEMINI_HINT = (
    'Line "Use code with caution." looks like text copied from a Gemini '
    'page; convert with flavor "gemini" (--flavor gemini) to rebuild its '
    "code blocks."
)


_HTML_TAG_OPEN_RE = re.compile(r"<[a-zA-Z]")


def _has_html_tag(text: str) -> bool:
    """Whether ``re.search(r"<[a-zA-Z][^>]*>", text)`` matches, in linear
    time (ticket #289): it restarted at every `<a` and read to the end of
    the text when no `>` followed. It needs a `>` after the opener's
    letter, so the first `<letter` is enough: with no `>` after it, no
    later opener has one either."""
    opener = _HTML_TAG_OPEN_RE.search(text)
    return opener is not None and text.find(">", opener.end()) != -1


# What `convert_with_warnings` says about each kind of HTML comment event
# `block_html` / `inline_html` record (ticket #294); `{n}` is replaced with how
# many of that kind there were. Plain `str.replace`, not `str.format`, because
# the texts hold literal braces.
_HTML_COMMENT_WARNINGS = {
    "written": (
        "{n} HTML comment block(s) written as hidden "
        "{{{#!comment}}} blocks."
    ),
    "inline": (
        "{n} inline HTML comment(s) dropped (TracWiki has no inline "
        "comment)."
    ),
    "dropped": (
        "{n} HTML comment block(s) dropped: the body has a `}}}` / "
        "`{{{` line that would break a {{{#!comment}}} block."
    ),
    "unterminated": (
        "An unterminated HTML comment (`<!--` with no `-->`) hides "
        "everything after it, to the end of its block (the document, or "
        "the list item or quote it is in)."
    ),
}


def convert_with_warnings(
    markdown_text: str,
    *,
    heading_anchors: bool = False,
    flavor: str = DEFAULT_FLAVOR,
) -> ConversionResult:
    """
    Convert Markdown to TracWiki and detect unsupported features.

    Args:
        markdown_text: Markdown formatted text
        heading_anchors: Forwarded to :func:`markdown_to_tracwiki`.  When
            True, headings include an explicit ``#slug`` anchor for
            Markdown cross-reference compatibility.  Default is False.
        flavor: Forwarded to :func:`markdown_to_tracwiki`. The flavour's
            own notes (what its pre-normalisers rebuilt) come first in
            ``warnings``; under the default, text copied from a Gemini page
            gets a hint to use ``gemini``, and is never switched
            automatically.

    Returns:
        ConversionResult with TracWiki text and any warnings
    """
    markdown_text, warnings = apply_flavor(markdown_text, flavor)

    # Tables are now fully supported via mistune table plugin

    # Check for HTML tags
    if _has_html_tag(markdown_text):
        warnings.append(
            "HTML tags detected - these may not render correctly in TracWiki."
        )

    # Check for TOC macros
    if re.search(r"\[TOC\]|\[\[TOC\]\]", markdown_text, re.IGNORECASE):
        warnings.append(
            "TOC macro detected - use [[PageOutline]] in TracWiki instead."
        )

    # Ticket #216: that shape is corrupted silently by the default (a
    # `# comment` becomes a heading, `__name__` becomes bold).
    if flavor == DEFAULT_FLAVOR and has_gemini_code_marker(
        markdown_text
    ):
        warnings.append(_GEMINI_HINT)

    # Convert the markdown
    downgraded_fences: list[tuple[str, str]] = []
    html_comment_events: list[str] = []
    emphasis_hazards: list[str] = []
    bang_hazards: list[str] = []
    notes: list[str] = []
    tracwiki = _render_markdown(
        markdown_text,
        heading_anchors=heading_anchors,
        flavor=flavor,
        downgraded_fences=downgraded_fences,
        html_comment_events=html_comment_events,
        emphasis_hazards=emphasis_hazards,
        bang_hazards=bang_hazards,
        notes=notes,
    )

    # Ticket #240: one warning per distinct name, in order of appearance,
    # naming the opener that was written.
    seen: set[str] = set()
    for name, opener in downgraded_fences:
        if name in seen:
            continue
        seen.add(name)
        warnings.append(
            f"Code fence language '{name}' is not a language Trac "
            f"highlights; written as a plain code block "
            f"({{{{{{{opener}}}}}}})."
        )

    # Ticket #294: one warning per kind of event, in order of first
    # appearance, counting every one of that kind.
    for kind in dict.fromkeys(html_comment_events):
        warnings.append(
            _HTML_COMMENT_WARNINGS[kind].replace(
                "{n}", str(html_comment_events.count(kind))
            )
        )

    # Ticket #300: what the renderer dropped (a link title, an image value).
    warnings.extend(dict.fromkeys(notes))

    # Ticket #300: a span the creole form cannot save either.
    for excerpt in dict.fromkeys(emphasis_hazards):
        warnings.append(
            f'Emphasis around "{excerpt}" touches a literal quote and '
            "Trac may read a different toggle: the creole form (// or **) "
            "is not safe here (a URL, a slash, a star or a ':' next to "
            "it, a '!' after a link that [[span(!)]] cannot follow, or a "
            "link-shaped last word like 'ticket:12'), so the quote form "
            "is kept. Check how it renders."
        )

    # Ticket #335: a `!` that stays before an emphasis token.
    for excerpt in dict.fromkeys(bang_hazards):
        warnings.append(
            f'Emphasis next to "{excerpt}": Trac reads the `!` as an '
            "escape of the emphasis token, and the usual form "
            "([[span(!)]]) is not safe after this link. Put a space or a "
            "word between them, or check how it renders."
        )

    return ConversionResult(
        text=tracwiki,
        source_format="markdown",
        target_format="tracwiki",
        converted=True,
        warnings=warnings,
        normalised_source=(
            markdown_text if flavor != DEFAULT_FLAVOR else None
        ),
    )


# -- Ticket #125: a list item that continues after its nested list.

# Human label for the block that follows a nested list, keyed by mistune
# token type. Any type not named here is reported as its token type.
_SPLIT_BLOCK_LABELS = {
    "paragraph": "paragraph",
    "block_text": "paragraph",
    "block_code": "code block",
    "block_quote": "blockquote",
    "table": "table",
    "thematic_break": "horizontal rule",
    "heading": "heading",
    "block_html": "HTML block",
}

_SPLIT_ITEM_MAX_CHARS = 60


def _token_text(token: dict[str, Any]) -> str:
    """Plain text of a mistune AST token; line breaks become newlines."""
    if token.get("type") in ("softbreak", "linebreak"):
        return "\n"
    if "raw" in token:
        return str(token["raw"])
    return "".join(_token_text(c) for c in token.get("children", []))


def find_list_item_splits(
    markdown_text: str, *, flavor: str = DEFAULT_FLAVOR
) -> list[dict]:
    """List items whose content continues after a nested list (#125).

    Trac cannot continue a list item below a blank line once a nested list
    has started: it ends the list, renders the following block outside it (a
    paragraph as a blockquote, a fenced block as a `<pre>`), and starts a new
    list for the next item. Since #112 the converter keeps an item's children
    in source order, so this shape converts faithfully and then renders
    split, with nothing to tell the author.

    Two forms keep the item whole. A paragraph run directly after the
    nested list (#176) is started by the writer at a column between the
    item's marker and the nested marker, with no blank line
    (`_item_block_separator`'s ``"between"``). A blockquote run directly
    after it (#197) has its ``>`` lines at the item's marker column with no
    blank line (``"marker"``), which closes the nested list. Neither is a
    finding, and the walk resets as the writer's does: the item is innermost
    again, so a block after it is the same as in an item with no nested
    list. The runs are `_item_runs`, the writer's own grouping, and the
    decision is the writer's too: a text run, and the nested list a quote
    follows, are rendered by the same renderer method
    (`_render_after_run`) and put through the same
    `_item_block_separator` call. A quote the writer refuses (the nested
    list's text holds a blank line or ends with a citation line) is a
    finding. A text run the writer refuses (a
    passthrough line, a blank line of its own, a first line that starts a
    block in the TracWiki, not in the Markdown) is still a finding, and so
    is any other block (code, table) directly after a nested list.

    Parses the same way `markdown_to_tracwiki` does (mistune's AST with
    the same `_MISTUNE_PLUGINS`, over the text after `_stash_bracket_syntax`), so
    the detector and the converter agree on what is a list and what is
    inside a fenced block. Nested items count too.

    Returns one dict per offending item, in document order, stopping at
    the first offending block within an item:
    ``{"item": <first line of the item's leading text, restored and
    truncated to 60 chars>, "block": <label>, "depth": <0 for a
    top-level item, 1 for an item of a nested list, ...>}``.

    ``markdown_text`` is the text that was converted, so for a flavour it
    is the output of `apply_flavor`, not the raw paste (#216); ``flavor``
    only adds that flavour's parser rules, as the converter has them.
    """
    stashed, placeholders = _stash_for_flavor(markdown_text, flavor)
    parse = mistune.create_markdown(
        renderer=None,
        plugins=[
            *_MISTUNE_PLUGINS,
            *flavor_plugins(flavor),
            _typed_tails(placeholders),
        ],
    )
    # renderer=None makes mistune return its AST: a list of token dicts.
    tokens = cast("list[dict[str, Any]]", parse(stashed))
    findings: list[dict] = []
    # Renders a run as the writer would (#176); the placeholders stay
    # stashed, as they are when the writer's separator reads the text.
    renderer = TracWikiRenderer(placeholders=placeholders)
    render_state = mistune.BlockState()

    def walk(nodes: list[dict[str, Any]], depth: int) -> None:
        for node in nodes:
            kind = node.get("type")
            children = node.get("children", [])
            if kind == "list_item":
                seen_list = False
                list_text = ""
                for run_kind, whole_run in _item_runs(children):
                    run = [
                        c
                        for c in whole_run
                        if c.get("type") != "blank_line"
                    ]
                    if not run:
                        continue
                    child_type = str(run[0].get("type"))
                    if run_kind == "list":
                        seen_list = True
                        # The writer's text for this run, which its
                        # separator reads for a quote after it (#197). Out
                        # of depth context: the two refusals read only
                        # whether it holds a blank line and what its last
                        # line is.
                        renderer._last_char = "\n"
                        _, list_text = renderer._render_after_run(
                            run_kind, whole_run, render_state
                        )
                    elif seen_list:
                        if (
                            run_kind == "quote"
                            and _item_block_separator(
                                "list", "quote", True, list_text, ""
                            )
                            == "marker"
                        ):
                            # #197: the writer puts a quote directly after
                            # a nested list at the marker column, which
                            # keeps it in the item and closes the list.
                            seen_list = False
                            continue
                        if run_kind == "text":
                            renderer._last_char = "\n"
                            kind_after, rendered = (
                                renderer._render_after_run(
                                    run_kind, whole_run, render_state
                                )
                            )
                            if (
                                rendered
                                and _item_block_separator(
                                    "list",
                                    kind_after,
                                    True,
                                    "",
                                    rendered,
                                )
                                == "between"
                            ):
                                seen_list = False
                                continue
                        lead = next(
                            (
                                c
                                for c in children
                                if c.get("type") != "blank_line"
                            ),
                            {},
                        )
                        text = (
                            ""
                            if lead.get("type") == "list"
                            else _restore_bracket_syntax(
                                _token_text(lead), placeholders
                            )
                        )
                        findings.append(
                            {
                                "item": text.split("\n")[0][
                                    :_SPLIT_ITEM_MAX_CHARS
                                ],
                                "block": _SPLIT_BLOCK_LABELS.get(
                                    child_type, child_type
                                ),
                                "depth": depth,
                            }
                        )
                        break
            walk(children, depth + 1 if kind == "list" else depth)

    walk(tokens, -1)
    return findings


def describe_list_item_split(split: dict) -> str:
    """One-sentence message for a `find_list_item_splits` entry."""
    block = split["block"]
    article = "an" if block[:1].lower() in "aeiou" else "a"
    subject = (
        f'List item "{split["item"]}"'
        if split["item"]
        else "A list item that starts with a nested list"
    )
    # Trac renders a paragraph left outside a list as a blockquote; the
    # other blocks have no such aside.
    aside = ", as a blockquote" if block == "paragraph" else ""
    return (
        f"{subject} continues with {article} {block} "
        "after its nested list. Trac cannot continue a list item there: "
        f"it ends the list and renders the {block} outside it{aside}; "
        "any later items start a new list. "
        f"Move the {block} out of the list in the source, or accept "
        "the split."
    )
