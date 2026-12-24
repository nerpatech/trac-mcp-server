"""Wiki file tool handlers for MCP server.

This module defines MCP tools for file-based wiki operations: push local files
to Trac wiki pages, pull wiki pages to local files, and detect file formats.

Each tool takes its text either inline (``content``) or, only where the
server's ``file_access`` is ``local``, as a path on the server's own
filesystem -- see ``file_io`` (ticket #111).
"""

import logging
import re
import xmlrpc.client
from html import escape as html_escape
from pathlib import Path
from typing import Any

import mcp.types as types

from ...converters.common import (
    auto_convert,
    describe_indentation_loss,
    detect_format_heuristic,
    find_code_block_indentation_loss,
)
from ...converters.flavors import (
    DEFAULT_FLAVOR,
    FLAVOR_SCHEMA,
    flavor_problem,
)
from ...converters.front_matter import (
    build_front_matter,
    exported_from,
    instance_path,
    page_url,
    split_front_matter,
)
from ...converters.html_to_markdown import trac_html_to_markdown
from ...converters.link_targets import rewrite_hrefs
from ...converters.markdown_to_tracwiki import (
    describe_list_item_split,
    find_list_item_splits,
)
from ...core.async_utils import run_local, run_sync
from ...core.client import (
    TracClient,
    WikiPageConflict,
    WikiPageExists,
    WikiPageNotModified,
    WikiPageStoredReadbackFailed,
)
from ...file_handler import detect_file_format
from ...link_rewrites import as_dict, validate_link_rewrites
from ...preview.checks import _allowed_codes
from .errors import build_error_response, classify_fault
from .file_io import (
    check_output_path,
    deliver_output,
    read_text_input,
)
from .registry import ToolSpec
from .wiki_read import _info_version
from .wiki_write import (
    invalid_write_refusal,
    possible_overwrite_warning,
)
from .write_gate import (
    DRY_RUN_SCHEMA,
    TARGET_CAP_SCHEMA,
    GateItemResult,
    dry_run_result,
    gate_or_refuse,
    gate_write,
)

logger = logging.getLogger(__name__)


# Tool definitions for list_tools()
WIKI_FILE_TOOLS = [
    types.Tool(
        name="wiki_file_push",
        description=(
            "Push a document to a Trac wiki page. Takes the text as "
            "content (or, only where this server's file_access is "
            "'local', a file_path on the SERVER's filesystem), "
            "auto-detects format (Markdown/TracWiki), converts if "
            "needed, and creates or updates the wiki page. To push a "
            "file from your own machine, run the trac-mcp CLI there: "
            "`trac-mcp wiki-push PAGE FILE`. Refuses the push when "
            "converting would strip a code block's indentation and "
            "store syntactically invalid content -- pass "
            'format="tracwiki" to push the text verbatim instead. An '
            "error result means nothing was stored, except "
            "write_outcome_unknown: the page may be stored, so read it "
            "before pushing again. If the page was "
            "stored but its new version could not be read back, the "
            "result is not an error: structuredContent.readback_failed "
            "is true and version is null -- do not push again. If "
            "structuredContent.possible_overwrite is true, the write "
            "stored a version other than the one after the version it "
            "was based on (version 1 for a create): another write most "
            "likely landed just before it and was replaced "
            "(intervening_versions lists them; "
            "inspect with wiki_diff). The page was stored. Content "
            "identical to the stored page stores nothing and returns "
            'an "unchanged" result (structuredContent.action is '
            '"unchanged"), not an error. Refuses text exported by '
            "wiki_file_pull (front matter carrying trac_page) unless "
            "force=true; edit such a page as TracWiki (wiki_get). "
            "Without base_version the push is based on whatever "
            "version of the page is current at push time, so an edit "
            "made since you read the page is overwritten; for a "
            "pull-edit-push loop pass the version the pull reported "
            "as base_version, and the push is refused with "
            "version_conflict (nothing stored) if the page has "
            "changed since."
            " Pass dry_run=true to run this tool's preconditions and link check and stop before writing (nothing is stored; a pass is not a promise the write would succeed)."
        ),
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": (
                        "The document text to push, in place of "
                        "file_path."
                    ),
                },
                "filename": {
                    "type": "string",
                    "description": (
                        "With content: the source file's name (e.g. "
                        "notes.md), used only for extension-based "
                        "format detection. With neither filename nor "
                        "format, inline content is stored as TracWiki."
                    ),
                },
                "file_path": {
                    "type": "string",
                    "description": (
                        "Absolute path on the SERVER's filesystem. "
                        "Refused unless the server's file_access is "
                        "'local' (it is 'off' over http)."
                    ),
                },
                "encoding": {
                    "type": "string",
                    "description": (
                        "The codec of the server-side file_path, a "
                        "Python text codec name such as cp1251 or "
                        "utf-8; the file is decoded strictly with it. "
                        "Default: detected (strict UTF-8 first). "
                        "Invalid with content, which is already text."
                    ),
                },
                "page_name": {
                    "type": "string",
                    "description": "Target wiki page name",
                },
                "comment": {
                    "type": "string",
                    "description": "Change comment",
                },
                "base_version": {
                    "type": "integer",
                    "minimum": 1,
                    "description": (
                        "The page version this text was based on (the "
                        "version wiki_file_pull or wiki_get reported). "
                        "If the page is at another version, or does not "
                        "exist, the push is refused with "
                        "version_conflict and nothing is stored. "
                        "Omitted, the push is based on the version "
                        "current at push time, so an edit made since "
                        "you read the page is overwritten."
                    ),
                },
                "format": {
                    "type": "string",
                    "enum": ["auto", "markdown", "tracwiki"],
                    "default": "auto",
                    "description": "Source format override. Default auto-detects from extension then content",
                },
                "flavor": FLAVOR_SCHEMA,
                "target_cap": TARGET_CAP_SCHEMA,
                "dry_run": DRY_RUN_SCHEMA,
                "strip_frontmatter": {
                    "type": "boolean",
                    "default": True,
                    "description": "Strip YAML frontmatter from .md files before pushing",
                },
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Push Markdown whose front matter says it was "
                        "exported from Trac (carries trac_page). Without "
                        "it such a push is refused: the Markdown export "
                        "is one-way."
                    ),
                },
            },
            "required": ["page_name"],
        },
    ),
    types.Tool(
        name="wiki_file_pull",
        description=(
            "Pull a Trac wiki page, converted to the requested format. "
            "Markdown is Trac's own rendered HTML for the page "
            "translated to Markdown: a one-way export, not meant to be "
            "pushed back. A Markdown pull starts with YAML front matter "
            "(title, source, trac_instance, trac_page, trac_version, "
            "exported), and wiki_file_push refuses that text unless "
            'force=true. format="html" is Trac\'s render as a complete '
            "minimal HTML document (no CSS): the hrefs of its links are "
            "rewritten (in-page anchors become #frag, link_rewrites "
            "applies) and everything else is Trac's render unchanged, "
            "so other links stay absolute; "
            'format="tracwiki" returns the '
            "stored source verbatim. Translator warnings come back in "
            "structuredContent.warnings (always a list). "
            "link_rewrites ({from, to} URL-prefix rules, longest prefix "
            "first) rewrites the links of a Markdown or html pull "
            "(never the images; an in-page anchor is written #frag "
            "and never mapped): given, it replaces "
            "the server's configured map ([] = no rewriting), omitted "
            "the configured map applies; structuredContent.link_"
            "rewrites_source says which was used (call, config or "
            "none). "
            "Under a server permissions file, markdown and html also "
            "need TICKET_VIEW (they are Trac's render, which can expand "
            "ticket content); tracwiki needs only WIKI_VIEW. "
            "Where the server's file_access is 'off' (the http default) "
            "the text comes back in structuredContent.content and a "
            "file_path is refused; where it is 'local', file_path (a path "
            "on the server's own filesystem) is required. To save a page "
            "on your own machine, "
            "run the trac-mcp CLI there: `trac-mcp wiki-pull PAGE FILE`."
        ),
        annotations=types.ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "page_name": {
                    "type": "string",
                    "description": "Wiki page name to pull",
                },
                "file_path": {
                    "type": "string",
                    "description": (
                        "Absolute output path on the SERVER's "
                        "filesystem: required where file_access is "
                        "'local', refused where it is 'off'."
                    ),
                },
                "format": {
                    "type": "string",
                    "enum": ["markdown", "html", "tracwiki"],
                    "default": "markdown",
                    "description": (
                        "Output format, for the inline text or the "
                        "file: markdown (Trac's render translated to "
                        "Markdown), html (Trac's render as a complete "
                        "minimal HTML document, with the hrefs of its "
                        "links rewritten: in-page anchors as #frag, "
                        "link_rewrites applied; the rest of the render "
                        "unchanged) or tracwiki (the stored source). "
                        "Under a server permissions file, markdown and "
                        "html also need TICKET_VIEW (they are Trac's "
                        "render, which can expand ticket content); "
                        "tracwiki needs only WIKI_VIEW"
                    ),
                },
                "version": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Specific page version to pull",
                },
                "link_rewrites": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "from": {
                                "type": "string",
                                "minLength": 1,
                                "description": "URL prefix to replace",
                            },
                            "to": {
                                "type": "string",
                                "description": "Replacement prefix",
                            },
                        },
                        "required": ["from", "to"],
                        "additionalProperties": False,
                    },
                    "description": (
                        "Link-rewrite rules for format=markdown and "
                        "format=html (the `href` of each link; nothing "
                        "else of the HTML changes): a "
                        "link target starting with `from` has that "
                        "prefix replaced by `to` (longest `from` "
                        "first). Replaces the server's configured map "
                        "for this call; [] disables rewriting. Image "
                        "sources are never rewritten, and an in-page "
                        "anchor is written #frag, never mapped. The "
                        "schema refuses an empty `from` "
                        "or an extra key; a duplicate `from` is a "
                        "validation_error. Ignored for "
                        "format=tracwiki."
                    ),
                },
            },
            "required": ["page_name"],
        },
    ),
    types.Tool(
        name="wiki_file_detect_format",
        description=(
            "Detect whether text is Markdown or TracWiki. Uses the file "
            "extension first, then content-based heuristic detection. "
            "Takes content (plus an optional filename for the extension), "
            "or a file_path on the SERVER's filesystem where its "
            "file_access is 'local'. For a file on your own machine, "
            "`trac-mcp detect-format FILE` runs the same detection "
            "locally."
        ),
        annotations=types.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        input_schema={
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "Text to analyze, in place of file_path",
                },
                "filename": {
                    "type": "string",
                    "description": (
                        "With content: the source file's name, used for "
                        "extension-based detection"
                    ),
                },
                "file_path": {
                    "type": "string",
                    "description": (
                        "Absolute path on the SERVER's filesystem. "
                        "Refused unless the server's file_access is "
                        "'local'."
                    ),
                },
            },
            "required": [],
        },
    ),
]


def _strip_yaml_frontmatter(content: str) -> str:
    """Strip YAML frontmatter block from content.

    A block is ``---`` on the first line (an optional BOM before it, LF
    or CRLF line ends), at least one line, then ``---`` alone on a line
    (followed by a line end or the end of the text). Returns content with
    the block removed and leading line breaks stripped. If no frontmatter
    is found, returns content unchanged.
    """
    return split_front_matter(content)[1]


_PUSH_HINT = "trac-mcp wiki-push PAGE FILE"
_PULL_HINT = "trac-mcp wiki-pull PAGE FILE"
_DETECT_HINT = "trac-mcp detect-format FILE"


def _detect(name: Path | None, content: str) -> str:
    """Extension first when there is a name to go on, else the heuristic."""
    if name is not None:
        return detect_file_format(name, content)
    return detect_format_heuristic(content)


async def _handle_push(
    client: TracClient, args: dict[str, Any]
) -> types.CallToolResult:
    """Handle wiki_file_push.

    Takes the text inline or from a server-side file (``file_io``),
    optionally strips YAML frontmatter, detects or uses the specified
    format, converts to TracWiki if needed, and creates or updates the
    target wiki page.

    The version the write is checked against is ``base_version`` when the
    caller gives one: a page at any other version, or absent, is a
    ``version_conflict`` and nothing is stored (Trac /trac_mcp_server
    #292). Without it the push is based on whatever version is current at
    push time (read just before the write, and re-checked by
    ``put_wiki_page``), so an edit made since the caller read the page is
    overwritten; a pull-edit-push loop passes the version the pull
    reported.
    """
    page_name = args.get("page_name")

    if not page_name:
        return build_error_response(
            "validation_error",
            "page_name is required",
            "Provide page_name parameter.",
        )

    base_version = args.get("base_version")
    if base_version is not None and (
        isinstance(base_version, bool)
        or not isinstance(base_version, int)
        or base_version < 1
    ):
        return build_error_response(
            "validation_error",
            f"base_version must be an integer >= 1, got "
            f"{base_version!r}",
            "Pass the page version this text was based on (the version "
            "wiki_file_pull or wiki_get reported), or omit base_version.",
        )

    comment = args.get("comment", "")
    fmt = args.get("format", "auto")
    strip_fm = args.get("strip_frontmatter", True)

    # Ticket #216: a Markdown flavour profile. It implies a Markdown
    # source, so it cannot go with format="tracwiki" (stored as given).
    flavor = args.get("flavor", DEFAULT_FLAVOR)
    problem = flavor_problem(flavor, fmt)
    if problem is not None:
        return build_error_response("validation_error", *problem)

    source = await read_text_input(
        args, _PUSH_HINT, accept_encoding=True
    )
    if isinstance(source, types.CallToolResult):
        return source
    content, encoding, name, source_label = source

    # Ticket #212: the Markdown export is one-way, so text whose front
    # matter says it came from a Trac page is refused before anything
    # else -- whatever the format or strip_frontmatter says, and with no
    # Trac call -- unless the caller forces it.
    exported = exported_from(content)
    if exported and not args.get("force"):
        page = exported["trac_page"]
        instance = exported.get("trac_instance") or "unknown"
        exported_version = exported.get("trac_version")
        if exported_version is None:
            exported_version = "unknown"
        return build_error_response(
            "validation_error",
            f"Refusing to push: this Markdown was exported from Trac "
            f"page '{page}' (instance {instance}, version "
            f"{exported_version}); the Markdown export is one-way and "
            "pushing it back would re-shape the page.",
            f"Edit the page as TracWiki instead: "
            f"wiki_get(page_name='{page}'), or `trac-mcp wiki-pull "
            f"{page} FILE --format tracwiki`, and push it back with "
            "base_version set to the version that pull reports "
            "(--base-version on trac-mcp wiki-push). To push this text "
            "anyway, pass force=true (--force on trac-mcp wiki-push).",
        )

    # Strip frontmatter
    if strip_fm:
        content = _strip_yaml_frontmatter(content)

    # Detect format
    if fmt == "auto" and flavor != DEFAULT_FLAVOR:
        # A flavour names a Markdown profile: inline text included, which
        # is otherwise TracWiki, there is nothing to detect (#216).
        source_format = "markdown"
    elif fmt == "auto" and name is None:
        # Inline text with no filename has nothing to go on but its own
        # content, and a content re-detect is what #62/#69 removed from
        # every inline write: a Markdown document quoting TracWiki (or the
        # reverse) inverts it. So it is TracWiki, stored verbatim, like
        # every other inline write -- unless the caller says otherwise
        # with format= or a filename (ticket #111).
        source_format = "tracwiki"
    elif fmt == "auto" and name is not None:
        source_format = detect_file_format(name, content)
    else:
        source_format = fmt

    # Convert to TracWiki if needed
    warnings: list[str] = []
    # read_file_with_encoding only falls back to charset-normalizer's guess
    # when the file doesn't decode as strict UTF-8, so a non-utf-8 result
    # here means detection genuinely disagrees with UTF-8. Surface that
    # instead of letting it stay silent (ticket #48) -- the guess can
    # still be wrong.
    # An explicit encoding= is the caller's statement, not a guess, so it
    # gets no such warning (ticket #245).
    if encoding != "utf-8" and args.get("encoding") is None:
        warnings.append(
            f"File encoding detected as '{encoding}', not UTF-8 -- "
            "verify the pushed content isn't corrupted."
        )
    converted = False
    if source_format == "markdown":
        # Pass source_format explicitly so auto_convert doesn't re-run the
        # content heuristic — a Markdown file containing TracWiki-formatted
        # examples inside code blocks (e.g. docs describing the converter
        # itself) would otherwise be mis-detected as TracWiki and pushed
        # through unchanged.
        try:
            conversion = await auto_convert(
                content,
                client.config,
                target_format="tracwiki",
                source_format="markdown",
                flavor=flavor,
            )
        except ValueError as e:
            # See convert_preview for why this is caught rather than left to
            # the dispatcher, which would report it as "unknown_tool".
            return build_error_response(
                "validation_error",
                str(e),
                'Remove the construct, or pass format="tracwiki" to push '
                "the file verbatim without conversion.",
            )
        wiki_content = conversion.text
        converted = conversion.converted
        warnings.extend(conversion.warnings)

        # The checks below read the Markdown that was converted: for a
        # flavour that is its normalised text, or a rebuilt code fence
        # would be invisible to them and a quoted one would not be (#216).
        checked = content
        if flavor != DEFAULT_FLAVOR and conversion.normalised_source:
            checked = conversion.normalised_source

        # Refuse rather than warn (ticket #68, operator decision).
        # A TracWiki `{{{ }}}` block in a Markdown-detected file has
        # its body indentation eaten by paragraph handling, storing
        # syntactically invalid code -- and every signal an author
        # checks stays clean: the call succeeds, the render looks
        # plausible, and `warnings` comes back empty. A warning on a
        # path that then stores the damaged bytes anyway would leave
        # the corruption in the page and the recovery to whoever
        # reads the response. This is the one remaining write path
        # that converts at all (#69 left the file tools converting
        # because they have a filename to go on, and removed the
        # Markdown path from every inline tool), so nothing else is
        # watching it.
        losses = await run_local(
            find_code_block_indentation_loss, checked, wiki_content
        )
        if losses:
            return build_error_response(
                "validation_error",
                "Refusing to push: conversion would strip code-block "
                "indentation and store syntactically invalid content. "
                + " ".join(
                    describe_indentation_loss(loss) for loss in losses
                ),
                'Pass format="tracwiki" to push the file verbatim '
                "without conversion, or rewrite the block as a "
                "Markdown fence.",
            )

        # Ticket #125: advise, never refuse. The content survives; only
        # the list structure splits where a list item continues after
        # its nested list, which Trac cannot represent.
        # `preview-checks: allow list_item_split` opts out here as it
        # does in `build_warnings` (#58).
        if "list_item_split" not in _allowed_codes(
            checked, wiki_content
        ):
            splits = await run_local(
                find_list_item_splits, checked, flavor=flavor
            )
            warnings.extend(
                describe_list_item_split(split) for split in splits
            )
    else:
        # Already TracWiki — pass through
        wiki_content = content

    # The link gate (ticket #64), on the bytes that will actually land
    # rather than on the file as read: this is the one write path that
    # still converts (#69 left the file tools converting because they
    # have a filename to go on), so the Markdown a caller wrote and the
    # TracWiki Trac will render are different documents. Checking the
    # input would check something nobody stores.
    #
    # Joins the #68 refusal a few lines above rather than replacing it:
    # that one catches indentation the CONVERTER strips, which is
    # invisible in a render and so unreachable from `facts`.
    dry_gate: GateItemResult | None = None
    gate_kwargs = {
        "recheck_with": "wiki_render_check",
        "wiki_page": page_name,
    }
    if args.get("dry_run"):
        # Ticket #256: the gate's whole result, and the return moves
        # to just before the write, below -- the probe and the
        # base_version compare between here and there only read.
        dry_gate = await gate_write(
            client, {"content": wiki_content}, args, **gate_kwargs
        )
        refusal, gate_lines = dry_gate.refusal, dry_gate.lines
    else:
        refusal, gate_lines = await gate_or_refuse(
            client, {"content": wiki_content}, args, **gate_kwargs
        )
    if refusal is not None:
        return refusal

    # Create or update page (client already provided)

    # The existence probe, alone in its try: a not-found fault means the
    # page is absent ONLY when it comes from this probe. A fault raised
    # after putPage (its read-back) must never reach a "create it"
    # fallback, or the push writes twice -- recreating a page someone
    # just deleted (Trac /trac_mcp_server #140).
    try:
        info = await run_sync(client.get_wiki_page_info, page_name)
    except xmlrpc.client.Fault as e:
        if classify_fault(e) != "not_found":
            raise
        info = None
    # Some Trac instances return 0 (int) instead of raising Fault
    # for non-existent pages — treat falsy/non-dict as "page not found"
    if not isinstance(info, dict) or not info:
        if base_version is not None:
            # The caller read a version of a page that is not there now
            # (deleted since, or never created). Creating it would
            # replace what they were editing with a new page 1; they
            # decide that by pushing without base_version.
            return build_error_response(
                "version_conflict",
                f"Page '{page_name}' does not exist, although "
                f"base_version {base_version} was given (it was deleted "
                "after it was read, or never created). Trac stored "
                "nothing.",
                "Push without base_version to create the page.",
            )
        # Page doesn't exist — create
        action = "created"
        version = None
    else:
        # Page exists — update, checked against the version read here
        action = "updated"
        version = info.get("version")
        if base_version is not None:
            known = _info_version(info)
            if known is None:
                # The page is there but the probe named no usable
                # version (missing, 0, not an integer): base_version
                # cannot be compared with anything.
                return build_error_response(
                    "version_conflict",
                    f"Page '{page_name}' exists but its current version "
                    f"could not be read, so base_version {base_version} "
                    "cannot be checked. Trac stored nothing.",
                    "Push without base_version to write it unchecked.",
                )
            if known != base_version:
                return build_error_response(
                    "version_conflict",
                    f"Page '{page_name}' is at version {known}, but this "
                    f"push was based on version {base_version}. Trac "
                    "stored nothing.",
                    f"Pull the page again (wiki_file_pull "
                    f"page_name='{page_name}' format=\"tracwiki\", or "
                    f"wiki_get), merge your changes into it, then push "
                    f"with base_version={known}.",
                )

    if dry_gate is not None:
        # Nothing below this point reads or refuses: the write itself.
        # put_wiki_page's own validation is answered here, as the write
        # would answer it.
        return invalid_write_refusal(
            page_name, wiki_content
        ) or dry_run_result(dry_gate)

    # The write: exactly one putPage, with no fallback.
    readback_error: str | None = None
    try:
        if action == "created":
            # create_only: a page another writer makes after the probe
            # above is refused, not replaced (ticket #272).
            result = await run_sync(
                client.put_wiki_page,
                page_name,
                wiki_content,
                comment,
                version,
                create_only=True,
            )
        else:
            result = await run_sync(
                client.put_wiki_page,
                page_name,
                wiki_content,
                comment,
                version,
            )
    except WikiPageStoredReadbackFailed as e:
        # Stored, but the new version is unknown. Not an error result:
        # an error other than write_outcome_unknown means nothing was
        # stored, and a caller retrying on one would write the page a
        # second time.
        result = {}
        readback_error = str(e)
    except WikiPageNotModified as e:
        # Byte-identical to the stored page (ticket #174): Trac stored
        # nothing, which is a no-op, not a failure. The version is the
        # re-read current one; the probe's is the fallback, and on the
        # create path (probe found no page) there may be neither.
        result = {}
        action = "unchanged"
        version = (
            e.current_version
            if e.current_version is not None
            else version
        )
    except WikiPageExists as e:
        # Listed before WikiPageConflict, its base class. The probe
        # found no page and the create-only write found one (ticket
        # #272): another writer created it in between. Nothing was
        # stored.
        shown = (
            "unknown"
            if e.current_version is None
            else e.current_version
        )
        return build_error_response(
            "version_conflict",
            f"Page '{page_name}' was created by another writer after "
            f"this push read it (version {shown}). Trac stored "
            "nothing.",
            f"Read it with wiki_get(page_name='{page_name}') before "
            "pushing again: a second push replaces the other writer's "
            "page.",
        )
    except WikiPageConflict as e:
        # The page changed between the read above and the write (ticket
        # #120); put_wiki_page refused before posting anything.
        if e.current_version is None:
            return build_error_response(
                "version_conflict",
                f"Page '{page_name}' was deleted after it was read.",
                "Push without base_version to recreate it."
                if base_version is not None
                else "Push again to recreate it.",
            )
        return build_error_response(
            "version_conflict",
            f"Page has been modified. Current version is {e.current_version}, you tried to update version {e.expected_version}.",
            f"Fetch current content with wiki_get(page_name='{page_name}'), then push again with "
            f"base_version={e.current_version}.",
        )

    # Trac /trac_mcp_server #130: only a write read back successfully
    # can be flagged. An update is compared with its version + 1; a
    # create-only write (#272) with version 1, and its `version` here is
    # None, which possible_overwrite_warning reads as a create.
    possible_overwrite = bool(result.get("possible_overwrite"))
    if action == "unchanged":
        # Nothing was stored; `version` is what the page is at.
        new_version = version
        shown = "unknown" if version is None else version
        text_parts = [
            f"Wiki page '{page_name}' unchanged (version {shown}): "
            "content identical to the stored page. Trac stored nothing."
        ]
    elif readback_error is None:
        verb = "Created" if action == "created" else "Updated"
        new_version = result.get("version", 1)
        text_parts = [
            f"{verb} wiki page '{page_name}' (version {new_version})"
        ]
        if possible_overwrite:
            overwrite = possible_overwrite_warning(
                page_name, version, result
            )
            if overwrite is not None:
                text_parts.append(overwrite)
    else:
        verb = "Created" if action == "created" else "Updated"
        new_version = None
        text_parts = [
            f"{verb} wiki page '{page_name}' (version unknown): the "
            "page WAS stored, but reading back its new version failed. "
            "Do not push again; check the page with "
            f"wiki_get(page_name='{page_name}').",
            f"Read-back error: {readback_error}",
        ]
    if warnings:
        text_parts.append("")
        text_parts.append("Conversion warnings:")
        for w in warnings:
            text_parts.append(f"- {w}")
    text_parts.extend(gate_lines)

    structured = {
        "page_name": page_name,
        "action": action,
        "version": new_version,
        "source_format": source_format,
        "converted": converted,
        "file_path": args.get("file_path"),
        "source": source_label,
        "warnings": warnings,
        # Trac /trac_mcp_server #140: true when the page was stored but
        # its new version could not be read back (version is then None).
        "readback_failed": readback_error is not None,
        # Trac /trac_mcp_server #130: true when the update stored a
        # version other than the one after the version it was based on
        # -- another write most likely landed just before it and was
        # replaced. Still a success: the page was stored.
        "possible_overwrite": possible_overwrite,
        # Ticket #153: Claude Code shows structuredContent in preference
        # to the text block, so the gate's note (OFF line, or the
        # gate-on advisory lines) rides here too. Empty when none.
        "gate_notes": list(gate_lines),
    }
    if readback_error is not None:
        structured["readback_error"] = readback_error
    if possible_overwrite:
        structured["intervening_versions"] = list(
            result.get("intervening_versions") or []
        )

    return types.CallToolResult(
        content=[
            types.TextContent(type="text", text="\n".join(text_parts))
        ],
        structured_content=structured,
    )


# getPageHTML answers a whole ``<html><body>...</body></html>`` itself
# (seen on a live instance, and in every wiki capture of the #208 set);
# wikiToHtml and older Tracs answer a bare fragment.
# An optional BOM, XML declaration and doctype may precede ``<html>``, and
# either tag may carry attributes; all of it goes with the wrapper.
_TRAC_HTML_WRAPPER = re.compile(
    r"\ufeff?\s*"
    r"(?:(?:<\?xml[^>]*\?>|<!doctype[^>]*>)\s*){0,2}"
    r"<html(?:\s[^>]*)?>\s*<body(?:\s[^>]*)?>"
    r"(?P<inner>.*)"
    r"</body\s*>\s*</html\s*>\s*",
    re.IGNORECASE | re.DOTALL,
)


def _html_document(page_name: str, fragment: str) -> str:
    """Wrap Trac's rendered HTML as a complete minimal document.

    Trac's own ``<html><body>`` wrapper, when present, is removed first
    so the document has exactly one of each; the inner HTML is not
    parsed or altered here (``fragment`` is Trac's render with its
    ``href``s already rewritten, see ``rewrite_hrefs``), and a response
    with no such wrapper is used as it is. No CSS; only the page name,
    which is text, is escaped.
    """
    wrapped = _TRAC_HTML_WRAPPER.fullmatch(fragment)
    if wrapped is not None:
        fragment = wrapped.group("inner")
    return (
        "<!doctype html>\n"
        "<html>\n"
        "<head>\n"
        '<meta charset="utf-8">\n'
        f"<title>{html_escape(page_name)}</title>\n"
        "</head>\n"
        "<body>\n"
        f"{fragment}"
        "</body></html>\n"
    )


def _pinned_version(
    page_name: str, info: Any, version: int | None, fmt: str
) -> tuple[int | None, str | None]:
    """The version the page's other reads are made at, and the warning
    that goes with there being none.

    The info's own version, else the one the caller asked for. With
    neither the pull still works, but its reads are "latest": the
    warning says what an edit landing between them would do (the race
    pinning closes), worded for what ``fmt`` reads.
    """
    pinned = _info_version(info) or version
    if pinned is not None:
        return pinned, None
    if fmt == "markdown":
        return None, (
            f"wiki page {page_name}: its version could not be read, so "
            "the source and the HTML reads were not pinned to one "
            "version; an edit between them would pair one version's "
            "source with another's HTML"
        )
    if fmt == "tracwiki":
        return None, (
            f"wiki page {page_name}: its version could not be read, so "
            "the source read was not pinned to a version and the "
            "version reported may not be the one the source is of"
        )
    return None, (
        f"wiki page {page_name}: its version could not be read, so the "
        "HTML read was not pinned to a version and the version reported "
        "may not be the one the HTML is of"
    )


async def _handle_pull(
    client: TracClient, args: dict[str, Any]
) -> types.CallToolResult:
    """Handle wiki_file_pull.

    Fetches a wiki page from Trac and returns it as TracWiki source or,
    for Markdown, as Trac's own rendered HTML translated to Markdown
    (Trac /trac_mcp_server #210), or, for html, as that render in a
    minimal document (#211) whose link ``href``s are rewritten (#219)
    and which is otherwise Trac's render unchanged. The text is returned inline or, where
    file_access is ``local``, written to a server-side file.
    """
    page_name = args.get("page_name")
    file_path = args.get("file_path")

    if not page_name:
        return build_error_response(
            "validation_error",
            "page_name is required",
            "Provide page_name parameter.",
        )
    refusal = await check_output_path(args, "file_path", _PULL_HINT)
    if refusal is not None:
        return refusal

    fmt = args.get("format", "markdown")
    version = args.get("version")

    def _not_found() -> types.CallToolResult:
        return build_error_response(
            "not_found",
            f"Wiki page '{page_name}' does not exist",
            "Use wiki_search to find available pages.",
        )

    # Ticket #213: the map is chosen before any Trac read, so a bad rule
    # costs no round trip. markdown and html (#219) rewrite links;
    # tracwiki is the stored source and has none to map.
    link_rewrites: tuple[tuple[str, str], ...] = ()
    link_rewrites_source = "none"
    if fmt in ("markdown", "html"):
        if args.get("link_rewrites") is not None:
            try:
                link_rewrites = validate_link_rewrites(
                    args["link_rewrites"], "link_rewrites"
                )
            except ValueError as e:
                return build_error_response(
                    "validation_error",
                    str(e),
                    "Pass link_rewrites as a list of {from, to} "
                    "objects, or omit it to use the server's map.",
                )
            link_rewrites_source = "call"
        elif client.config.link_rewrites:
            link_rewrites = client.config.link_rewrites
            link_rewrites_source = "config"

    # The page's own URL, as Trac renders a link into it ("[#Frag x]" is
    # "<this>#Frag"): those are in-page anchors, written "#Frag" and never
    # mapped by link_rewrites, in Markdown and in html. client.config is
    # the routed instance's, so the base is that instance's. Trac
    # percent-encodes the page path, and so does page_url: a page named
    # "Rate%20Card" is ".../wiki/Rate%2520Card", which is not the URL of
    # "Rate Card". Tracwiki converts nothing and has no use for it.
    document_url = (
        page_url(client.config.trac_url, page_name)
        if fmt in ("markdown", "html")
        else None
    )

    converted = False
    warnings: list[str] = []
    try:
        if fmt == "markdown":
            # Read the version first and fetch the source and the HTML
            # *at that version*: without it, an edit landing between the
            # two reads would pair the HTML with another version's source.
            info = await run_sync(
                client.get_wiki_page_info, page_name, version
            )
            pinned, warning = _pinned_version(
                page_name, info, version, fmt
            )
            if warning:
                warnings.append(warning)
            content = await run_sync(
                client.get_wiki_page, page_name, pinned
            )
            html = await run_sync(
                client.get_wiki_page_html, page_name, pinned
            )
            conversion = trac_html_to_markdown(
                html,
                content,
                link_map=as_dict(link_rewrites),
                document_url=document_url,
            )
            # Ticket #212: the export names its page, which is what the
            # push refuses it by.
            output_content = (
                build_front_matter(
                    title=conversion.title or page_name,
                    source=page_url(client.config.trac_url, page_name),
                    trac_instance=instance_path(client.config.trac_url),
                    trac_page=page_name,
                    trac_version=pinned,
                )
                + conversion.text
            )
            converted = conversion.converted
            warnings.extend(conversion.warnings)
        elif fmt == "html":
            # Trac's own render in a minimal document, with only the
            # ``href`` values of its links rewritten (#219). No source is
            # read; the version is still read first so the HTML is
            # fetched at it and the version reported is its own.
            info = await run_sync(
                client.get_wiki_page_info, page_name, version
            )
            pinned, warning = _pinned_version(
                page_name, info, version, fmt
            )
            if warning:
                warnings.append(warning)
            html = await run_sync(
                client.get_wiki_page_html, page_name, pinned
            )
            output_content = _html_document(
                page_name,
                rewrite_hrefs(
                    html,
                    as_dict(link_rewrites),
                    document_url,
                ),
            )
            converted = True
        else:
            # tracwiki: the stored source, unchanged; no HTML read. The
            # version is read first and the source fetched at it, so the
            # version reported is the source's own: two "latest" reads
            # would label one version's text with the next one's number
            # when an edit landed between them (#292).
            info = await run_sync(
                client.get_wiki_page_info, page_name, version
            )
            pinned, warning = _pinned_version(
                page_name, info, version, fmt
            )
            if warning:
                warnings.append(warning)
            content = await run_sync(
                client.get_wiki_page, page_name, pinned
            )
            output_content = content
    except xmlrpc.client.Fault as e:
        if classify_fault(e) == "not_found":
            return _not_found()
        raise  # re-raise other faults for outer handler

    # The info's version, else the one asked for (the content is that
    # version), else 1 for an unpinned read of an instance whose info
    # answer is unusable (warned about above).
    actual_version = _info_version(info) or version or 1

    encoded = output_content.encode("utf-8")
    structured: dict[str, Any] = {
        "page_name": page_name,
        "format": fmt,
        "version": actual_version,
        "converted": converted,
        "warnings": warnings,
        "link_rewrites_source": link_rewrites_source,
    }
    delivered = await deliver_output(
        args, "file_path", encoded, text=output_content
    )
    if isinstance(delivered, types.CallToolResult):
        return delivered
    structured.update(delivered)
    if file_path is not None:
        text = (
            f"Pulled wiki page '{page_name}' (version {actual_version}) "
            f"to {file_path} ({len(encoded)} bytes, format={fmt})"
        )
    else:
        text = (
            f"Pulled wiki page '{page_name}' (version {actual_version}, "
            f"{len(encoded)} bytes, format={fmt}); the text is in "
            "structuredContent.content"
        )
    if warnings:
        heading = (
            "Conversion warnings" if fmt == "markdown" else "Warnings"
        )
        text += f"\n\n{heading}:\n" + "\n".join(
            f"- {w}" for w in warnings
        )

    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=structured,
    )


async def _handle_detect_format(
    client: TracClient, args: dict[str, Any]
) -> types.CallToolResult:
    """Handle wiki_file_detect_format.

    Resolves the text (``file_io``), detects encoding and format, returns
    metadata.
    """
    file_path = args.get("file_path")
    source = await read_text_input(args, _DETECT_HINT)
    if isinstance(source, types.CallToolResult):
        return source
    content, encoding, name, source_label = source

    fmt = _detect(name, content)
    if file_path is not None and name is not None:
        size_bytes = name.stat().st_size
    else:
        size_bytes = len(content.encode("utf-8"))

    text = f"File: {source_label}\nFormat: {fmt}\nEncoding: {encoding}\nSize: {size_bytes} bytes"

    structured = {
        "file_path": file_path,
        "source": source_label,
        "format": fmt,
        "encoding": encoding,
        "size_bytes": size_bytes,
    }

    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=structured,
    )


# ToolSpec list for registry-based dispatch
WIKI_FILE_SPECS: list[ToolSpec] = [
    ToolSpec(
        tool=WIKI_FILE_TOOLS[0],
        permissions=frozenset({"WIKI_CREATE", "WIKI_MODIFY"}),
        handler=_handle_push,
    ),
    ToolSpec(
        tool=WIKI_FILE_TOOLS[1],
        permissions=frozenset({"WIKI_VIEW"}),
        handler=_handle_pull,
        # Trac /trac_mcp_server #321: the two rendered formats are Trac's
        # render made as the server's account, which expands ticket
        # content; tracwiki is the stored source and needs only WIKI_VIEW.
        argument_permissions={
            ("format", "markdown"): frozenset({"TICKET_VIEW"}),
            ("format", "html"): frozenset({"TICKET_VIEW"}),
        },
    ),
    ToolSpec(
        tool=WIKI_FILE_TOOLS[2],
        permissions=frozenset(),
        handler=_handle_detect_format,
    ),
]
