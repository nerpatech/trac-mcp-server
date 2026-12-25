# MCP Resources Reference

The Trac MCP Server exposes wiki pages as resources via URI templates, enabling direct content access without tool calls.

`trac://wiki/{page_name}` is a resource template: a client finds it with `resources/templates/list`, not `resources/list`, which holds only the concrete `trac://wiki/_index`.

## When Resources Are Served

The wiki resources are served exactly when the `wiki_get` tool is, because they read the same pages and go through the same filters (Trac /trac_mcp_server #273):

The [skill](#skills) goes through the same filters, but follows `ticket_update`.

| Setting | `wiki_get` | Wiki resources | Skill |
|---------|-----------|----------------|-------|
| No filter | served | listed and readable | served |
| `--permissions-file` with `WIKI_VIEW` | served | listed and readable | depends on `TICKET_MODIFY` |
| `--permissions-file` without `WIKI_VIEW` (e.g. the `ticket_manager` profile) | dropped | withdrawn | depends on `TICKET_MODIFY` |
| `--permissions-file` with `TICKET_MODIFY` (e.g. the `ticket_manager` and `full_access` profiles) | depends on `WIKI_VIEW` | depends on `WIKI_VIEW` | served |
| `--permissions-file` without `TICKET_MODIFY` (e.g. the `readonly` and `wiki_editor` profiles) | depends on `WIKI_VIEW` | depends on `WIKI_VIEW` | withdrawn |
| `--read-only` | served (a read stays) | listed and readable | withdrawn (`ticket_update` writes) |
| `wiki_get` in `disabled_tools` | disabled | withdrawn | served |
| `ticket_update` in `disabled_tools` | served | listed and readable | withdrawn |

When withdrawn, `resources/list` and `resources/templates/list` return nothing, and a read of `trac://wiki/...` is refused as an unknown resource type, the way a filtered-out tool is refused as an unknown tool, so a hidden resource looks no different from a missing one.

## Skills

A skill is a folder of instructions for an assistant: a `SKILL.md` file and the files it links to. A client reads it when a task needs it. The server serves skills with the MCP Skills extension (`io.modelcontextprotocol/skills`).

This server ships one skill, `trac-tickets`. It tells how to update, close and create tickets and how to write wiki pages. It has two files:

| URI | Content |
|-----|---------|
| `skill://trac-tickets/SKILL.md` | The instructions |
| `skill://trac-tickets/references/tracwiki-syntax.md` | TracWiki markup |

A client lists skills with `skills/list` and reads the files with `resources/read`. `resources/list` shows the two files as well.

The skill is served exactly when the `ticket_update` tool is, because it tells the client how to write (Trac /trac_mcp_server #340). When it is withdrawn, the server still advertises the extension, but `skills/list` is empty, `resources/list` does not show the files, and `skills/get` and a read of a `skill://` URI are refused.

**Claude Code** lists MCP skills only in interactive sessions, not with `claude -p`, and only on protocol 2026-07-28. So the server needs [`modern_protocol`](http-transport.md#protocol-2026-07-28-modern_protocol) on. This was measured with Claude Code 2.1.358.

## Resource URIs

| URI Pattern | Description |
|-------------|-------------|
| `trac://wiki/{page_name}` | Read specific wiki page as stored (TracWiki, byte-for-byte) |
| `trac://wiki/{page_name}?version=N` | Read specific historical version |
| `trac://wiki/{page_name}?instance=/project` | Read from another Trac instance |
| `trac://wiki/_index` | List all wiki pages in hierarchical tree structure |

## Query Parameters

| Parameter | Values | Description |
|-----------|--------|-------------|
| `version` | Integer (1+) | Retrieve specific version instead of latest. Anything that is not a whole number from 1 to 2147483647 (`abc`, `0`, `-1`, `1.5`, an empty `?version=`, a longer number) returns `Error (validation_error)`; omit the parameter for the latest |
| `instance` | Configured name, or a path/URL on the same host | Route to another Trac instance instead of the default -- see [Multiple Instances](configuration.md#multiple-instances) |

## Examples

**Read WikiStart:**
```
trac://wiki/WikiStart
```

Content comes back as stored -- TracWiki, byte-for-byte. `?format=tracwiki`
is accepted (it is what comes back anyway); any other `format` value, such
as `markdown`, was removed with the rest of the Markdown read path (ticket
#69) and is reported as an error rather than ignored, so a stale caller is
told instead of quietly handed something else. To convert the result, use the
`trac-convert` binary.

**Read specific version:**
```
trac://wiki/WikiStart?version=5
```

**Read nested page:**
```
trac://wiki/API/Reference
```

**List all pages:**
```
trac://wiki/_index
```

**Read from another instance:**
```
trac://wiki/WikiStart?instance=/other-project
```

## Response Format

**Page Content:**
```
# WikiStart

**Author:** admin
**Version:** 5
**Last Modified:** 2025-01-20 10:00

---

[Page content in Markdown...]
```

**Page Index:**
```
# Wiki Pages

API
|-- Authentication
|-- Reference
`-- Examples
Dev
|-- Setup
`-- Testing
WikiStart
```

## Error Responses

**Page not found:**
```
Error (not_found): Page 'NoSuchPage' not found.

Similar pages: WikiStart, WikiSandbox
```

**Version not found:**
```
Error (invalid_version): Version 99 not found for page 'WikiStart'.

Hint: Use trac://wiki/WikiStart to see the latest version.
```

**Invalid version:**
```
Error (validation_error): version='abc' is not a version number -- it must be a whole number from 1 to 2147483647.

Hint: use ?version=N with N from 1 up, or drop the version query parameter to read the latest version.
```

**Unknown instance:**
```
Error (unknown_instance): Unknown instance 'nope'. Configured instances: default, bcs

Action: Call list_instances to see what is reachable.
```

---

[Back to Reference Overview](overview.md)
