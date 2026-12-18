"""Trac-rendered HTML -> Markdown (Trac #209, phase 1 of #206).

``trac_html_to_markdown`` turns the HTML Trac renders for a wiki page,
ticket description or comment into Markdown. It is a subclass of
markdownify's ``MarkdownConverter`` that overrides only what is
Trac-specific; everything else is markdownify's own mapping. It is the
only TracWiki -> Markdown path: `wiki_file_pull`, `trac-mcp wiki-pull`
and `trac-convert` call it (#210), and the regex read leg it replaced
was deleted in #214.

The rules come from #208's measurements of 2,542 real documents:

* A code block is ``div.wiki-code``, which wraps ``div.code > pre``,
  ``table.code`` (``lineno=``/``marks=``) and ``div.diff``. Trac's HTML
  does not say which language it was, so each block is paired with the
  ``{{{#!lang`` opener of the TracWiki *source* (``source=``). A paired
  block emits the source body, not the HTML text: ``table.code``
  interleaves line numbers with the code and ``div.diff`` has lost its
  ``+``/``-`` columns. The ``lineno`` start and the ``marks`` rows are
  read from the rendered ``table.code`` and fenced as
  ``{.LANG linenums="true" linenostart="N" hl_lines="..."}`` (#331).
* Anything the converter does not cover passes through as HTML with a
  warning that names it (an allowlist of tags, classes and attributes),
  so no content is lost silently.
"""

from __future__ import annotations

import copy
import re
import string
import textwrap
from typing import Any, cast

from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString
from markdownify import ATX, BACKSLASH

from ._markdownify_typing import (
    MarkdownifyBase,
    abstract_inline_conversion,
    chomp,
)
from .common import ConversionResult, tracwiki_to_markdown_lang
from .link_targets import LinkTargets

__all__ = ["trac_html_to_markdown"]

# =============================================================================
# The TracWiki source: which {{{ }}} blocks make a code block
# =============================================================================
#
# Trac's WikiParser reads a processor name as [\w+-][\w+/-]*, so
# `{{{#!/bin/sh` opens a plain block and keeps the line as content.

_OPEN_RE = re.compile(
    r"^\s*\{\{\{\s*(?:#!([\w+-][\w+/-]*)(\s.*)?|#!.*)?$"
)
_PROC_LINE_RE = re.compile(r"^\s*#!([\w+-][\w+/-]*)(\s.*)?$")
# `lang=NAME` among a `#!text` opener's arguments: the language a Markdown
# fence had that Trac does not highlight (ticket #240).
_TEXT_LANG_RE = re.compile(r"(?:^|\s)lang=(\S+)")
_CLOSE_RE = re.compile(r"^\s*\}\}\}\s*$")

#: Processors whose body is parsed as wiki markup: a block nested in one
#: is a block of its own.
_WIKI_PROCESSORS = frozenset({"div", "span", "table", "tr", "td", "th"})


def _valid_hl_lines(raw: object) -> str:
    """``raw`` if it is space-separated plain digits, else ``""``."""
    if isinstance(raw, str) and re.fullmatch(
        r"[0-9]{1,9}( [0-9]{1,9})*", raw
    ):
        return raw
    return ""


def _line_numbering(block: Tag) -> tuple[int | None, list[int], int]:
    """The ``lineno`` start and ``marks`` rows of a ``div.wiki-code``.

    Read from the rendered ``table.code`` (a ``div.diff`` table is not
    one): the start is the first body row's ``th`` number, and the marks
    are the 1-based positions of the ``hilite`` rows, relative to the
    block, then the number of rows. ``(None, [], 0)`` for a block that is
    not numbered.
    """
    table = block.select_one("table.code")
    if table is None:
        return None, [], 0
    rows = table.select("tbody > tr")
    if not rows:
        return None, [], 0
    th = rows[0].find("th")
    digits = th.get_text().strip() if th is not None else ""
    if not re.fullmatch(r"[0-9]{1,9}", digits):
        return None, [], 0
    marks = [
        i for i, row in enumerate(rows, 1) if "hilite" in _classes(row)
    ]
    return int(digits), marks, len(rows)


#: Processors that never produce ``div.wiki-code``.
_NO_CODE_PROCESSORS = _WIKI_PROCESSORS | {
    "comment",
    "html",
    "htmlcomment",
    "default",
    "Workflow",
}


def _fence_language(block: dict) -> str:
    """The processor name a Markdown fence should carry: for a ``#!text``
    block with ``lang=NAME``, NAME (ticket #240), else the processor."""
    if block["name"] == "text":
        lang = _TEXT_LANG_RE.search(block["args"])
        if lang:
            return lang.group(1)
    return block["name"]


def _scan_code_blocks(source: str) -> list[tuple[str, str]]:
    """Return ``(processor, body)`` for each block that renders as code.

    In document order. A block nested in a wiki processor counts; a block
    nested in a plain or code block is content, and so is a plain block
    (``pre.wiki`` is not ``div.wiki-code``).
    """
    lines = source.splitlines()
    stack: list[dict] = []
    blocks: list[dict] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        literal = any(not b["wiki"] for b in stack)
        opener = _OPEN_RE.match(line)
        if opener:
            name = opener.group(1)
            args = opener.group(2) or ""
            if name is None and i + 1 < len(lines) and not literal:
                proc = _PROC_LINE_RE.match(lines[i + 1])
                if proc:
                    name = proc.group(1)
                    args = proc.group(2) or ""
                    i += 1
            for b in stack:
                if not b["wiki"]:
                    b["body"].append(line)
            block = {
                "name": name or "",
                "args": args,
                "literal": literal,
                "wiki": name in _WIKI_PROCESSORS and not literal,
                "body": [],
            }
            stack.append(block)
            blocks.append(block)
        else:
            closing = _CLOSE_RE.match(line) and stack
            if closing:
                stack.pop()
            for b in stack:
                if not b["wiki"]:
                    b["body"].append(line)
        i += 1
    return [
        (_fence_language(b), textwrap.dedent("\n".join(b["body"])))
        for b in blocks
        if not b["literal"]
        and b["name"]
        and b["name"] not in _NO_CODE_PROCESSORS
    ]


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


#: The lines of a unified diff that Trac's ``div.diff`` does not show.
_DIFF_HEADER_RE = re.compile(r"^(?:---|\+\+\+|@@)")


def _code_agrees(el: Tag, body: str) -> bool:
    """Whether the source ``body`` is the text Trac rendered in ``el``.

    Whitespace does not count. A ``div.diff`` has lost the ``+``/``-``
    columns (and the header lines, which a renderer may leave out), so
    the body is compared with its leading column removed from each line.
    A ``table.code`` is compared on its ``td`` cells only, which is what
    ``_code_text`` returns.
    """
    want = _squash(_code_text(el))
    if el.select_one("div.diff") is None:
        return want == _squash(body)
    lines = body.split("\n")
    shown = [ln for ln in lines if not _DIFF_HEADER_RE.match(ln)]
    return want in {
        _squash("\n".join(ln[1:] for ln in kept))
        for kept in (lines, shown)
    }


def _code_text(el: Tag) -> str:
    """The text of a ``div.wiki-code`` as Trac rendered it.

    A ``table.code`` or ``div.diff`` keeps its code in ``td`` cells (the
    ``th`` cells are line numbers); the header row is not code.
    """
    if el.find("table") is None:
        return el.get_text()
    cells = [
        td.get_text()
        for td in el.find_all("td")
        if td.find_parent("thead") is None
    ]
    return "".join(c if c.endswith("\n") else c + "\n" for c in cells)


# =============================================================================
# What the converter covers
# =============================================================================

_TABLE_TAGS = frozenset(
    {
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "th",
        "td",
        "caption",
        "colgroup",
        "col",
    }
)
_COVERED_TAGS = _TABLE_TAGS | {
    "a",
    "b",
    "blockquote",
    "br",
    "code",
    "dd",
    "del",
    "div",
    "dl",
    "dt",
    "em",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "i",
    "img",
    "li",
    "ol",
    "p",
    "pre",
    "s",
    "small",
    "span",
    "strong",
    "sub",
    "sup",
    "u",
    "ul",
}
#: Container elements that are not inline: a pass-through puts blank
#: lines around their tags so the Markdown inside is still parsed.
_BLOCK_TAGS = frozenset(
    {
        "blockquote",
        "center",
        "dd",
        "div",
        "dl",
        "dt",
        "fieldset",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "li",
        "noscript",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "ul",
    }
)
#: The element names that start a CommonMark HTML block that a line can
#: open (types 1 and 6). Text after such a tag is raw HTML, not Markdown,
#: so a pass-through of one is wrapped in blank lines and never escaped,
#: the same as for ``_BLOCK_TAGS`` (kept apart: it also decides where a
#: text node starts a line).
_HTML_BLOCK_START_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "base",
        "basefont",
        "blockquote",
        "body",
        "caption",
        "center",
        "col",
        "colgroup",
        "dd",
        "details",
        "dialog",
        "dir",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "frame",
        "frameset",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "head",
        "header",
        "hr",
        "html",
        "iframe",
        "legend",
        "li",
        "link",
        "main",
        "menu",
        "menuitem",
        "nav",
        "noframes",
        "ol",
        "optgroup",
        "option",
        "p",
        "param",
        "pre",
        "script",
        "search",
        "section",
        "style",
        "summary",
        "table",
        "tbody",
        "td",
        "textarea",
        "tfoot",
        "th",
        "thead",
        "title",
        "tr",
        "track",
        "ul",
    }
)
#: Elements whose text keeps its newlines when HTML is read.
_PREFORMATTED_TAGS = frozenset(
    {"pre", "textarea", "listing", "xmp", "plaintext"}
)
#: The item tags of each list container: an uncovered one passes the
#: whole container through.
_ITEM_TAGS = {"ul": ["li"], "ol": ["li"], "dl": ["dt", "dd"]}
#: Parents in which a text node at the start sits at the start of a line.
_LINE_START_PARENTS = frozenset(
    {
        "[document]",
        "html",
        "body",
        "p",
        "li",
        "blockquote",
        "div",
        "dd",
        "dt",
        "section",
        "article",
    }
)
#: Inline parents that add no markup of their own: a text node at their
#: start sits where they sit.
_TRANSPARENT_INLINE = frozenset({"span", "small"})

_LETTERED_LISTS = frozenset(
    {"loweralpha", "upperalpha", "lowerroman", "upperroman"}
)
# None means any class is allowed on the tag.
_ALLOWED_CLASSES: dict[str, frozenset[str] | None] = {
    "a": None,  # status classes (closed ticket, ext-link, ...)
    "li": None,  # active / False in a TOC, entry
    "ol": _LETTERED_LISTS,
    "blockquote": frozenset({"citation"}),
    "pre": frozenset({"wiki"}),
    "dl": frozenset({"wiki", "compact"}),
    "span": frozenset(
        {
            "underline",
            "icon",
            "wikianchor",
            "numresults",
            "current",
            "next",
            "query_no_results",
            "trac-author",
            "trac-author-user",
        }
    ),
    "div": frozenset(
        {
            "wiki-toc",
            "wiki-toc-un",
            "titleindex",
            "tracini",
            "trac-subscriberlist",
            "trac-macrolist",
            "mimetypes",
        }
    ),
}
for _tag in _TABLE_TAGS:  # Trac's row/column/macro chrome
    _ALLOWED_CLASSES[_tag] = None
for _level in range(1, 7):
    _ALLOWED_CLASSES[f"h{_level}"] = frozenset(
        {"section", "report-result"}
    )

_ALLOWED_ATTRS: dict[str, frozenset[str]] = {
    "a": frozenset({"href", "title", "rel", "style", "name"}),
    "img": frozenset(
        {"src", "alt", "title", "crossorigin", "width", "height"}
    ),
    "ol": frozenset({"start"}),
    "pre": frozenset(
        {"data-trac-lang", "data-trac-linenums", "data-trac-hl-lines"}
    ),
    "td": frozenset({"colspan", "rowspan", "style", "align"}),
    "th": frozenset({"colspan", "rowspan", "style", "align"}),
}
_ALWAYS_ALLOWED_ATTRS = frozenset({"id", "class"})

#: Macro output translated through the lists and tables it contains, by
#: the selector that identifies it. One warning per macro.
_MACRO_OUTPUT = (
    ("div.titleindex", "TitleIndex"),
    ("div.tracini", "TracIni"),
    ("div.trac-subscriberlist", "SubscriberList"),
    ("div.trac-macrolist", "MacroList"),
    ("div.mimetypes", "KnownMimeTypes"),
    ("table.intertrac", "InterTrac"),
    ("table.interwiki", "InterWiki"),
    ("table.listing.tickets", "TicketQuery"),
    ("dl.compact", "TicketQuery"),
    ("h2.report-result", "TicketQuery"),
)
#: TicketQuery's paging and progress chrome: dropped.
_MACRO_CHROME = "div.paging, div.trac-groupprogress"

_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_PUNCTUATION = frozenset(string.punctuation)


def _classes(el: Tag) -> list[str]:
    value = el.get("class") or []
    return value.split() if isinstance(value, str) else list(value)


def _describe(el: Tag, bad_attrs=()) -> str:
    desc = el.name + "".join("." + c for c in _classes(el))
    if bad_attrs:
        desc += "[" + ",".join(sorted(bad_attrs)) + "]"
    return desc


def _text_align_only(style: str) -> bool:
    props = [
        d.split(":", 1)[0].strip().lower()
        for d in style.split(";")
        if d.strip()
    ]
    return bool(props) and all(p == "text-align" for p in props)


def _dest(url: str) -> str:
    """A link destination that cannot end the link early."""
    url = re.sub(r"[ <>]", lambda m: f"%{ord(m.group()):02X}", url)
    depth = 0
    for ch in url:
        depth += (ch == "(") - (ch == ")")
        if depth < 0:
            break
    if depth != 0:
        url = url.replace("(", "%28").replace(")", "%29")
    return url


_PRE_RE = re.compile(r"<pre\b.*?</pre>", re.S)
_BLANK_RUN_RE = re.compile(r"[ \t]*\n(?:[ \t]*\n)+[ \t]*")


def _without_blank_lines(markup: str) -> str:
    """``markup`` with no blank line in it (it would end an HTML block).

    Outside a ``pre`` a run of blank lines is one line break. A blank
    line inside a ``pre`` is kept as a line holding ``&#32;``, so the
    code text survives.
    """
    out = []
    pos = 0
    for pre in _PRE_RE.finditer(markup):
        out.append(_BLANK_RUN_RE.sub("\n", markup[pos : pre.start()]))
        out.append(
            "\n".join(
                f"{ln}&#32;" if not ln.strip(" \t") else ln
                for ln in pre.group().split("\n")
            )
        )
        pos = pre.end()
    out.append(_BLANK_RUN_RE.sub("\n", markup[pos:]))
    return "".join(out)


# Markdown text escaping ------------------------------------------------

_LINE_START_ESCAPES = (
    (re.compile(r"^(#{1,6})(?=\s|$)"), lambda m: "\\" + m.group(0)),
    (re.compile(r"^>"), lambda m: "\\>"),
    (re.compile(r"^[-+](?=\s|$)"), lambda m: "\\" + m.group(0)),
    (re.compile(r"^(?=[-=]+\s*$)."), lambda m: "\\" + m.group(0)),
    (
        re.compile(r"^(\d{1,9})([.)])(?=\s|$)"),
        lambda m: m.group(1) + "\\" + m.group(2),
    ),
)


def _escape_line_start(text: str, first_line: bool) -> str:
    lines = text.split("\n")
    for n, line in enumerate(lines):
        if n == 0 and not first_line:
            continue
        for pattern, repl in _LINE_START_ESCAPES:
            line, hits = pattern.subn(repl, line, count=1)
            if hits:
                break
        lines[n] = line
    return "\n".join(lines)


def _escape_text(text: str, serialised: bool = False) -> str:
    """Backslash-escape what could change the Markdown structure.

    ``serialised``: the text is a text node of HTML markup, which is
    written with ``<`` and ``&`` as entities. CommonMark decodes those,
    and a backslash before an entity would show it literally, so they
    are not escaped here.
    """
    if not text:
        return ""
    out = []
    for i, ch in enumerate(text):
        before = text[i - 1] if i else ""
        after = text[i + 1] if i + 1 < len(text) else ""
        if ch == "\\":
            bad = not after or after in _PUNCTUATION or after in "\r\n"
            out.append("\\\\" if bad else ch)
        elif ch in "*`":
            out.append("\\" + ch)
        elif ch == "_":
            inside = before.isalnum() and after.isalnum()
            out.append(ch if inside else "\\_")
        elif (
            ch == "<"
            and not serialised
            and re.match(r"[A-Za-z/!?]", after)
        ):
            out.append("\\<")
        elif (
            ch == "&"
            and not serialised
            and re.match(r"#?\w+;", text[i + 1 :])
        ):
            out.append("\\&")
        elif ch in "[]~":  # `~` because `del` is written `~~`
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _escape_closing_hashes(text: str) -> str:
    """Keep a heading's trailing ``#`` from being read as a closing sequence.

    CommonMark drops `` #`` at the end of an ATX heading, and
    Python-Markdown drops trailing ``#`` even without the space (``C#``).
    Escaping only the first ``#`` of a final run is not enough for it:
    measured on Python-Markdown 3.x, ``## C\\##`` renders "C#" while
    ``## C\\#\\#`` renders "C##". Every ``#`` of the run is written
    ``\\#``, which both parsers read as a literal ``#``.
    """
    # The run may already hold `\\#` (``_escape_line_start`` escapes a `#`
    # that starts a line, and a heading's soft break can put one last):
    # it is a token of its own, and a `#` after an even number of
    # backslashes is a bare one.
    end = len(text)
    count = 0
    while end > 0 and text[end - 1] == "#":
        slashes = 0
        while end - 1 - slashes > 0 and text[end - 2 - slashes] == "\\":
            slashes += 1
        end -= 2 if slashes % 2 else 1
        count += 1
    if not count:
        return text
    return text[:end] + "\\#" * count


def _writes_empty_header(tr: Tag) -> bool:
    """True when markdownify 1.2.3's ``convert_tr`` writes an empty header
    row above ``tr`` (``table_infer_header`` is off here): the same
    conditions, read off its source. A header row (all ``th`` cells, or the
    only row of a ``thead``) takes the underline instead; a row first in
    its parent that is not one gets the empty row when it is not in a
    ``tbody`` (or in a ``tbody`` of a table with no ``thead``), or when its
    parent is the table, or the first thing in the table."""
    parent = tr.parent
    if parent is None:
        return False
    cells = tr.find_all(["td", "th"])
    is_first_row = tr.find_previous_sibling() is None
    is_headrow = all(c.name == "th" for c in cells) or (
        parent.name == "thead" and len(parent.find_all("tr")) == 1
    )
    if is_headrow and is_first_row:
        return False
    in_tbody = parent.name == "tbody"
    grand = parent.parent
    is_head_row_missing = is_first_row and (
        not in_tbody
        or (grand is not None and len(grand.find_all(["thead"])) < 1)
    )
    return is_head_row_missing or (
        is_first_row
        and (
            parent.name == "table"
            or (in_tbody and parent.find_previous_sibling() is None)
        )
    )


# =============================================================================
# The converter
# =============================================================================


class _TracConverter(MarkdownifyBase):
    class Options(MarkdownifyBase.DefaultOptions):
        bs4_options = "lxml"
        heading_style = ATX
        bullets = "-*+"
        newline_style = BACKSLASH
        sup_symbol = "<sup>"
        sub_symbol = "<sub>"
        autolinks = True
        keep_inline_images_in = [
            "a",
            "p",
            "li",
            "strong",
            "em",
            "td",
            "th",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
        ]

    def __init__(
        self,
        source: str | None,
        link_map: dict[str, str] | None,
        keep_toc: bool,
        deflist: str,
        document_url: str | None = None,
    ):
        super().__init__(code_language_callback=self._pre_language)
        self._source = source
        # Shared with the HTML export (Trac #219).
        self._targets = LinkTargets(link_map, document_url)
        self._keep_toc = keep_toc
        self._deflist = deflist
        self.warnings: list[str] = []

    # --- entry --------------------------------------------------------

    def convert(self, html):
        soup = BeautifulSoup(html, **self.options["bs4_options"])
        self._prepare(soup)
        return self.convert_soup(soup)

    def _warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    # --- a pass over the tree before conversion ------------------------

    def _prepare(self, soup: BeautifulSoup) -> None:
        self._pair_code_blocks(soup)
        for selector, macro in _MACRO_OUTPUT:
            if soup.select_one(selector) is not None:
                self._warn(
                    f"{macro} output exported as rendered, live content"
                )
        for el in soup.select("ol"):
            for cls in _classes(el):
                if cls in _LETTERED_LISTS:
                    self._warn(
                        f"{cls} list exported as a numbered list "
                        "(Markdown has no lettered or roman lists)"
                    )
        self._drop(soup, "span.icon, span.wikianchor")
        self._drop(soup, _MACRO_CHROME)
        for el in soup.select("div.system-message"):
            quoted = " ".join(el.get_text().split())
            self._warn(f'dropped system message: "{quoted}"')
            el.decompose()
        if soup.select_one("div.trac-noscript") is not None:
            self._warn(
                "dropped the workflow graph placeholder "
                "(a #!Workflow block needs JavaScript)"
            )
            self._drop(soup, "div.trac-noscript")
        for el in soup.select("noscript"):
            quoted = " ".join(el.get_text().split())
            if quoted:
                self._warn(f'dropped noscript content: "{quoted}"')
            el.decompose()
        if not self._keep_toc and soup.select_one(
            "div.wiki-toc, div.wiki-toc-un"
        ):
            self._warn(
                "table of contents dropped (a PageOutline or "
                "TracGuideToc macro); pass keep_toc=True to keep it"
            )
            self._drop(soup, "div.wiki-toc, div.wiki-toc-un")

    @staticmethod
    def _drop(soup: BeautifulSoup, selector: str) -> None:
        for el in soup.select(selector):
            if not el.decomposed:
                el.decompose()

    def _pair_code_blocks(self, soup: BeautifulSoup) -> None:
        """Replace each ``div.wiki-code`` by a ``pre`` holding its text.

        The ``pre`` carries the language as ``data-trac-lang``;
        ``convert_pre`` reads it through ``code_language_callback``.
        """
        blocks = soup.select("div.wiki-code")
        if not blocks:
            return
        pairs: list[tuple[str, str] | None] = [None] * len(blocks)
        if self._source is not None:
            found = _scan_code_blocks(self._source)
            if len(found) == len(blocks) and all(
                _code_agrees(el, body)
                for el, (_, body) in zip(blocks, found, strict=True)
            ):
                pairs = list(found)
            else:
                pairs = self._pair_by_text(blocks, found)
                missing = pairs.count(None)
                if missing:
                    self._warn(
                        f"{missing} code block"
                        f"{'s' if missing != 1 else ''} with no "
                        "matching source block: exported without a "
                        "language, from the rendered text"
                    )
        mismatched = 0
        for el, pair in zip(blocks, pairs, strict=True):
            if pair is None:
                lang, body = "", _code_text(el)
            else:
                lang, body = tracwiki_to_markdown_lang(pair[0]), pair[1]
            pre = soup.new_tag("pre")
            pre["data-trac-lang"] = lang
            start, hl_lines, rows = _line_numbering(el)
            if start is not None and pair is not None:
                # Paired by text, the source body may be laid out in
                # other lines than the rows Trac numbered.
                if len(body.split("\n")) != rows:
                    start = None
                    mismatched += 1
            if start is not None:
                pre["data-trac-linenums"] = str(start)
                if hl_lines:
                    pre["data-trac-hl-lines"] = " ".join(
                        str(n) for n in hl_lines
                    )
            pre.append(NavigableString(body))
            el.replace_with(pre)
        if mismatched:
            self._warn(
                f"{mismatched} code block"
                f"{'s' if mismatched != 1 else ''} exported without "
                "line numbers: the source body's lines do not match "
                "Trac's numbered rows"
            )

    @staticmethod
    def _pair_by_text(blocks, found):
        """Pair by content when the counts differ or a pair disagrees.

        That happens with macro-emitted code (``[[TracIni]]``), whose
        blocks have no opener in the source. A block with no source
        block of its text stays unpaired.
        """
        unused = list(range(len(found)))
        pairs: list[tuple[str, str] | None] = []
        for el in blocks:
            hit = None
            for k in unused:
                if _code_agrees(el, found[k][1]):
                    hit = k
                    break
            if hit is None:
                pairs.append(None)
            else:
                unused.remove(hit)
                pairs.append(found[hit])
        return pairs

    # --- what is covered, and what passes through ------------------------

    def process_tag(self, node, parent_tags=None):
        if parent_tags is None:
            parent_tags = set()
        name = node.name
        if name == "table":
            reason = self._table_reason(node)
            if reason:
                self._warn(f"{reason}; passed through as HTML")
                return "\n\n" + self._html_of(node) + "\n\n"
            self._warn_if_headerless(node)
        elif (
            name in _ITEM_TAGS
            and not self._uncovered(node)
            and any(
                self._uncovered(item)
                for item in node.find_all(
                    _ITEM_TAGS[name], recursive=False
                )
            )
        ):
            # An HTML item between Markdown items ends the list, so the
            # whole list is HTML, as a table that cannot be a pipe table
            # is. _passthrough warns for the item (once). A container
            # that is itself uncovered takes the branch below, which
            # warns for it, and _passthrough warns for its items.
            return self._passthrough(node, parent_tags)
        elif name not in ("[document]", "html", "body"):
            desc = self._uncovered(node)
            if desc:
                self._warn(
                    f"{desc} is not covered; passed through as HTML"
                )
                return self._passthrough(node, parent_tags)
            if name == "img" and (
                "width" in node.attrs or "height" in node.attrs
            ):
                # Markdown cannot size an image: HTML, and no warning
                # (nothing is lost).
                return self._passthrough(node, parent_tags)
        return super().process_tag(node, parent_tags)

    def _warn_if_headerless(self, table: Tag) -> None:
        """Say so when a pipe table is written with an empty header row.

        markdownify writes the empty row (``_writes_empty_header``); the
        warning fires for exactly the rows it does it for.
        """
        for tr in table.find_all("tr"):
            if tr.find_parent(
                "table"
            ) is table and _writes_empty_header(tr):
                self._warn(
                    "table has no header row; an empty one was added "
                    "(a pipe table needs one)"
                )
                return

    def _uncovered(self, el: Tag) -> str | None:
        """A description of ``el`` if the converter does not cover it."""
        if el.name not in _COVERED_TAGS:
            return _describe(el)
        allowed = _ALLOWED_CLASSES.get(el.name, frozenset())
        classes = _classes(el)
        if (
            classes
            and allowed is not None  # None: any class is allowed
            and not set(classes) <= allowed
        ):
            return _describe(el)
        permitted = _ALWAYS_ALLOWED_ATTRS | _ALLOWED_ATTRS.get(
            el.name, frozenset()
        )
        bad = set(el.attrs) - permitted
        if el.name in ("td", "th") and "style" in el.attrs:
            if _text_align_only(str(el.get("style"))):
                bad.discard("style")
            else:
                bad.add("style")
        if bad:
            return _describe(el, bad)
        return None

    def _table_reason(self, table: Tag) -> str | None:
        """Why this table cannot be a pipe table, if it cannot."""
        desc = self._uncovered(table)  # find_all below skips the table
        if desc:
            return f"{desc} is not covered"
        for el in table.find_all(["td", "th"]):
            if el.has_attr("colspan") or el.has_attr("rowspan"):
                return (
                    "table with colspan/rowspan cells (a pipe table "
                    "cannot express spans)"
                )
        for cell in table.find_all(["td", "th"]):
            block = cell.find(
                [
                    "ul",
                    "ol",
                    "pre",
                    "table",
                    "blockquote",
                    "dl",
                    "hr",
                    "div",
                    "form",
                ]
            )
            if block is not None:
                return (
                    f"table with a {block.name} inside a cell (a "
                    "pipe table cell holds one line)"
                )
        for el in table.find_all(True):
            if el.name in _TABLE_TAGS:
                desc = self._uncovered(el)
                if desc:
                    return f"table holding {desc}"
        return None

    def _passthrough(self, el: Tag, parent_tags) -> str:
        """An element no rule covers: its own HTML, as Trac rendered it.

        Nothing inside is converted: Markdown written inside raw tags
        would be read as text or as a second block, so the whole subtree
        is serialised. Its uncovered descendants are named in warnings,
        as they would be had the converter reached them.
        """
        for inner in el.find_all(True):
            if inner.name == "table":
                reason = self._table_reason(inner)
                if reason:
                    self._warn(f"{reason}; passed through as HTML")
                continue
            desc = self._uncovered(inner)
            if desc:
                self._warn(
                    f"{desc} is not covered; passed through as HTML"
                )
        if (
            el.name in _BLOCK_TAGS or el.name in _HTML_BLOCK_START_TAGS
        ) and "_inline" not in parent_tags:
            if el.name in ("ul", "ol") and "li" in parent_tags:
                # Placed as a covered nested list is (convert_list): one
                # newline, indented under its item by convert_li. A blank
                # line would make the outer list loose. An HTML block of
                # this kind can interrupt the item's paragraph.
                return f"\n{self._html_of(el)}"
            return f"\n\n{self._html_of(el)}\n\n"
        # Not an HTML block: the markup sits inside a Markdown line, and
        # CommonMark parses the text between inline tags as Markdown.
        return self._html_of(el, escape_text=True)

    def _html_of(self, el: Tag, escape_text: bool = False) -> str:
        """The element as clean HTML, with no blank line in it.

        ``escape_text``: the markup will be read inside Markdown inline
        content, so the newlines of its text nodes become spaces (a new
        line could open a block; HTML shows both alike, except in a
        ``pre`` and the like) and the text is Markdown-escaped
        (``_escape_text``); attributes never are.

        Trac's chrome is removed (link and image attributes, a cell's
        text alignment, the classes of covered tags, ``missing`` links),
        ``link_map`` is applied to every ``href`` (never to a ``src``), an
        in-page anchor is written as ``#frag``, and nothing else changes. A blank line would end a Markdown HTML
        block, so none is left in the markup.
        """
        el = copy.copy(el)
        for a in el.find_all("a"):
            if "missing" in _classes(a):
                a.unwrap()
        for tag in (el, *el.find_all(True)):
            href = tag.get("href")
            if href and isinstance(href, str):
                tag["href"] = self._targets.map(href)
            if tag.name == "a":
                for attr in ("title", "rel"):
                    tag.attrs.pop(attr, None)
            elif tag.name == "img":
                tag.attrs.pop("crossorigin", None)
            elif tag.name in ("td", "th"):
                style = tag.get("style")
                if style is not None and _text_align_only(str(style)):
                    del tag["style"]
                tag.attrs.pop("align", None)
            if tag.name in _COVERED_TAGS and tag.name not in (
                "div",
                "span",
            ):
                self._strip_chrome_classes(tag)
        for pre in el.find_all("pre"):
            if "data-trac-lang" not in pre.attrs:
                continue  # Trac's own pre: as it is
            lang = pre.attrs.pop("data-trac-lang")
            if pre.attrs.pop("data-trac-linenums", None) is not None:
                self._warn(
                    "line numbers dropped from a code block inside "
                    "HTML passed through"
                )
            pre.attrs.pop("data-trac-hl-lines", None)
            text = pre.get_text()
            pre.clear()
            code = Tag(name="code")
            if lang:
                code["class"] = f"language-{lang}"
            code.append(NavigableString(text))
            pre.append(code)
        if escape_text:
            self._escape_text_nodes(el)
        return _without_blank_lines(str(el))

    @staticmethod
    def _escape_text_nodes(el: Tag) -> None:
        """Make every text node under ``el`` inline Markdown-safe.

        Newlines (``\\r\\n``, ``\\r``, ``\\n``) become one space each, so
        the span stays on its opening tag's line: it never forms an HTML
        block and no line inside it starts a block. Text inside ``pre``
        and the other preformatted elements keeps its newlines. Then the
        text is escaped. Code tags are included: a raw ``<code>`` is not
        a Markdown code span, so its text is still parsed as Markdown.
        Comments and the like are not text.
        """
        for node in list(el.find_all(string=True)):
            if type(node) is not NavigableString:
                continue
            text = str(node)
            if not any(
                parent.name in _PREFORMATTED_TAGS
                for parent in node.parents
            ):
                text = re.sub(r"\r\n|\r|\n", " ", text)
            node.replace_with(
                NavigableString(_escape_text(text, serialised=True))
            )

    @staticmethod
    def _strip_chrome_classes(tag: Tag) -> None:
        """Drop the classes Trac gives a covered tag; keep unknown ones."""
        if "class" not in tag.attrs:
            return
        allowed = _ALLOWED_CLASSES.get(tag.name, frozenset())
        if allowed is None:  # any class is allowed on this tag
            del tag["class"]
            return
        kept = [c for c in _classes(tag) if c not in allowed]
        if kept:
            # bs4 types the value as str | AttributeValueList (a list
            # subclass new in 4.13); a plain list is accepted by both.
            tag["class"] = cast("Any", kept)
        else:
            del tag["class"]

    # --- links and images ------------------------------------------------

    def convert_a(self, el, text, parent_tags):
        if "_noformat" in parent_tags or "missing" in _classes(el):
            return text
        prefix, suffix, text = chomp(text)
        if not text:
            return ""
        href = el.get("href")
        if not href:
            return f"{prefix}{text}{suffix}"
        target = self._targets.map(href)
        if (
            target == href
            and el.get_text().strip() == href
            and _URL_SCHEME_RE.match(href)
            and not re.search(r"[\s<>]", href)
        ):
            return f"{prefix}<{href}>{suffix}"
        return f"{prefix}[{text}]({_dest(target)}){suffix}"

    def convert_img(self, el, text, parent_tags):
        alt = (el.get("alt") or "").replace("]", "\\]")
        if (
            "_inline" in parent_tags
            and el.parent.name
            not in self.options["keep_inline_images_in"]
        ):
            return alt
        src = el.get("src") or ""
        title = " ".join((el.get("title") or "").split())
        if title:
            title = title.replace("\\", "\\\\").replace('"', '\\"')
            return f'![{alt}]({_dest(src)} "{title}")'
        return f"![{alt}]({_dest(src)})"

    # --- code ---------------------------------------------------------------

    @staticmethod
    def _pre_language(el):
        return el.get("data-trac-lang") or ""

    def convert_pre(self, el, text, parent_tags):
        if not text:
            return ""
        lang = self.options["code_language_callback"](el)
        stripped = text.lstrip("\n")
        lead = len(text) - len(stripped)
        text = stripped.rstrip("\n")
        run = max((len(m) for m in re.findall(r"`+", text)), default=0)
        fence = "`" * max(3, run + 1)
        linenums = el.get("data-trac-linenums")
        # Input HTML may carry these attributes too; only the converter's
        # own values (plain digits) number a fence.
        if isinstance(linenums, str) and re.fullmatch(
            r"[0-9]{1,9}", linenums
        ):
            attrs = [f".{lang}"] if lang else []
            attrs.append('linenums="true"')
            # Trac numbers blank lines; the fence loses the ones around
            # the body, so the start moves past the leading ones and the
            # marks move with it (a mark on a stripped row is dropped).
            start = int(linenums) + lead
            if start != 1:
                attrs.append(f'linenostart="{start}"')
            last = text.count("\n") + 1
            marks = [
                n - lead
                for n in (
                    int(m)
                    for m in _valid_hl_lines(
                        el.get("data-trac-hl-lines")
                    ).split()
                )
                if 1 <= n - lead <= last
            ]
            if marks:
                attrs.append(f'hl_lines="{" ".join(map(str, marks))}"')
            lang = "{" + " ".join(attrs) + "}"
        return f"\n\n{fence}{lang}\n{text}\n{fence}\n\n"

    # --- lists and line breaks ---------------------------------------------

    def convert_list(self, el, text, parent_tags):
        out = super().convert_list(el, text, parent_tags)
        prev = el.previous_sibling
        while isinstance(prev, NavigableString) and not prev.strip():
            prev = prev.previous_sibling
        if isinstance(prev, Tag) and prev.name == el.name:
            # Trac closes a list and opens the next; two lists in a
            # row would merge into one, so a comment keeps them apart.
            out = "\n\n<!-- -->" + out
        return out

    convert_ul = convert_list
    convert_ol = convert_list

    def convert_br(self, el, text, parent_tags):
        rest = [
            s
            for s in el.next_siblings
            if not isinstance(s, NavigableString) or s.strip()
        ]
        if not rest and not text:
            return ""  # a break at the end of a block breaks nothing
        in_code = "code" in parent_tags or "_noformat" in parent_tags
        if ("td" in parent_tags or "th" in parent_tags) and not in_code:
            # A pipe-table cell is one line; ``<br>`` is the break both
            # Python-Markdown (tables) and markdown-it render in a cell.
            # Inside code Markdown does not read HTML: it shows `<br>`.
            return "<br>" + text
        return super().convert_br(el, text, parent_tags)

    # --- inline markup --------------------------------------------------------

    convert_u = abstract_inline_conversion(lambda self: "<u>")

    def convert_span(self, el, text, parent_tags):
        if "underline" in _classes(el):
            return self.convert_u(el, text, parent_tags)
        return text

    def convert_small(self, el, text, parent_tags):
        return text

    # --- tables -----------------------------------------------------------------

    def convert_td(self, el, text, parent_tags):
        return super().convert_td(
            el, text.replace("|", "\\|"), parent_tags
        )

    def convert_th(self, el, text, parent_tags):
        return super().convert_th(
            el, text.replace("|", "\\|"), parent_tags
        )

    # --- headings ---------------------------------------------------------------

    def convert_hN(self, n, el, text, parent_tags):
        if "_inline" not in parent_tags:
            text = _escape_closing_hashes(text.strip())
        return super().convert_hN(n, el, text, parent_tags)

    # --- definition lists ----------------------------------------------------------

    def convert_dt(self, el, text, parent_tags):
        if self._deflist != "bold":
            return super().convert_dt(el, text, parent_tags)
        text = " ".join((text or "").split())
        if "_inline" in parent_tags:
            return f" {text} "
        return f"\n\n**{text}**\n\n" if text else "\n"

    def convert_dd(self, el, text, parent_tags):
        if self._deflist != "bold":
            return super().convert_dd(el, text, parent_tags)
        text = (text or "").strip()
        if "_inline" in parent_tags:
            return f" {text} "
        return f"\n\n{text}\n\n" if text else "\n"

    # --- escaping ----------------------------------------------------------------------

    def escape(self, text, parent_tags):
        """Escape only what could change the Markdown structure."""
        return _escape_text(text)

    def process_text(self, el, parent_tags=None):
        text = super().process_text(el, parent_tags)
        if text and "_noformat" not in (parent_tags or ()):
            text = _escape_line_start(text, self._at_line_start(el))
        return text

    @staticmethod
    def _at_line_start(el) -> bool:
        prev = el.previous_sibling
        while isinstance(prev, NavigableString) and not prev.strip():
            prev = prev.previous_sibling
        if prev is None:
            parent = el.parent
            if parent.name in _LINE_START_PARENTS:
                return True
            if parent.name in _TRANSPARENT_INLINE and (
                "underline" not in _classes(parent)
            ):
                return _TracConverter._at_line_start(parent)
            return False
        return isinstance(prev, Tag) and (
            prev.name == "br" or prev.name in _BLOCK_TAGS
        )


def _page_title(html: str) -> str | None:
    """The text of the first ``h1``, with Trac's heading decorations
    (the anchor link and the icon span) left out; None when there is
    none or it is empty."""
    h1 = BeautifulSoup(html, "html.parser").find("h1")
    if h1 is None:
        return None
    for el in h1.select("span.icon, span.wikianchor, a.anchor"):
        el.decompose()
    return " ".join(h1.get_text().split()) or None


def trac_html_to_markdown(
    html: str,
    source: str | None = None,
    *,
    link_map: dict[str, str] | None = None,
    keep_toc: bool = False,
    deflist: str = "extra",
    document_url: str | None = None,
) -> ConversionResult:
    """Convert the HTML Trac rendered for a document to Markdown.

    Args:
        html: Trac's HTML for the document.
        source: The TracWiki the HTML was rendered from. It names each
            code block's language and supplies its exact text; without
            it, code blocks carry no language.
        link_map: URL prefix -> replacement prefix, applied to
            ``a[href]`` (also inside raw HTML), longest prefix first.
            An in-page anchor (see ``document_url``) is written
            ``#frag`` and never mapped; ``img[src]`` is never rewritten.
        keep_toc: Keep the table of contents a ``[[PageOutline]]`` or
            ``[[TracGuideToc]]`` macro renders; it is dropped otherwise.
        deflist: ``"extra"`` writes a definition list as ``term`` /
            ``:   definition`` (Pandoc, PHP Markdown Extra); ``"bold"``
            writes a bold term followed by the definition paragraph.
        document_url: The URL Trac gives the document itself (a wiki
            page's ``<trac_url>/wiki/<page>``; for text rendered with no
            page, the instance root ``<trac_url>``). A link whose URL
            before its ``#`` names it (two absolute URLs are compared by
            path only -- Trac's base URL may differ from the caller's --
            unquoted, ignoring one trailing ``/``) and has a fragment
            is an in-page anchor: written as ``#frag`` and never passed through ``link_map``,
            as is a bare ``#frag`` (what macro output gives). Trac
            renders ``[#Frag x]`` as ``<document URL>#Frag``, so without
            this only the bare form is recognised. A link to the same
            document with no fragment, or to another page with one, is an
            ordinary link.

    Returns:
        A ``ConversionResult`` whose warnings name every lossy mapping,
        each once.
    """
    if deflist not in ("extra", "bold"):
        raise ValueError(
            f"deflist must be 'extra' or 'bold', not {deflist!r}"
        )
    converter = _TracConverter(
        source, link_map, keep_toc, deflist, document_url
    )
    text = converter.convert(html)
    return ConversionResult(
        text=text,
        source_format="html",
        target_format="markdown",
        converted=True,
        warnings=converter.warnings,
        title=_page_title(html),
    )
