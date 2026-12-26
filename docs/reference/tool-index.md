# Tool Index

Every registered tool by area, one line each; parameters, results and examples are in [MCP Tools](mcp-tools.md).

## Available Tools (55)

Every tool below also accepts an optional `instance` argument to route the call to another Trac project on the same host (or a named instance from config) instead of the default -- see [Multiple Instances](configuration.md#multiple-instances) -- except over HTTP with OIDC per-user auth (`TRAC_MCP_OIDC_RPC_URL`), where calls go only to the configured endpoint and the argument is not offered.

### Tickets (12)
| Tool | Description |
|------|-------------|
| `ticket_search` | Search tickets with Trac query language |
| `ticket_check_list` | Check a whole list of ticket numbers or texts against Trac in one call |
| `ticket_get` | Get ticket details by ID |
| `ticket_create` | Create new tickets |
| `ticket_update` | Update existing tickets |
| `ticket_delete` | Delete a ticket permanently (needs `base_ts`; requires TICKET_ADMIN) |
| `ticket_changelog` | Get ticket change history |
| `ticket_fields` | List available ticket fields |
| `ticket_actions` | Get available ticket actions |
| `ticket_batch_create` | Create multiple tickets in one batch |
| `ticket_batch_delete` | Delete multiple tickets in one batch |
| `ticket_batch_update` | Update multiple tickets in one batch |

### Ticket Attachments (4)
| Tool | Description |
|------|-------------|
| `ticket_attachment_put` | Upload a local file as an attachment to a ticket (bytes sent via XML-RPC, not inlined) |
| `ticket_attachment_get` | Download a ticket attachment to a local file (bytes written to output_path, not inlined) |
| `ticket_attachment_list` | List attachments on a ticket |
| `ticket_attachment_delete` | Delete a ticket attachment (requires TICKET_ADMIN) |

### Ticket Comments (4)

These four need the `tracrpc_comment` Trac plugin on the server (see [plugins/README.md](../../plugins/README.md)); without it each call returns a `method_not_available` error that says to install the plugin.

| Tool | Description |
|------|-------------|
| `ticket_comment_reply` | Post a threaded reply to a ticket comment, optionally quoting the parent |
| `ticket_comment_edit` | Correct the text of an existing ticket comment (the old text is kept as a revision; needs `base_ts`) |
| `ticket_comment_delete` | Delete a ticket comment permanently (refuses one posted with field changes unless forced; requires TICKET_ADMIN; needs `base_ts`) |
| `ticket_comment_history` | Read the edit revisions of a ticket comment, oldest first |

### Ticket Admin (6)
| Tool | Description |
|------|-------------|
| `ticket_component_create` | Create a new ticket component (requires TICKET_ADMIN) |
| `ticket_component_list` | List all ticket components |
| `ticket_component_delete` | Delete a ticket component (requires TICKET_ADMIN) |
| `ticket_enum_create` | Create a new enum value (priority, resolution, severity, type, version) — requires TICKET_ADMIN |
| `ticket_enum_list` | List enum values for a given enum type |
| `ticket_enum_delete` | Delete an enum value (requires TICKET_ADMIN) |

### Wiki (9)
| Tool | Description |
|------|-------------|
| `wiki_get` | Get wiki page content as stored (TracWiki, byte-for-byte) |
| `wiki_search` | Search wiki pages |
| `wiki_create` | Create new wiki pages (content stored byte-for-byte) |
| `wiki_update` | Update existing wiki pages (content stored byte-for-byte) |
| `wiki_delete` | Delete wiki pages |
| `wiki_recent_changes` | List recent wiki changes |
| `wiki_get_history` | Get version history for a wiki page |
| `wiki_diff` | Unified diff between two versions of a wiki page, with the change comments in between |
| `wiki_conventions` | An instance's declared wiki style, the style page's body, and its PageTemplates/* pages, in one call |

### Wiki Files (3)
| Tool | Description |
|------|-------------|
| `wiki_file_push` | Push local file to wiki (auto format conversion) |
| `wiki_file_pull` | Pull wiki page to local file (Markdown is Trac's rendered HTML, translated: a one-way export) |
| `wiki_file_detect_format` | Detect content format (Markdown/TracWiki) |

### Wiki Attachments (4)
| Tool | Description |
|------|-------------|
| `wiki_attachment_put` | Upload a local file as an attachment to a wiki page (bytes sent via XML-RPC, not inlined) |
| `wiki_attachment_get` | Download a wiki attachment to a local file (bytes written to output_path, not inlined) |
| `wiki_attachment_list` | List attachments on a wiki page |
| `wiki_attachment_delete` | Delete a wiki attachment (requires WIKI_DELETE) |

### Previews and Render Checks (3)
| Tool | Description |
|------|-------------|
| `convert_preview` | Dry-run Markdown or TracWiki through the converter and Trac's renderer, with no write: stored text, HTML and warnings |
| `ticket_render_check` | Fetch a ticket's live rendered page and return link facts and warnings |
| `wiki_render_check` | Fetch a wiki page's live rendered HTML and return link facts and warnings |

### Milestones (5)
| Tool | Description |
|------|-------------|
| `milestone_list` | List milestones, optionally by name prefix, open or completed, with due and completion dates |
| `milestone_get` | Get milestone details |
| `milestone_create` | Create new milestones |
| `milestone_update` | Update existing milestones |
| `milestone_delete` | Delete milestones |

### Timeline (2)

`timeline_search` needs the same `tracrpc_comment` plugin (see [plugins/README.md](../../plugins/README.md)); without it the call returns a `method_not_available` error that says to install the plugin. `user_activity` works with stock XmlRpcPlugin.

| Tool | Description |
|------|-------------|
| `timeline_search` | Search the Trac timeline (tickets, wiki edits, changesets, milestones), author-attributed, as plain text; a window wider than the server's `[timeline] max_daysback + 1` days (default 91) is refused |
| `user_activity` | What one account did in a period of at most 92 days: tickets created, ticket changes, comments and attachments, wiki edits |

### System (2)
| Tool | Description |
|------|-------------|
| `ping` | Test connectivity and return API version |
| `get_server_time` | Get Trac server time |

### Instances (1)
| Tool | Description |
|------|-------------|
| `list_instances` | List configured and (via discovery) host-visible Trac instances |

## Restart Hold Tools

Listed only when [`restart_holds_dir`](http-transport.md#restart-notice-and-holds) is set, so not counted above. They reach no Trac and take no `instance` argument.

| Tool | Description |
|------|-------------|
| `restart_hold_take` | Ask a deploy to wait before it restarts the server, for up to 60 minutes |
| `restart_hold_release` | Release a hold |
| `restart_hold_list` | List the active holds and the announced restart |
