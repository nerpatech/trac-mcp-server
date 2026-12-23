# Format Conversion

## Overview

**The inline ticket and wiki tools do not convert.** They store and return
TracWiki bytes exactly as given, so a read-edit-write round trip is
byte-exact. Ticket #69 removed the Markdown path from those tools --
along with the `format` parameter on the write tools and the `raw`
parameter on the read tools -- because the default aimed the *destructive*
failure at hand-authored TracWiki: indentation inside a `{{{ }}}`
processor block was silently stripped, with an empty warning list and a
plausible-looking render.

Passing `format="markdown"` or `raw=false` to those tools is now a
`validation_error` rather than a silently ignored argument. Passing
`format="tracwiki"` or `raw=true` is accepted as a no-op.

The converters described in the rest of this document are still shipped
and still maintained. They are reached from three places:

| Consumer | What it converts |
|----------|------------------|
| `trac-convert` (standalone binary) | Markdown -> TracWiki offline; TracWiki -> Markdown through Trac's rendered HTML (needs a Trac connection) |
| `convert_preview` (MCP tool) | Markdown -> TracWiki, without writing |
| `wiki_file_push` / `wiki_file_pull` | Markdown <-> TracWiki, driven by the file's extension |

The file tools keep converting deliberately: they have a *filename* to go
on, which the inline tools do not.

## Conversion Direction by Operation

| Operation | Input Format | Output Format | Conversion |
|-----------|--------------|---------------|------------|
| `wiki_create` / `wiki_update` | TracWiki | TracWiki | **None** -- stored byte-for-byte |
| `wiki_get` / `wiki_search` | TracWiki | TracWiki | **None** -- returned byte-for-byte |
| `ticket_create` / `ticket_update` | TracWiki | TracWiki | **None** -- stored byte-for-byte |
| `ticket_get` / `ticket_changelog` | TracWiki | TracWiki | **None** -- returned byte-for-byte |
| `milestone_*` | TracWiki | TracWiki | **None** -- byte-for-byte both ways |
| `wiki_file_push` | Markdown or TracWiki | TracWiki | Converts when the source is Markdown |
| `wiki_file_pull` | TracWiki | Markdown or TracWiki | For Markdown, Trac's rendered HTML for the page, translated: a one-way export (see below) |
| `convert_preview` | Markdown | TracWiki | Converts, without writing anything |

## Flavour profiles

Text pasted from another bot is not always plain CommonMark. A **flavour
profile** changes the Markdown before it is parsed and adds the parser
rules the flavour needs (Trac /trac_mcp_server #216). It is chosen per
call: `flavor` on `wiki_file_push` and `convert_preview`, `--flavor` on
`trac-convert` (Markdown -> TracWiki only) and `trac-mcp wiki-push`. The
values are `commonmark` (the default: the output is exactly what the
converter always produced), `chatgpt` and `gemini`. A flavour implies a
Markdown source, so `format="tracwiki"` with a non-default flavour is a
validation error, and `format="auto"` (inline content included, which is
otherwise TracWiki) converts as Markdown. The ticket tools never convert,
so a paste meant for a ticket goes through `trac-convert --from md --to
tracwiki --flavor ...` first.

Nothing a flavour rewrites touches code: a fenced block (backtick or tilde),
an indented code block, or an inline code span (multi-backtick, or running
over a line break).

**`chatgpt`**

| Input | Output |
|-------|--------|
| inline math `\(x\)`, or `\\(x\\)` as the dialogue text has it | a code span, `` `x` ``; `{{{x}}}` when the formula holds a backtick. In the doubled form Markdown escapes inside the formula are removed (`R\_{x}` is `R_{x}`); letters after a backslash (`\text`) stay. The single form is kept as written |
| `\[x\]` or `\\[x\\]` that is a whole paragraph (one or several lines) | `{{{#!latex` ... `}}}` (this Trac has no math processor; `latex` is accepted as Pygments highlighting, so the formula shows as source) |
| `\[x\]` inside a table cell or a sentence | a code span, as inline math |
| a line `[image](https://www.google.com/s2/favicons?domain=D...)` followed by a label line (`name` or `name+N`) | one link `[name](D)`; with no label line, `[D](D)` |
| `utm_*` query parameters of a link target, autolink or bare URL | removed (the other parameters stay in order; an emptied `?` goes) |

**`gemini`** (a copy of the rendered Gemini page, which is not Markdown)

| Input | Output |
|-------|--------|
| a line that is exactly a language name (`html`, `bash`, `python`, ...), the code, then a line `Use code with caution.` | a fenced block in that language, the code byte for byte; the marker line is dropped and one `gemini: rebuilt N code block(s) ...` warning is added. The marker takes the nearest language line above it that has code between them (a language word directly above the marker is code), both start at column 0 and the label is outside code, and a fence line (` ``` ` or `~~~`) between them means no block is rebuilt. `html` is fenced as `text/html`, because the `html` processor would render the markup instead of showing it. Without the closing marker nothing changes |
| a line starting with `•` | a `- ` list item |
| `[N] (https://...)` | the link `[N](https://...)` |

Under the default, a line `Use code with caution.` outside code adds the
warning `Line "Use code with caution." looks like text copied from a Gemini
page; convert with flavor "gemini" (--flavor gemini) to rebuild its code
blocks.` Nothing is switched automatically: without the flavour a `#
comment` in such code is a heading and `__name__` is bold.

## Holding Markdown?

Convert it yourself before writing, with the `trac-convert` binary:

```bash
trac-convert --to tracwiki notes.md > notes.tracwiki
```

Or push the file directly and let `wiki_file_push` convert from the
extension:

```json
{
  "name": "wiki_file_push",
  "arguments": {
    "file_path": "/abs/path/notes.md",
    "page_name": "Notes"
  }
}
```

## TracWiki to Markdown: Trac's own HTML

Since Trac /trac_mcp_server #210, TracWiki -> Markdown is not a text
conversion. Trac renders the page (or the text) to HTML and the
translator (`trac_html_to_markdown`) turns that HTML into Markdown, so
macros, nested lists, tables and links come out as Trac itself reads them.

- **`wiki_file_pull`** with `format="markdown"` reads the page's version
  first, then the source and the HTML *at that version*, so an edit landing
  between the reads cannot pair one version's HTML with another's source.
- **`trac-convert`** asks Trac to render the input (`wiki.wikiToHtml`) for
  files, stdin and the clipboard; for `--from-wiki PAGE` it uses the page's
  own HTML (`wiki.getPageHTML`), so relative links resolve. It needs a
  Trac connection: with none configured it exits `4`. Markdown -> TracWiki
  stays offline.
- Trac's HTML does not say which language a code block was, so each block is
  paired with the `{{{#!lang` opener of the TracWiki source and fenced with
  that language.
  A block with line numbers (`lineno`, `lineno=N`) is fenced in
  Python-Markdown attribute syntax, `{.LANG linenums="true"}`, with
  `linenostart="N"` giving the number of the first exported line, omitted when
  that is 1 (Python-Markdown reads `linenums` as a flag, so the start line goes
  in `linenostart`, Pygments' option, which codehilite passes through; blank
  lines at the start and end of a block are dropped, with the numbering and the
  marks shifted to match) and Trac's `marks` as `hl_lines`,
  renumbered from the block's first line (`{.python linenums="true"
  linenostart="3" hl_lines="1 7 8 14"}`). That is not CommonMark: a CommonMark renderer such as
  GitHub's reads `{.LANG` as the language and loses the highlighting for those
  blocks. Blocks without line numbers keep the plain ` ```LANG ` fence.
- The result is a one-way export for reading. It is not meant to be pushed
  back: a Markdown file pulled this way is Trac's rendering, not the source,
  and its front matter makes the guarded push paths refuse it (see below). Pull
  `format="tracwiki"` for the source itself, which you can edit and push
  back.
- Warnings the translator raises (a dropped table of contents, a table
  passed through as HTML, a list style Markdown cannot express) are listed
  in the text block of the `wiki_file_pull` result and in
  `structuredContent.warnings`, and as `warning:` lines on stderr from
  `trac-convert`.

### Front matter on an export

Every Markdown export of a Trac page starts with a YAML front matter block
(Trac /trac_mcp_server #212): `wiki_file_pull` with `format="markdown"`
(inline or to a file), `trac-mcp wiki-pull`, and `trac-convert --from-wiki
PAGE --to md` (to stdout, `-o` or the clipboard). Text, file and clipboard
input to `trac-convert` never gets one -- there is no page to name.

```yaml
---
title: "Blog Post"
source: "http://host/proj/wiki/Blog/Post"
trac_instance: "/proj"
trac_page: "Blog/Post"
trac_version: 7
exported: "2026-11-09T12:00:00Z"
---
```

| Field | Where the value comes from |
|-------|----------------------------|
| `title` | The text of the first `h1` of Trac's HTML, without Trac's anchor and icon marks, whitespace collapsed; the page name when there is no `h1` |
| `source` | The page's own URL, `<trac_url>/wiki/<page>`, with the page name percent-encoded (`Notes/Q3 #2` is `Notes/Q3%20%232`) |
| `trac_instance` | The path of the Trac URL (`/proj` for `http://host/proj`, `/` for a URL with no path) |
| `trac_page` | The page name as asked for |
| `trac_version` | The version the source and the HTML were read at; `null` when it could not be read and none was requested |
| `exported` | The UTC time of the export, `YYYY-MM-DDTHH:MM:SSZ` |

Strings are written as JSON strings, which are valid YAML double-quoted
scalars, so a title with a colon, a quote or non-ASCII text parses back
exactly (non-ASCII is written as is; the few characters YAML cannot carry
raw, such as DEL, the C1 controls and U+2028, are written as `\uXXXX`).

**It is a guard.** The export is one-way, so the guarded paths --
`wiki_file_push`, `trac-mcp wiki-push` and `trac-convert` to TracWiki --
refuse Markdown whose front matter is a YAML mapping carrying a non-empty
`trac_page`, unless forced:

- `wiki_file_push` returns a `validation_error` naming the page, instance
  and version, and stores nothing; `force=true` overrides it (a client
  that predates the guard has no `force` and does not refuse either).
  `trac-mcp wiki-push` takes `--force`.
- `trac-convert` exits `1` with one `trac-convert: refusing to convert: ...`
  line on stderr when Markdown with that front matter is converted to
  TracWiki (`--to tracwiki`, or `--to-wiki`, which writes nothing to Trac);
  `--force` strips the front matter and converts the rest. Converting to
  Markdown, or Markdown with front matter that has no `trac_page`, is
  untouched.

Edit such a page as TracWiki instead (`wiki_get`, `trac-mcp wiki-pull
PAGE FILE --format tracwiki`, `trac-convert --from-wiki PAGE --to
tracwiki`). The guard is for the accidental pull-edit-push loop, not for a
determined user: deleting the front matter by hand defeats it, and that is
accepted. Connected MCP sessions keep the old `wiki_file_push` schema (no
`force`) until they reconnect. `wiki_update` and `wiki_create` store their
content verbatim as TracWiki and do not check front matter (they never
convert, so they cannot re-shape a page; Markdown written there is stored
as literal text).

There is no offline TracWiki -> Markdown conversion: the old regex
converter, `tracwiki_to_markdown`, is removed (Trac /trac_mcp_server #214).
`auto_convert` raises `ValueError` ("TracWiki -> Markdown needs Trac's
rendered HTML: use trac_html_to_markdown") for a TracWiki source with a
Markdown target, rather than passing the text through. The "Markup
Conversion Examples" below describe the Markdown -> TracWiki direction.

## ConversionResult Structure

```python
@dataclass
class ConversionResult:
    text: str           # Converted text output
    source_format: str  # 'markdown', 'tracwiki', or 'unknown'
    target_format: str  # 'markdown' or 'tracwiki'
    converted: bool     # True if conversion performed
    warnings: list[str] # Warnings about lossy conversions
```

## Language Mappings for Code Blocks

Code block languages are mapped between formats:

| Markdown | TracWiki | Notes |
|----------|----------|-------|
| `bash`, `shell`, `zsh` | `sh` | Shell variants normalize to `sh` |
| `js` | `javascript` | Short form expanded |
| `ts` | `typescript` | Short form expanded |
| `c++` | `cpp` | Normalized name |
| `text`, `plaintext`, `plain` | `text` | Text variants normalized |

**Identity languages (unchanged):** `python`, `java`, `c`, `ruby`, `go`, `rust`, `sql`, `html`, `css`, `xml`, `json`, `yaml`, `diff`, etc.

## Conversion Warnings

The converter detects potentially lossy conversions and returns warnings:

**Markdown to TracWiki:**
- HTML tags (may not render correctly)
- HTML comments: written as hidden `{{{#!comment}}}` blocks, dropped when
  inline or when the body would break the block, or unterminated (ticket #294)
- TOC macros (use `[[PageOutline]]` instead)

**TracWiki to Markdown:** the translator's warnings name every lossy
mapping, each once (Trac #209). They are not a fixed list: anything it does
not cover passes through as HTML with a warning that names it, so nothing is
lost silently. Examples: a dropped table of contents, a table with
`colspan`/`rowspan` cells, a lettered list exported as a numbered list,
code blocks with no matching source block.

## Markup Conversion Examples

**Headings:**
```
Markdown:  # Heading 1
TracWiki:  = Heading 1 =

Markdown:  ## Heading 2
TracWiki:  == Heading 2 ==
```

**Bold/Italic:**
```
Markdown:  **bold** and *italic*
TracWiki:  '''bold''' and ''italic''
```

**Line breaks:**
```
Markdown:  substrate:trac␣␣
           next line

TracWiki:  substrate:trac [[BR]]
           next line
```

> **Note:** A hard line break (`text` followed by two trailing spaces, `␣␣`
> above) always converts to `[[BR]]` with a leading space when the
> preceding character isn't already whitespace. Trac's wiki-link grammar
> treats a colon-valued token (`substrate:trac`, `toolchain:x`, ...)
> immediately followed by `[[BR]]` as a candidate `wikiname:target`
> TracLink, greedily consuming `[[BR]]` into the failed link-target parse
> instead of recognizing it as the line-break macro -- the leading space
> avoids the collision (ticket #29).

**Tables:**
```
Markdown:  | | Clip lead | Ground spring |
           |---|---|---|
           | 5 V undershoot | -2.40 V | -0.56 V |

TracWiki:  || ||=Clip lead=||=Ground spring=||
           ||5 V undershoot||-2.40 V||-0.56 V||
```

> **Note:** An empty cell (a table's usual shape for a row-label column)
> renders as a lone space, not a bare `||`. Two adjacent `||` with nothing
> between them (`||||`) is TracWiki's colspan-2 marker, not two separate
> empty cells -- using it for a genuinely empty cell would merge it into
> its neighbor and shift every following column left by one (ticket #20).

**Code Blocks:**
```
Markdown:  ```python
           print("hello")
           ```

TracWiki:  {{{#!python
           print("hello")
           }}}
```

**Links:**
```
Markdown:  [Link Text](https://example.com)
TracWiki:  [https://example.com Link Text]

Markdown:  [Wiki Link](WikiPage)
TracWiki:  [wiki:WikiPage Wiki Link]

Markdown:  [Wiki Link](wiki:WikiPage)
TracWiki:  [wiki:WikiPage Wiki Link]
```

> **Note:** Double-bracket `[[WikiPage]]` / `[[WikiPage|Label]]` written in
> the Markdown source is TracWiki macro/link syntax and passes through
> unchanged; `markdown_to_tracwiki`'s own link output is always the
> single-bracket `[wiki:WikiPage ...]` form shown above.

> **Note:** Link targets that already carry a TracLink resolver prefix -- `wiki:`, `ticket:`, `milestone:`, `source:`, `attachment:`, `changeset:`, and the rest of Trac's built-in resolvers -- are emitted verbatim, not prefixed a second time. Targets without a prefix (`WikiPage`, `Planning/Phases/Phase01`) get `wiki:` added.

> **Note:** Non-URL-shaped "links" (URL portion contains a `:` that is not a known TracLink resolver, e.g. sentinel tokens like `[auto-pm: state NEEDS_CODE]` or `[label](foo:bar)`) are emitted verbatim as Markdown rather than wrapped as TracWiki wiki links. This keeps machine-readable state markers intact.

**Images:**
```
Markdown:  ![alt](image.png)
TracWiki:  [[Image(image.png)]]
```

**Lists:**
```
Markdown:  - Item 1
           - Item 2
             - Nested

TracWiki:   * Item 1
            * Item 2
              * Nested
```

**Macros:**
```
Markdown:  [[PageOutline]]
TracWiki:  [[PageOutline]]

Markdown:  [[TOC(depth=2)]]
TracWiki:  [[TOC(depth=2)]]

Markdown:  [[SomePage]]
TracWiki:  [[SomePage]]
```

> **Note:** `[[...]]` syntax typed directly in the Markdown source passes
> through unchanged (ticket #19), so a macro keeps working in the TracWiki
> that is stored.

**CamelCase words:**
```
Markdown:  WiFi credentials live in .env.
TracWiki:  !WiFi credentials live in .env.
```

> **Note:** Trac's WikiFormatting auto-links any CamelCase-shaped word
> (two or more capitalized "humps", e.g. `WiFi`, `LoRa`, `PageOutline`) into
> a page-reference attempt, which renders as a broken missing-page link if
> the page doesn't exist. Markdown has no such auto-link concept, so any
> CamelCase-shaped word reaching plain prose is defensively prefixed with
> `!` -- Trac's own escape character -- so it renders as literal text
> (ticket #27). This does not apply inside code spans/blocks, inside a
> link's own display text (a TracWiki link label is never re-parsed for
> WikiFormatting), or inside `[[...]]` / restored macro syntax.

**Trac's inline toggles:**
```
Markdown:  O(n^2) and snake__case__name and it''s and a // b
TracWiki:  O(n!^2) and snake!__case!__name and it!''s and a !// b
```

> **Note:** Trac reads `'''''`, `'''`, `''`, `**`, `//`, `__`, `~~`, `,,` and `^`
> as inline on/off toggles anywhere in prose (superscript, underline, italic,
> ...). Markdown's own emphasis is converted before this, so a token left in
> the text is literal and is prefixed with `!` as well (ticket #294; `~~x~~` is Markdown strikethrough and converts to Trac's `~~x~~`, only an unpaired `~~` is escaped), under the same exceptions
> as CamelCase words (code, a link's label, a bare URL or TracLink, `[[...]]`).
> A Markdown `\*\*stars\*\*` (literal stars) is stored `!**stars!**`.

> **Note:** a literal `!` directly before an emphasis token would be read as
> that escape, so `**Warning!** text` is stored `'''Warning[[span(!)]]''' text`
> (ticket #335). A short link or URL before the `!` goes into the macro with
> it; one that cannot (it holds a `,`, say) keeps the `!`, with a warning.

**Changeset, log and report shapes:**
```
Markdown:  fixed in r12 and r1:3, see {1} and {trac 2}
TracWiki:  fixed in !r12 and !r1:3, see !{1} and !{trac 2}
```

> **Note:** Trac links `r<N>` (changeset or log: `r12`, `r1:3`, `r12/path`)
> and `{N}` (report: `{1}`, `{trac 1}`) anywhere in prose. Markdown has
> neither as syntax, so each is prefixed with `!` (ticket #257): `r` plus digits
> as a whole word (`xr12`, `r12x`, `_r12` and `R12` are not links and stay as
> written), and a `{`, optional letters and spaces, digits and `}`. The same
> exceptions apply as for the toggles (code, a link's label, a bare URL or
> TracLink, `[[...]]`). A `!` typed in Markdown is a literal character, so
> `x!r12` is stored `x!!r12`. Adjacent text pieces mistune splits at an escape
> (`r12\_x` is `r12`, `_`, `x`) are merged before the escapes are applied, so
> `r12\_x` is stored `r12_x` (not a link, no `!`) and `x\{1}` is stored `x!{1}`.

**Bracket shapes** (changeset, log and quoted-target links):
```
Markdown:  x[0] and d['KEY'] and rows\[0\] and Sources:[3] and x:['a']
TracWiki:  x![0] and d!['KEY'] and rows![0] and Sources:[[span()]]![3] and x:[[span()]]!['a']
```

> **Note:** Trac links a numeric bracket (`x[0]`, `x[1:3]`, `[trac 12]`:
> changeset or log, ticket #249) and a quoted one (`d['KEY']`, `["Page"]`:
> wiki page, ticket #241) anywhere in prose, so a shape is prefixed with `!`.
> Inside a link's label both are left as typed: Trac formats nothing there, so
> a `!` shows (`[http://e.com see x!['a'] y]` shows `see x!['a'`, measured on
> Trac 1.6) and the bare shape links nothing. Nothing else is escaped inside
> an escaped shape (`x\['a//b']` is `x!['a//b']`, `x\['wiki:Foo']` is
> `x!['wiki:Foo']`: Trac processes no markup in an escaped bracket token).
> Three routes (ticket #258):
>
> 1. *Directly after a bare `word:`* (`Sources:[3]`, `x:['a']`, `auto_pm:[0]`):
>    Trac's `scheme:target` pattern needs a non-empty target starting with a
>    word character or one of `/?!#@` (not `_`), so it does not take the
>    bracket, which links, and the plain `!` would show
>    (`Sources:![3]`). The shape is written `[[span()]]!` + shape (an empty
>    `<span>`, plain text, no warning). So is a target starting with another
>    character: `x:.[0]` is written `x:.![0]`. Where Trac does take the
>    bracket (`x:a[0]`, `https://e.com/a['b']`, `über:x[0]`: the scheme can
>    start at any ASCII letter in the token) it is left as typed. The token is
>    everything back to the previous whitespace, brackets and parentheses
>    included: `(see a)Sources:[3]` is a bare colon, `f(x)y:a[0]`,
>    `(x:a)['b']` and `x:a|['b']` (a single `|`) are taken, while a `>` or a
>    `||` after the colon ends the target (`<x:a>!['b']`, `x:a||!['b']`). A
>    backslash escape in the token is removed first (`Sources\:[3]` is
>    `Sources:[[span()]]![3]`). A `[[span()]]` marker is not part of a
>    heading's anchor (`## Step:[1]` is `#step1`).
> 2. *A backslash-escaped bracket* (`x\[1]`, `rows\[0\]`, `\['KEY']`):
>    mistune hands the `[` to `text()` as text, which finds the shape in the
>    merged run and escapes it the same way, classified by the text before it
>    in the run. `x\[1]` is stored `x![1]`; `x:a\[0]` is left as it is.
> 3. *A character reference inside the span* (`x[1?a&amp;b]`): decoded, as in
>    other prose: `x![1?a&b]`. A span that decodes to something that is no
>    longer a shape (`d["say &quot;hi&quot;"]`) gets no `!`
>    (`d["say "hi""]`, which Trac does not link).
>
> A `!` typed in Markdown is a literal character, so `x!\['a']` is stored
> `x!!['a']`.

**HTML comments:**
```
Markdown:  <!-- TODO: internal note -->

TracWiki:  {{{#!comment
           TODO: internal note
           }}}
```

> **Note:** Trac escapes the `<` of a comment passed through, so the note
> would be published as visible text (ticket #294). A block comment is
> written as a `{{{#!comment}}}` block, which renders nothing (not
> `#!htmlcomment`, which refuses a body holding `--`); an inline comment is
> dropped, as TracWiki has none. Each is reported in `warnings`, and a
> comment whose body has a stray `}}}` or an unclosed `{{{` line is dropped
> with a warning rather than breaking the block.

---

[Back to Reference Overview](overview.md)
