# CLI Reference

## trac-mcp-server

The `trac-mcp-server` command starts the MCP server. It communicates via stdin/stdout using JSON-RPC 2.0 over the Model Context Protocol. It is designed to be launched by MCP clients (Claude Desktop, Claude Code, etc.), not used interactively.

### Usage

```bash
trac-mcp-server
trac-mcp-server --version
trac-mcp-server --transport http --port 8080   # streamable HTTP instead of stdio
```

### Options

| Option | Default | Description |
|--------|---------|-------------|
| `--url URL` | -- | Override Trac URL (takes precedence over `TRAC_URL` env var) |
| `--username USER` | -- | Override Trac username (takes precedence over `TRAC_USERNAME` env var) |
| `--password PASS` | -- | Override Trac password (takes precedence over `TRAC_PASSWORD` env var) |
| `--insecure` | `false` | Skip SSL certificate verification (development only) |
| `--log-file PATH` | `LOG_FILE`, else YAML `logging.file`, else `$XDG_STATE_HOME/trac-mcp-server/server.log` or `~/.local/state/trac-mcp-server/server.log` (stdio) / none (http); `""` disables | Log file location. An empty value (`--log-file ""` or `LOG_FILE=`) means no log file: stdio then logs to stderr, http to stderr only. The stdio default is created private (directory 0700, file 0600) and rotates at 5 MiB, keeping 3 old files; a path you name is a plain append file, also created 0600. If the default cannot be opened the server prints one `WARNING` line and logs to stderr; a path you name that cannot be opened stops startup |
| `--permissions-file PATH` | -- | Restrict available tools by Trac permissions (see [Tool Architecture](tool-architecture.md#permission-filtering)) |
| `--read-only` | `false` | Expose only tools marked read-only (`readOnlyHint`), on every transport. `ticket_attachment_get`, `wiki_attachment_get` and `wiki_file_pull` are hidden too: they read from Trac but can write a local file. Also settable via `TRAC_MCP_READ_ONLY` env var or `config.yaml` `server.read_only`. Combinable with `--permissions-file` -- a tool must pass both filters. |
| `--transport {stdio,http}` | `stdio` | MCP transport to serve (also settable via `TRAC_MCP_TRANSPORT` or `config.yaml` `server.transport`) |
| `--host HOST` | `127.0.0.1` | Bind host for `--transport http` |
| `--port PORT` | `8080` | Bind port for `--transport http` |
| `--path PATH` | `/mcp` | URL path the MCP endpoint is mounted at, for `--transport http` |
| `--allow-unauthenticated` | `false` | Allow `--transport http` to bind a non-loopback host without an auth token. Dangerous -- exposes Trac credentials to the network. Prefer `TRAC_MCP_AUTH_TOKEN`. |
| `--file-access {local,off}` | `off` for http, `local` for stdio | Whether the file tools may read and write this process's filesystem through `file_path`/`output_path` (see [HTTP Transport](http-transport.md#file-access-file_access)) |
| `--version` | -- | Show the version and the commit the build was made from, then exit: `4.0.0+g<12 hex of the sha>`, with `.dirty` after it when the tree had uncommitted changes at build time, or `4.0.0 (commit unknown)` for an editable install or a source run. |

There is no `--auth-token` flag: it would leak the secret into the process list. Set it via `TRAC_MCP_AUTH_TOKEN` or `config.yaml`'s `server.auth_token`. See [HTTP Transport](http-transport.md) for the full auth and bind-safety rules.

### Configuration

Configuration can come from YAML config files, environment variables, or CLI flags. CLI flags take highest precedence. See [Configuration](configuration.md) for details.

### How It Works

By default the server runs over stdio transport: it reads JSON-RPC requests from stdin and writes responses to stdout. All log output goes to a file (never stdout), so the stdio channel stays clean for MCP protocol messages.

Typical lifecycle:

1. MCP client launches `trac-mcp-server` as a subprocess
2. Server validates Trac connection on startup
3. Server handles MCP tool calls (tickets, wiki, milestones, etc.) until the client disconnects

With `--transport http`, the server instead serves MCP over streamable HTTP (`POST/GET/DELETE` on the configured path) via `uvicorn`, so one long-lived process can serve multiple clients/sessions. See [HTTP Transport](http-transport.md).

### Installation

```bash
pip install .          # installs trac-mcp-server command
pipx install .         # alternative: isolated environment
```

The `trac-mcp-server` command is registered as an entry point in `pyproject.toml`.

---

## trac-convert

The `trac-convert` command is a standalone binary that converts between TracWiki and Markdown formats. It is designed for interactive shell use and Unix pipe composition. Markdown -> TracWiki works without a Trac connection. TracWiki -> Markdown does not: Trac renders the text and `trac-convert` translates the HTML it returns (Trac /trac_mcp_server #210), so it connects to a live Trac instance, as do `--from-wiki`, `--to-wiki`, and `--check-trac`, using the same credentials and config precedence as `trac-mcp-server`. With no Trac configured, TracWiki -> Markdown exits `4` and writes nothing to stdout.

### Usage

```bash
trac-convert --from md --to tracwiki < input.md > output.tw     # stdin → stdout
trac-convert --to tracwiki input.md -o output.tw                 # file → file
trac-convert --from-clipboard --to md                            # clipboard → stdout
trac-convert --to-clipboard input.md                             # file → clipboard
trac-convert --check-trac                                        # verify Trac connectivity
trac-convert --from-wiki MyPage --to md -o my-page.md           # Trac → local file
trac-convert --from-wiki MyPage --to md -o my-page.md --assets images  # ... and its attachments
trac-convert --from-file my-page.md --to-wiki MyPage            # local file → Trac
trac-convert --version
```

### Options

| Option | Default | Description |
|--------|---------|-------------|
| `--from {md,tracwiki,auto}` | `auto` | Source format; `auto` sniffs the input via heuristics |
| `--to {md,tracwiki}` | *(required unless --check-trac or --to-wiki)* | Destination format |
| `FILE` (positional) | stdin | Input file path; omit or use `-` for stdin |
| `--from-file PATH` | -- | Read input from a local file (explicit named alternative to the positional `FILE`). Mutually exclusive with `FILE`, `--from-clipboard`, and `--from-wiki`. |
| `-o, --output FILE` | stdout | Output file path; omit for stdout |
| `--from-clipboard` | -- | Read input from system clipboard instead of stdin/file. On Linux, requires one of `wl-clipboard`, `xclip`, or `xsel` to be installed (tried in that order, based on `$WAYLAND_DISPLAY` / `$DISPLAY`); falls back to `pyperclip`. On headless terminals without a clipboard tool, use `--from-file PATH` or pipe input on stdin instead. |
| `--to-clipboard` | -- | Write output to system clipboard instead of stdout/file. Same Linux tool requirement as `--from-clipboard`. |
| `--heading-anchors {on,off}` | `off` | md→tracwiki only: emit explicit `#slug` anchors on TracWiki headings (silently ignored in tw→md direction) |
| `--flavor {commonmark,chatgpt,gemini}` | `commonmark` | Markdown -> TracWiki only: the Markdown flavour of the source, see [Flavour profiles](format-conversion.md#flavour-profiles). `commonmark` changes nothing; `chatgpt` converts ChatGPT's `\( \)` / `\[ \]` math, favicon citation residue and `utm_*` URL parameters; `gemini` rebuilds a copied Gemini page's code blocks, `•` bullets and `[N] (url)` citations. A flavour implies a Markdown source, so `--from auto` reads the input as Markdown. In any other direction (`--from tracwiki`, `--to md`, `--from-wiki`) a non-default value is a usage error (exit `2`). Ticket bodies are never converted (they are stored as TracWiki), so a paste meant for a ticket goes through `trac-convert --from md --to tracwiki --flavor chatgpt` first and the output is what you post. |
| `--link-map FROM=TO` | -- | TracWiki -> Markdown only (`--from-wiki` and file / stdin / clipboard input): rewrite link targets that start with `FROM` to start with `TO`, longest `FROM` first, split at the first `=`. Repeatable. **Replaces** the configured map (`export.link_rewrites`, `TRAC_MCP_LINK_REWRITES`; see [Configuration](configuration.md#link-rewrites-export)) rather than adding to it. Image sources are never rewritten, an in-page anchor is written `#frag` and never mapped, and the link text is kept. In any other direction it prints one `warning: --link-map has no effect ...` line (suppressed by `-q`). A value with no `=`, an empty `FROM`, or a repeated `FROM` is a usage error (exit `2`). |
| `--assets DIR` | -- | `--from-wiki PAGE --to md` only: download the Trac attachments the page references into `DIR` (created if needed) and point their links at the local files; see [Exporting attachments](#exporting-attachments---assets). Any other use (`--to tracwiki`, `--to-wiki`, no `--from-wiki`, with `--check-trac`) is a usage error (exit `2`), as is a `DIR` that is a file. |
| `--assets-url PREFIX` | -- | With `--assets`: link each saved file as `PREFIX/<path>` (the URL it is served from; `<path>` is the file's path under `DIR`, see [Exporting attachments](#exporting-attachments---assets)) instead of by its relative path from the output file. A usage error (exit `2`) without `--assets`. |
| `-v, --verbose` | -- | Emit `info:` diagnostics to stderr (mutually exclusive with `-q`) |
| `-q, --quiet` | -- | Suppress `warning:` lines to stderr (mutually exclusive with `-v`; does NOT suppress `error:` lines) |
| `--from-wiki PAGE` | -- | Fetch input from a Trac wiki page (source format is TracWiki); to Markdown it translates the page's own rendered HTML, so relative links resolve as Trac resolves them. The page version is read first and the source and the HTML are both read at it, so a save in between cannot pair one version's source with another's HTML; if the version cannot be read, both reads are the latest and a `warning:` line says they were not pinned. Mutually exclusive with `FILE` positional and `--from-clipboard`. |
| `--force` | -- | Convert Markdown exported from Trac (front matter carrying `trac_page`) to TracWiki anyway, stripping that front matter. Without it, that conversion (`--to tracwiki` or `--to-wiki`) exits `1` with `trac-convert: refusing to convert: this Markdown was exported from Trac page 'P' (instance I, version V) and the export is one-way; edit the page as TracWiki (trac-convert --from-wiki P --to tracwiki), or pass --force` and writes nothing, to Trac or to the output. `--from-wiki PAGE --to md` starts its output (stdout, `-o` or the clipboard) with that front matter; text, file and clipboard input never gets any. See [Format Conversion](format-conversion.md#front-matter-on-an-export) |
| `--to-wiki PAGE` | -- | Write output to a Trac wiki page (target format is TracWiki). Refuses, exit `3` and nothing stored, a Markdown conversion that would strip code-block indentation (see [Indentation loss](#indentation-loss-in-code-blocks)), non-empty input in which `--from auto` finds no markup to go by (see [Auto-detection](#auto-detection)), and a page with a broken link (see [Link check on --to-wiki](#link-check-on---to-wiki)). Mutually exclusive with `-o/--output` and `--to-clipboard`. Bypasses the `--to` requirement. |
| `--wiki-comment MSG` | `Updated via trac-convert` | Change comment recorded on the wiki page when using `--to-wiki`. Ignored without `--to-wiki`. |
| `--target-cap N` | `50` | How many cross-instance link targets the `--to-wiki` [link check](#link-check-on---to-wiki) probes, `1` to `500`; a page with more is refused. Any other value is a usage error (exit `2`). Ignored without `--to-wiki`. |
| `--check-trac` | -- | Print resolved Trac config source per field, ping the server, and exit (no conversion performed). |
| `--trac-url URL` | -- | Override Trac URL (default: `TRAC_URL` env var or YAML config). |
| `--trac-username USER` | -- | Override Trac username (default: `TRAC_USERNAME` env var or YAML config). |
| `--trac-password PASS` | -- | Override Trac password (default: `TRAC_PASSWORD` env var or YAML config). Prefer `--trac-password-file` for secrets. |
| `--trac-password-file PATH` | -- | Read Trac password from file (single line, trimmed). Takes precedence over `--trac-password`. |
| `--version` | -- | Show the version and the commit the build was made from, then exit: `4.0.0+g<12 hex of the sha>`, with `.dirty` after it when the tree had uncommitted changes at build time, or `4.0.0 (commit unknown)` for an editable install or a source run. |

### Exit Codes

| Code | Meaning |
|------|---------|
| `0` | Success |
| `1` | Runtime error (I/O failure, clipboard unavailable, mutually-exclusive flag conflict, input that is not valid UTF-8) |
| `2` | Usage error (argparse-emitted: missing required flag, bad choice) |
| `3` | Conversion error (exception raised inside the converter), or `--to-wiki` refusing a Markdown -> TracWiki conversion that would strip code-block indentation (Trac /trac_mcp_server #295); see [Indentation loss](#indentation-loss-in-code-blocks). Also `--to-wiki` refusing non-empty input in which `--from auto` finds no markup to go by (Trac /trac_mcp_server #338); see [Auto-detection](#auto-detection). Also `--to-wiki` refusing a page the [link check](#link-check-on---to-wiki) fails (Trac /trac_mcp_server #318) |
| `4` | Trac error (auth failure, network/timeout, permission denied, page not found, XML-RPC fault, SSL error) — emitted by `--check-trac`, `--from-wiki`, `--to-wiki`, and the rendering step of TracWiki -> Markdown. TracWiki -> Markdown with no Trac configured also exits `4`: the message says to set `TRAC_URL`, `TRAC_USERNAME`, `TRAC_PASSWORD` (or `.trac_mcp/config.yaml`) or pass `--trac-url`, and nothing is written to stdout. When the configuration exists but is invalid (a bad `TRAC_URL`), the message ends with a `  config error: <reason>` line, here and on `--from-wiki`'s "no Trac credentials found" message; when `--from auto` resolved the input to TracWiki, a last line says so and to pass `--from md` if it is Markdown. With `--to-wiki`, nothing was stored; a failure of the write request itself that may have stored the page exits `6` instead. |
| `5` | `--to-wiki` stored the page, but reading back its new version failed. The message on stderr says the page WAS stored; do not retry the write. |
| `6` | `--to-wiki` sent the write and no answer came back (a timeout, a dropped connection, an HTTP 5xx, a reply that is not XML-RPC). The page may be stored: check it before retrying. A TLS failure of the write other than certificate verification (an `https://` URL on a plain HTTP port, for example) exits `6` too (Trac /trac_mcp_server #354). |

### Indentation loss in code blocks

A TracWiki `{{{ }}}` block in input that is converted as Markdown has its body indentation eaten by paragraph handling (Trac /trac_mcp_server #68). With `--to-wiki`, `trac-convert` refuses such a conversion before anything is written: nothing is written to Trac, stderr gets `trac-convert: refusing to store: ...` naming each loss and a hint, and the exit code is `3`. The refusal is printed even under `--quiet`; other warnings from the same run (a list item split, say) are printed after it unless `--quiet`. With `--flavor`, the hint also says to drop `--flavor`, since a flavour forces a Markdown source and `--from tracwiki` is rejected beside it (exit `2`). To store the file anyway, pass `--from tracwiki` (stored verbatim, no conversion) or rewrite the block as a Markdown fence. There is no `--force` override: `--force` waives a different refusal (Markdown exported from Trac), and `wiki_file_push` has none either.

To stdout, `-o FILE` and `--to-clipboard` the same conversion still exits `0` and prints a `warning:` line, since the caller still holds the input. Every Markdown -> TracWiki conversion also warns (never refuses) where a list item continues after its nested list (#125); `preview-checks: allow list_item_split` in the source opts out.

### Link check on --to-wiki

Before it stores a page, `--to-wiki` runs the link check the MCP write tools run (see [Write gate](configuration.md#write-gate); Trac /trac_mcp_server #318) on the TracWiki it is about to store, whatever the source (`--from tracwiki` and `--from-wiki X --to-wiki Y` included).

- **Refused**: nothing is stored, the exit code is `3`, and stderr gets `trac-convert: refusing to store wiki page <PAGE>: link check failed` followed by the findings, also under `--quiet`. The conversion warnings follow unless `--quiet`. A page with more cross-instance targets than the cap is refused too: raise it with `--target-cap N`.
- **Opt-out**: a `preview-checks: allow <code>` line in the page, as for the MCP tools.
- **Advisory findings**: printed as `warning:` lines, hidden by `--quiet`; they never refuse the page.
- **The check could not run** (Trac could not render the text): the page is stored, and a `NOTE:` line says it is unchecked, also under `--quiet`.
- **Switched off** (`TRAC_WRITE_GATE=0`, or `write_gate: false` in the config file): the page is stored, and a `NOTE:` line says it was not link-checked, also under `--quiet`.
- **Known gap**: a `prefix:PageName` link written without `wiki:` (`missing_intertrac_realm`) is not reported: that check needs the daemon's list of instances.
- **A new page that links to itself** is refused, as by the MCP write tools: the page does not exist yet when its links are checked. Opt out with `preview-checks: allow missing_local_target`, or store the page first without that link. A link to a heading of the same page is fine.

The notes and warnings are not printed when the write itself failed (exit `4`).

### Auto-detection

When `--from auto` is used (the default when omitted), the format is detected by `converters.common.detect_format_heuristic`. Code fences are redacted before the heading checks. A TracWiki heading at line start (`= Heading =`) means TracWiki. Otherwise a Markdown `#` heading means Markdown. Otherwise the count of `**`, ```` ``` ```` and `](` is weighed against the count of `'''`, `{{{` and `[[`: the input is Markdown only when its count is higher, and TracWiki otherwise, a tie included. Input with no heading and both counts zero (plain prose) is read as TracWiki, so it passes through unconverted to `--to tracwiki`, and a `warning:` line says so: "--from auto found no Markdown or TracWiki markup to go by and read the input as TracWiki; pass --from md if it is Markdown". `-q` suppresses it, and `--from`, `--from-wiki` or a non-default `--flavor` never print it. `--to-wiki` does not store such input: it exits `3` with `trac-convert: refusing to store: --from auto found no Markdown or TracWiki markup to go by; pass --from md or --from tracwiki`, also under `-q`, in place of that warning, and does not contact Trac. So plain prose must be stored with `--from tracwiki` (or `--from md`). Empty input exits `4` instead (`Content cannot be empty`). On ambiguous input, prefer the explicit `--from` flag. Detection runs before Trac is contacted, so input that resolves to Markdown never needs a connection.

### Examples

```bash
# Convert Markdown to TracWiki (stdin → stdout)
trac-convert --from md --to tracwiki < README.md > README.tw

# Convert a TracWiki file to Markdown (Trac renders it; needs a Trac connection)
trac-convert --from tracwiki --to md notes.tw -o notes.md

# Clipboard in, clipboard out
trac-convert --from-clipboard --to tracwiki --to-clipboard
```

Supports stdin/stdout pipes, file I/O, and system clipboard on Linux, macOS, and Windows (via `pyperclip`).

### Trac Wiki I/O

`--from-wiki` and `--to-wiki` read and write Trac wiki pages directly via the same `TracClient` and config precedence as `trac-mcp-server` (CLI `--trac-*` > env `TRAC_*` > `.trac_mcp/config.yml`).

```bash
# Verify connectivity: prints resolved config source per field and pings the server
trac-convert --check-trac

# Fetch a Trac wiki page, convert to Markdown, save locally
trac-convert --from-wiki MyPage --to md -o my-page.md

# One-liner Trac → clipboard for quick reference lookup
trac-convert --from-wiki ReleaseNotes --to md --to-clipboard

# Push a Markdown file back to Trac
trac-convert --from-file notes.md --to-wiki MyPage --wiki-comment "Edited via CLI"

# Edit a page as TracWiki, not Markdown (the Markdown export is one-way):
# fetch the source, edit it locally, then push it back
trac-convert --from-wiki MyPage --to tracwiki -o my-page.tw
# (edit my-page.tw)
trac-convert --from tracwiki --from-file my-page.tw --to-wiki MyPage
```

Auth setup: use an existing `.trac_mcp/config.yml` (the same file `trac-mcp-server` uses) or supply ad-hoc flags — `--trac-url`, `--trac-username`, `--trac-password-file ~/.trac_pass` (prefer `--trac-password-file` to keep secrets out of shell history).

On failure, `trac-convert` exits with code `4` and writes a classified error message (page-not-found, permission-denied, timeout, SSL, connection, generic) to stderr; a failed render of TracWiki -> Markdown is reported the same way, with the action `wiki render`. See [Configuration](configuration.md) for the full auth and config precedence rules.

### Exporting attachments (`--assets`)

Trac renders an attachment as an absolute URL, so an exported page still shows its images from Trac: `[[Image(x.png)]]` exports as `[![alt](https://host/inst/raw-attachment/wiki/PAGE/x.png "title")](https://host/inst/attachment/wiki/PAGE/x.png)`, and Trac's HTML (`trac-mcp wiki-pull --format html`) has the same two URLs as `<a href>` and `<img src>`. `--assets DIR` (on `trac-convert --from-wiki ... --to md` and on `trac-mcp wiki-pull`, Markdown or HTML) downloads the attachments the exported text references into `DIR` and rewrites those links, so the page can be published without Trac. It is for a blog or static site: the images land under the site's `static/` directory and the page links to them.

- **What is downloaded.** A URL counts when it sits where a URL goes (a Markdown link or image target, an `<autolink>`, a quoted `src` or `href` attribute; in Markdown, a backslash-escaped `\<img src="...">` tag or `\](URL)`, which is how the exporter writes literal text, is not one) and its path is `<instance>/raw-attachment/<realm>/<parent>/<file>` or `<instance>/attachment/...` with realm `wiki` or `ticket`, on **this** instance. When the instance has a path (`/proj`), the scheme and host are ignored (Trac's base URL can name another host or port than the one the command connects to), so absolute and root-relative URLs both match. An instance served from the root has no path to tell its URLs from another Trac's, so there an absolute URL matches only on the instance's own host (the hostname alone: scheme and port are ignored); a root-relative URL always matches. A URL with a `?query` or `#fragment` is left alone, and an external URL never matches. A wiki parent may contain `/`. A page name or file name that is empty, `.` or `..`, or holds a backslash, a `:` or a NUL, is not an attachment reference (it could not be a file name everywhere), and a ticket number must be ASCII digits. Each attachment is fetched once; its `attachment` and `raw-attachment` URLs become the same local link. URLs that have an attachment's path shape (`/raw-attachment/(wiki|ticket)/...` or `/attachment/(wiki|ticket)/...`) but are not under the instance path (Trac behind a proxy whose base path differs from the one the command knows, or a `link_rewrites` rule that moved them) are left untouched and reported in one warning (`N attachment-like URLs did not match instance path '/proj' (Trac behind a proxy with another base path, or a link_rewrites rule moved them); left as they are`) that gives their number and the instance path they were compared with; another host's URL is not counted where the host decides (an instance served from the root), since a link to another Trac is expected.
- **Never in code.** A URL inside code is text about a URL: it is neither fetched nor rewritten. In Markdown that is a fenced code block (``` or `~~~`, closed by a fence of the same character and at least the same length; one never closed runs to the end), an inline code span (a backtick run closed by a run of the same length), and the content of a raw HTML `<pre>`, `<code>`, `<script>`, `<style>` or `<textarea>` (a backslash-escaped `\<pre>`, which is how the exporter writes a literal tag in prose, opens nothing); in HTML, the content of those elements. Indented code blocks are not recognised: the exporter always fences.
- **Local paths.** One path per attachment, decided by the attachment alone and never by which others the page has or which were found: a wiki attachment is `DIR/<page path>/<file>`, the page path's segments being directories, and a ticket attachment is `DIR/ticket-<N>/<file>`. Page `blog/my-post` with `x.png` is saved as `DIR/blog/my-post/x.png`, ticket 42's `log.png` as `DIR/ticket-42/log.png`, so two pages with a `diagram.png` never meet. The directories between are created. A file already at the path with different bytes is overwritten (it is the same attachment, updated); one with identical bytes is left alone. The one exception is a clash: two attachments with one path, two paths that differ only in letter case (`Diagram.png` and `diagram.png` of one page; a case-insensitive file system cannot keep them apart), or a file where another needs a directory, cannot both be saved, so the first in the page is saved and the later one keeps its original URLs, with a warning that says which kind it was. A wiki page literally named `ticket-5` and ticket #5 share the directory `DIR/ticket-5/`, so a file of one name on both is such a clash ("wiki page 'ticket-5' and ticket #5 both map to ticket-5/x.png; keeping the first").
- **The links.** Without `--assets-url` a link is the relative path from the output file's directory (the current directory for stdout or the clipboard) to the file, with `/` separators and percent-encoding, e.g. output `content/posts/x.md`, `DIR` `static/images` and page `blog/my-post` give `../../static/images/blog/my-post/x.png`. The output is written to its real place, so when it is a symlink the directory the link points into is the one the links are relative to (`work/out.md -> ../site/page.md` is written as `site/page.md`, and its links start from `site/`). With `--assets-url PREFIX` it is `PREFIX` (any trailing `/` dropped), then the path's segments, each percent-encoded, whatever the paths on disk: for a blog, `--assets static/images --assets-url /images` saves page `blog/my-post`'s `x.png` as `static/images/blog/my-post/x.png` and links it `/images/blog/my-post/x.png`. A bare `<URL>` autolink becomes `[<file>](<link>)`, because a relative link is not an autolink.
- **All or nothing.** Every attachment is written to a temporary sibling of its final file (`.<name>.tmp-<random>`, in the same directory) as soon as it is fetched, so payloads are not all held in memory, and the output file is written the same way last. Only then is everything renamed into place, the assets first and the output last. A fetch that fails for any reason except "not found" or "too large" (a permission error, the server or network down), or a write that fails, stops the command with every temporary file and every directory made for them removed, so `DIR` and the output are exactly as they were (exit `4` for a failed fetch and `1` for a failed write with `trac-convert`; with `trac-mcp` exit `1` when the server answered with an error or a write failed, `3` when the call itself failed). A failure in the renames themselves cannot be undone for the files already moved; the error says how many were. Before the page is pulled (so before anything is fetched or written) the output path is checked: one that is a directory, or whose real directory (after following a symlink, even a dangling one) is missing or unwritable, is an error (exit `2`), and no directory is made for it. The planned asset paths are checked once the attachment is fetched (a fetch only reads) and only for an attachment that will be written, so a path where a missing, too-large or clashing attachment would have gone is no obstacle; nothing has been renamed into place by then, and the temporary files and directories made so far are removed: an existing file where a directory is needed (page `blog` has an attachment `my-post`, then page `blog/my-post` is exported), a target that is an existing directory, and an output file that is, is inside, or is where a directory of, a planned attachment's path (`-o img/P/a.png --assets img`) are errors (exit `2`), as is a `DIR` that is a file. The temporary name is cut to at most 60 bytes of the file name, at a character boundary, so a long name of multi-byte characters still fits the file system. A missing attachment is a warning (`attachment 'c.png' of wiki page 'P' was not found; its links are left as they are`): its original URLs stay, and the exit is still `0`. So is one the server refuses for its size (`trac-mcp` moves attachments inline, bound by the server's `max_inline_bytes`; the warning names the attachment and the limit): its URLs stay and the report counts it. `trac-convert` talks to Trac directly and has no such limit. An image whose attachment does not exist (`[[Image(gone.png)]]`) has no attachment URL: Trac renders its placeholder icon, `<instance>/chrome/common/attachment.png`, instead. Those are counted and warned about (`1 image on the page names an attachment that does not exist: Trac shows its placeholder icon (…/chrome/common/attachment.png) instead; left as it is`); the text is not changed, the exit stays `0` and the report's "missing" count does not include them (Trac /trac_mcp_server #354).
- **Report.** One line on stderr, `Saved N attachments to DIR (M unchanged, K missing)`: `N` counts every attachment now in `DIR` and `M` of them were already there with the same bytes. When the server refused any for size it reads `(M unchanged, K missing, S too large)`. With `trac-convert` it is an `info:` line and, like the warnings, `-q` suppresses it.
- **`link_rewrites` still runs first and is not touched.** `--assets` acts on whatever is still in Trac's attachment form afterwards. A [link-rewrite](configuration.md#link-rewrites-export) rule whose `FROM` covers the attachment links (the wrapping `attachment/` link) wins for those links: they are rewritten to its `TO` and never downloaded for themselves. Image sources are never rewritten by a map, so the images are still localised, which is the point.
- **Not for TracWiki.** A TracWiki export names attachments, not their URLs, so `--assets` with `--format tracwiki` or `--to tracwiki` is a usage error. The MCP tools do not take it.


### Installation

```bash
pip install .          # installs trac-mcp-server, trac-convert and trac-mcp
pipx install .         # alternative: isolated environment, all three available
```

All three entry points are registered in `pyproject.toml` under `[project.scripts]`.

---

## trac-mcp

`trac-mcp` moves files between **your** machine and a `trac-mcp-server` reached over HTTP. The server's file tools cannot see your filesystem when the server runs elsewhere, and over http they refuse paths by default ([File Access](http-transport.md#file-access-file_access)). `trac-mcp` reads and writes the local file itself and calls the same tools with their inline forms, so:

- the bytes never pass through a model's transcript -- an agent runs it as a shell command;
- the write keeps everything the server does: the caller's Trac identity, Markdown conversion, the indentation guard and the link gate.

Unlike `trac-convert --to-wiki`, which talks XML-RPC to Trac directly with local Trac credentials, `trac-mcp` needs only the MCP endpoint and a bearer token.

### Usage

```bash
trac-mcp wiki-push PAGE FILE [--format auto|markdown|tracwiki] [--flavor commonmark|chatgpt|gemini] [--comment TEXT] [--keep-frontmatter] [--force] [--encoding CODEC] [--base-version N]
trac-mcp wiki-pull PAGE FILE [--format markdown|html|tracwiki] [--page-version N] [--link-map FROM=TO ...] [--assets DIR [--assets-url PREFIX]]
trac-mcp attach-put (--ticket N | --page PAGE) FILE [--filename NAME] [--description TEXT] [--replace]
trac-mcp attach-get (--ticket N | --page PAGE) NAME FILE
trac-mcp detect-format FILE        # runs locally, no server call
trac-mcp ticket-comment TICKET FILE [--reply-to N] [--base-ts TS]
trac-mcp ticket-comment-edit TICKET CNUM FILE [--base-ts TS] [--expect-file PATH]
trac-mcp ticket-describe TICKET FILE [--base-ts TS]
trac-mcp ticket-create --summary S --description-file FILE [--type T] [--component C] [--keywords K] [--owner O] [--priority P] [--milestone M]
trac-mcp ticket-pull TICKET FILE [--comment N]
```

The five `ticket-*` commands move ticket bodies. The file is read as UTF-8 and sent **verbatim** as TracWiki -- no format detection and no conversion -- and an empty or whitespace-only file is a usage error (exit 2). Standard input is read as bytes, so `-` keeps CRLF line endings exactly as a file path does. The 10000-character limit (the server's) applies to adding a comment: `ticket-comment` refuses a longer body with exit 2 before connecting. `ticket-describe` and `ticket-comment-edit` have no such limit, so a long body belongs in the description, in an edit of an existing comment, or split across comments.

- `ticket-comment` prints `Added comment N to ticket #T`; `N` is read back from the ticket's changelog, never counted. If it cannot be determined (the read-back failed, or the stored body differs from the sent one) the command exits **4**, not 1: the comment *was* stored, so do not retry the write. Exit 1 always means nothing was stored.
- `ticket-comment` and `ticket-describe` lock optimistically: they read the ticket's `_ts` just before writing and pass it as `base_ts`, so a change in between is refused with `version_conflict` (exit 1) instead of overwritten. `--base-ts TS` supplies the token yourself and skips that read.
- `ticket-comment-edit` replaces comment `CNUM` of the ticket from `FILE` (`-` for stdin; `FILE` and `--expect-file` cannot both be `-`, exit 2), so a long comment can be corrected in place without re-typing it inline. It locks like `ticket-comment` (`--base-ts TS`, else the ticket's `_ts` read just before the write; a stale token is `version_conflict`, exit 1). `--expect-file PATH` refuses unless the comment's stored body equals that file (compared with CR and CRLF folded to LF on both sides, since Trac stores LF, so a CRLF file this command pushed works as the next `--expect-file`; an empty file matches an empty comment), which covers an edit made in the web UI since you read it: on a difference it exits 1, stores nothing, and prints the byte offset of the first difference and both lengths, never the bodies (a missing comment `CNUM` is exit 1 too). After the write the command reads the comment back and prints `Stored comment N matches the text sent, byte-for-byte` (exit 0), or says it matches the text sent with line endings folded to LF (Trac stores CR and CRLF as LF; also exit 0). If the stored text differs from the file, or the read-back itself failed, the edit *was* stored: it prints the byte offset and lengths (never the bodies) and exits **4**, so do not retry blindly. Unlike `ticket-comment`, an edit has no 10000-character limit (that limit applies only to adding a comment), so a 30 KB comment is sent as is. The previous text stays readable with `ticket_comment_history`.
- `ticket-create` prints the server's `Created ticket #N: ...` line. When the create timed out although the ticket was created (`timeout_ticket_created`), it prints the server's message and exits **4**, not 1: do not retry. When the create got no answer and the ticket was not found or could not be looked for (`timeout_not_created`, `write_outcome_unknown`), it exits **5**: search for the ticket before creating it again. The other writing commands exit **5** on `write_outcome_unknown` too (Trac /trac_mcp_server #360).
- `ticket-pull` writes the stored description (or comment `N`) to `FILE` (`-` for stdout) byte for byte, so `cmp` against the pushed file holds.

`wiki-push` exits **4**, not 1, when the page was stored but its new version could not be read back afterwards (the server reports `readback_failed`): do not retry the push. Exit 1 means nothing was stored. When the server got no answer to its write (`write_outcome_unknown`), `wiki-push` exits **5** and prints the server's message: check the page before retrying.

When the server reports `possible_overwrite` (the page was updated but reads back as a version other than the one after the version the push was based on, so another write most likely landed just before it and was replaced), `wiki-push` prints a `trac-mcp: warning: possible overwrite ...` line on stderr naming the versions in between, and still exits **0**: the page was stored, and a non-zero code would invite a retry that writes it again. Inspect those versions with the `wiki_diff` tool.

`wiki-pull` writes what the tool returns, so a Markdown pull starts with YAML front matter (`title`, `source`, `trac_instance`, `trac_page`, `trac_version`, `exported`; see [Format Conversion](format-conversion.md#front-matter-on-an-export)). `wiki-push` of that text is refused by the server (a `validation_error`, exit 1, nothing stored) unless you pass `--force`, which is sent as `force: true` (only when given). Against a daemon that predates the guard `--force` fails with `the server does not know --force: it predates the exported-Markdown guard ...` (exit 1): such a daemon does not refuse the push either, so deploy it or push without `--force`. Deleting the front matter by hand defeats the guard; that is accepted.

`wiki-push --flavor chatgpt|gemini` converts text pasted from a ChatGPT answer or a copied Gemini page (see [Flavour profiles](format-conversion.md#flavour-profiles)). A flavour implies a Markdown source: with the default `--format auto` the command sends `format="markdown"` (so even text from stdin, which has no filename to detect from, converts), and `--format tracwiki` is a usage error (exit `2`, nothing sent). `flavor` is sent only when it is not the default. Against a daemon that predates flavour profiles (Trac /trac_mcp_server #216) the call fails with `the server does not know --flavor: it predates Markdown flavour profiles ...` (exit 1, nothing written): deploy it, or convert locally with `trac-convert --flavor ...` and push the result with `--format tracwiki`. The `ticket-*` commands take no `--flavor`, since they never convert: convert the paste with `trac-convert --flavor ...` and post the output.

`wiki-push --base-version N` (Trac /trac_mcp_server #292) is the version the file was pulled at (`wiki-pull` prints it as `(version N, ...)`), sent as `base_version` (`N` below 1 is a usage error, exit `2`, nothing sent): if the page is at another version, or does not exist, the push is refused with `version_conflict` (exit 1, nothing stored) -- pull again, merge, and push with the new version. Without it the push is based on whatever version is current at push time, so an edit made since you pulled the file is overwritten. A `--format tracwiki` pull reads the page's version first and the source at that version, so the number it prints is the source's own. Against a daemon that predates it the call fails with `the server does not know --base-version: it predates the push's base version ...` (exit 1, nothing written): deploy it, or push without `--base-version`.

`wiki-push --encoding CODEC` (Trac /trac_mcp_server #245) decodes FILE, or stdin read as bytes with `-`, strictly as that Python text codec (`cp1251`, `latin-1`, ...) instead of detecting it, and sends the decoded text as `content`. It sends no `encoding` argument, so it works against a server that predates the parameter. An unknown or non-text codec (`base64`, `rot13`) or bytes that do not decode are a usage error (exit `2`, naming the codec and byte offset, never the content) and nothing is sent; with the flag the `decoded as ..., not UTF-8` warning is not printed. Whatever the flag, one leading U+FEFF (a byte-order mark) is dropped from the decoded text, for a file and for stdin alike, in `wiki-push` and in the `ticket-*` body commands (not from a `--expect-file`, which is compared with the stored comment verbatim). Stdin is read as bytes, like a file, so CRLF is kept. Only `wiki-push` takes `--encoding`.

Against a server whose permissions file lacks `TICKET_VIEW`, `--format markdown` and `--format html` (and the default, `markdown`) are refused with `permission_denied`: use `--format tracwiki` (Trac /trac_mcp_server #321).

`wiki-pull` prints each warning the server returns for the pull (what the Markdown translation passed through as HTML or dropped, or that the page version could not be read so the reads were not pinned to one version) as a `trac-mcp: warning: ...` line on stderr after writing the file, and still exits **0**.

`wiki-pull --link-map FROM=TO` (repeatable, split at the first `=`) is sent as the `link_rewrites` argument of `wiki_file_pull` and **replaces** the map for that pull. Without it, `wiki-pull` reads `export.link_rewrites` -- that key only, nothing else of the config, and not the `TRAC_MCP_LINK_REWRITES` variable -- from the config file it finds on **this machine** (`.trac_mcp/config.yml` / `.yaml` in the working directory, or the global ones; see [Configuration](configuration.md#configuration-file)) and sends that. If no config file has the key, it sends nothing and the **daemon's** configured map applies. The rewrite map is a publishing choice, so it is kept with the person exporting rather than in the daemon's config. A local config file that cannot be read, or whose `export` section is invalid, is a usage error (exit `2`, one `trac-mcp: wiki-pull: ...` line naming the problem) and nothing is pulled; `--link-map` bypasses the file, and `--format tracwiki` never reads it (and `--link-map` with it prints a `no effect` warning and sends nothing); `--format html` reads it as Markdown does. `--format html` writes Trac's own render as a complete minimal HTML document (no conversion, no CSS) with the `href` of each link rewritten: an in-page anchor (a `[[PageOutline]]` entry, `[#Heading x]`) becomes `#Heading` even with no map, and the map applies to the other links; everything else, image sources included, is Trac's render byte for byte. A daemon that predates this (#219) ignores the map for `html`, and `wiki-pull` then prints `the server did not confirm the link map was applied`. Links only: image sources are never rewritten, and an in-page anchor is written `#frag` and never mapped. See [Link rewrites](configuration.md#link-rewrites-export).

`wiki-pull --assets DIR [--assets-url PREFIX]` downloads the attachments the pulled page references into `DIR` and rewrites their links, for `--format markdown` and `--format html` (with `--format tracwiki` it is a usage error, exit `2`); the rules, the layout and the report are those of [`trac-convert --assets`](#exporting-attachments---assets). The attachments are fetched with the server's `wiki_attachment_get` and `ticket_attachment_get` tools, as `attach-get` does, on the same `--instance`, all over one MCP session; the page's own instance (the result's `instance`, else the front matter's `trac_instance`) says which URLs are this instance's. `--link-map` and `export.link_rewrites` run on the server before this, so a rule that covers the attachment links wins for them; images are never mapped and are still localised. Nothing is written if any fetch or write fails (exit `1`, as for an error from the server).

The server's write-time link gate and notes apply to all three writes, as for the equivalent MCP tools.

`FILE` may be `-` for stdin or stdout. From stdin `wiki-push` has no filename to detect a format from, so the text is stored as TracWiki unless you pass `--format markdown`. Global options go before the subcommand: `trac-mcp --instance /bcs wiki-push ...`.

### Examples

```bash
trac-mcp wiki-push Docs/Design design.md          # Markdown is converted on the way in
trac-mcp wiki-pull Docs/Design design.md
trac-mcp wiki-pull Docs/Design design.md --assets static/images --assets-url /images   # also saves the page's attachments, relinked
trac-mcp attach-put --ticket 42 trace.bin
trac-mcp attach-get --page Docs/Design diagram.png diagram.png
trac-mcp ticket-comment 42 note.wiki              # TracWiki body sent verbatim; prints the new comment number
trac-mcp ticket-comment-edit 42 3 note.wiki       # replace comment 3 from a file, verified byte for byte; --expect-file OLD guards a web edit
trac-mcp ticket-describe 42 body.wiki             # replace the description, locked against concurrent edits
trac-mcp ticket-create --summary "Title" --description-file body.wiki
trac-mcp ticket-comment 42 note.wiki --dry-run    # run the link check only; exit 0 passed, 1 refused, 6 unchecked
trac-mcp ticket-pull 42 body.wiki [--comment N]   # description (or one comment) back, byte for byte
```

`--dry-run` (Trac /trac_mcp_server #256) on `ticket-comment`, `ticket-describe`, `ticket-comment-edit`, `ticket-create` and `wiki-push` sends `dry_run: true`: the server runs the write's preconditions and its link gate and stops before writing, so nothing is stored and the CLI skips every read-back (the new comment number, the stored comment, the new page version). The reads before the write, such as the `_ts` lock token, still happen. The exit code says what the check found: `0` it passed (the result text goes to stdout), `1` the server refused it, printed as a refusal is: `link_check_failed`, or any other refusal the write would give that a read can answer (`version_conflict` for a stale `--base-ts` or `--base-version`, `validation_error` for an over-long comment), `6` it did not run, `3` the connection failed. Exit `6` is `link_check: "unchecked"` (the daemon's gate is off, or could not render the text) and also a daemon that predates `dry_run`; it is deliberately not `0`, so a script that gates a write on a dry run never reads "not checked" as "clean". A pass says only that the link check passed, not that the write would succeed (a change that lands after the check, a permissions problem or a server-side validation can still refuse it).

It connects with the nearest `.mcp.json` entry (or `--url`); see [Connecting](#connecting). What each exit code means for a write, and which are safe to retry, is in the [Exit Codes](#exit-codes-1) table. The server's file tools and their `file_access` setting are in [File Access](http-transport.md#file-access-file_access).

### Connecting

| Option | Description |
|--------|-------------|
| `--url URL` | MCP endpoint, e.g. `http://192.0.2.10:8091/mcp` |
| `--server NAME` | `.mcp.json` entry to use (default `trac-http`) |
| `--token-env NAME` | Environment variable holding the bearer token |
| `--instance PATH` | Trac instance, e.g. `/auto_pm` (default: the server's) |
| `--version` | Show the version and the commit the build was made from, then exit: `4.0.0+g<12 hex of the sha>`, with `.dirty` after it when the tree had uncommitted changes at build time, or `4.0.0 (commit unknown)` for an editable install or a source run. |

Without `--url`, `trac-mcp` uses the nearest `.mcp.json` from the working directory up: that entry's `url` and its `Authorization: Bearer ...` header, with `${VAR}` and `${VAR:-default}` expanded from the environment exactly as Claude Code expands them, but only when that `.mcp.json` is listed in the trust file (below); a literal `url` or token needs no trust. A project `.mcp.json` that uses `${TRAC_MCP_AUTH_TOKEN}` has to be listed once. Run from a project directory, it therefore connects as the same identity the project's MCP session uses, with no extra setup. Failing both, it reads `TRAC_MCP_URL` and `TRAC_MCP_AUTH_TOKEN`. A variable named with `--token-env` must be set; if the default `TRAC_MCP_AUTH_TOKEN` is unset, `trac-mcp` says that it is sending no token. An HTTP failure is reported by status, e.g. `HTTP 401 Unauthorized -- the bearer token was missing or rejected`.

Four rules bound which `.mcp.json` is used, which command it may run and which variables it may expand, because a cloned tree's `.mcp.json` is somebody else's file:

- **Search bound.** The search checks each directory from the working directory upward and stops after the first one that holds a `.git` (a directory, or the file of a linked worktree) or is your home directory, whichever comes first. A file above a project root or above `$HOME` is never used. From a directory outside home with no `.git` on the way, it still walks up to `/`.
- **File check (POSIX).** Once the file has an entry for the server you asked for, it is refused (exit 3, naming it and the reason) unless you own it and neither group nor others can write it (`chmod go-w`); a file with no such entry is not checked, and the run falls through to `TRAC_MCP_URL`. The file is opened once and the check and the read use that descriptor. A symlink is checked on its target.
- **The file in use.** When the endpoint comes from an `.mcp.json`, `trac-mcp: using <path> (server <name>)` is printed to stderr once per run. It is not printed for `--url` or `TRAC_MCP_URL`.
- **`headersHelper` and `${...}` need a trust file.** The file `${XDG_CONFIG_HOME:-~/.config}/trac-mcp/trusted-helpers` (a relative `XDG_CONFIG_HOME` is ignored; it has to pass the same file check) gates two things. Running a `headersHelper`: it is a shell command, so a cloned tree's `.mcp.json` could otherwise run a command as you the first time you ran `trac-mcp` in it. Expanding `${VAR}` or `${VAR:-default}` in the entry's `url` or its static `Authorization` header: the value is read from your environment and sent to that file's own server, so a cloned tree's file could otherwise send your exported secrets there. Both need the `.mcp.json` to be a file listed there. Otherwise `trac-mcp` exits 3 without running anything, expanding anything or sending a request, and one refusal names every reason the file needs trust (the helper, the `url`, the `Authorization` header) with the exact line to add; the trust file is read once. The same line covers all of them. Entries whose `url` and `Authorization` header are literal and that have no helper need no trust (other headers are never read). `--token-env` skips the helper and the static header (so a `${...}` in the header is not checked), but not a `${...}` in the `url`. A file with a helper must be trusted anyway, so a `${...}` in its static `Authorization` is checked even though the helper's own `Authorization` replaces it. Helper only: it runs in the directory of the file that was trusted, so a symlinked `.mcp.json` does not run the scripts of the tree the link sits in.

The trust file holds one path per line: absolute, or starting with `~` for your home directory. Files are compared by identity (device and inode), so a symlink or hard link to a listed file is that file. Blank lines and lines starting with `#` are ignored, and surrounding whitespace is stripped. Any other line (a relative path, or one that cannot be resolved) is ignored with a `trac-mcp: warning:` line on stderr naming it:

```
# read 2026-11-22: the helper runs `pass show trac/token`
/path/to/myproject/.mcp.json
```

Create it once with `mkdir -p ~/.config/trac-mcp && chmod 700 ~/.config/trac-mcp`, then append the line the refusal printed, and `chmod 600` the file.

**What the trust file does not cover.** An untrusted file's literal `url` still receives the request: it sees the page body you push, and its own literal token if it has one. And `--token-env NAME` sends the variable you name to the `url` of whichever `.mcp.json` the search found, trusted or not, because you named that variable yourself. Run `trac-mcp` only in a tree whose `.mcp.json` you trust, and check the `trac-mcp: using <path> (server <name>)` line on stderr to see which file it picked.

### Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | The server answered with an error (the message is printed to stderr) |
| 2 | Usage error, or a local file problem |
| 3 | No endpoint, a missing token variable, an `.mcp.json` or trust file that fails the file check, a `headersHelper` that is not trusted, an `.mcp.json` whose `url` or `Authorization` header uses `${...}` but is not trusted, or a transport/HTTP failure (e.g. 401) when no write had been sent in the run (every read command), or when the write's own request was refused with HTTP 401, 403, 404 or 413 (not processed, so nothing was stored) |
| 4 | The write WAS stored, but reading it back failed: a `ticket-comment` whose number could not be determined, a `ticket-comment-edit` whose stored text could not be read back, a `wiki-push` whose new page version could not be read, or a `ticket-create` whose new ticket number could not be read from the result. Also a `ticket-create` whose create timed out although the ticket was created (`timeout_ticket_created`, Trac /trac_mcp_server #334). Do not retry the write |
| 5 | A write was sent and the run then failed with something other than one of the exits above: no answer came back (a dropped connection, a timeout, an HTTP 5xx from a proxy) or the answer could not be reported (a closed pipe). The server may have stored it. Check the ticket or page before retrying. Once a write has been sent, every such failure in the run is exit 5, whatever call it was in. Also any command the server answered with `write_outcome_unknown`, its write to Trac having got no answer (Trac /trac_mcp_server #354, #360), and a `ticket-create` answered with `timeout_not_created`, since the ticket only most likely was not created |

| 6 | `--dry-run` only: the link check did not say it passed. The daemon's gate is off or could not run on the text (`link_check` is `unchecked`: not verified clean), or the daemon predates `dry_run` and refused it as an unknown argument (the message is `trac-mcp: server does not support --dry-run: ...`). Nothing was stored |

Exit 1 means the server answered with an error, so nothing was stored (`write_outcome_unknown` and `timeout_not_created` are exit 5, and a `ticket-create` answered with `timeout_ticket_created` is exit 4). Exit 3 means no write was sent in the run, or the write's request was refused outright (401, 403, 404, 413), so a retry cannot write twice. Exit 4 and exit 5 both mean a write may be stored (4: it was, and only the read-back failed or the create timed out; 5: no answer came back), so neither is safe to retry blindly. Exit 6 only ever comes from `--dry-run`, which stores nothing; so does a transport failure during one, which is exit 3, never 5.

### Installation

Installed with the package, next to `trac-mcp-server` and `trac-convert`:

```bash
pip install .          # or: pipx install .
```

---

[Back to Reference Overview](overview.md)
