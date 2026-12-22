# Structured JSON Output

## Overview

Several tools return **dual output**: human-readable text alongside machine-parseable structured JSON. This enables AI agents to process results programmatically while maintaining backward-compatible text output.

## How It Works

MCP tool responses can include both `content` (text) and `structuredContent` (JSON):

```json
{
  "content": [
    {
      "type": "text",
      "text": "Found 3 tickets (showing 1):\n- #42: Fix login issue (status: new, owner: alice, milestone: v2.0) - https://trac.example.com/ticket/42\n\nUse max_results to see more."
    }
  ],
  "structuredContent": {
    "tickets": [
      {"id": 42, "summary": "Fix login issue", "status": "new", "owner": "alice", "milestone": "v2.0", "url": "https://trac.example.com/ticket/42"}
    ],
    "total": 3,
    "showing": 1,
    "failed_ids": []
  }
}
```

## Backward Compatibility

- **Text output unchanged**: All tools continue to return `content` with `type: "text"` as before
- **Structured JSON is additive**: `structuredContent` is an additional field, not a replacement
- **No breaking changes**: Clients that only read `content[].text` are unaffected
- **Instance echo is appended, never merged**: every result gains `instance`
  and `instance_source` keys in `structuredContent` (when the tool returns
  one) plus one trailing `[instance: ... ]` text block. `content[0]` is left
  byte-for-byte alone, so a client parsing the first block -- including
  `ticket_component_list` and `ticket_enum_list`, whose whole text body is
  JSON -- is unaffected. A key the tool already set of either name wins.

## Tools with Structured JSON Output

| Tool | Structured JSON Fields |
|------|----------------------|
| `get_server_time` | `server_time`, `unix_timestamp`, `timezone` |
| `ticket_search` | `tickets[]` (each: `id`, `summary`, `status`, `owner`, `milestone`, `url`), `total`, `showing`, `failed_ids` |
| `ticket_get` | `id`, `summary`, `description`, `status`, `owner`, `reporter`, `type`, `priority`, `component`, `milestone`, `keywords`, `cc`, `resolution`, `created`, `modified`, `_ts`, `comments_included`, and (unless `include_comments=false`) `comments[]` (each: `number`, `author`, `timestamp`, `body`), `comment_count`, `comments_shown`, `comments_truncated`, optional `omitted_comment_numbers`, optional `comments_error` |
| `ticket_fields` | `fields[]` (each: `name`, `type`, `label`, `custom`, optional `options`) |
| `ticket_actions` | `actions[]` (each: `name`, `label`, optional `hints`, `input_fields`) |
| `ticket_batch_create` | `created[]`, `failed[]`, `total`, `succeeded`, `failed_count`, `gate_notes`, `item_notes[]` (each: `id`, `notes`) |
| `ticket_batch_delete` | `deleted[]`, `failed[]`, `total`, `succeeded`, `failed_count` |
| `ticket_batch_update` | `updated[]`, `warnings[]` (each: `id`, `warning`), `failed[]`, `total`, `succeeded`, `failed_count`, `gate_notes`, `item_notes[]` (each: `id`, `notes`) |
| `wiki_get` | `name`, `content`, `version`, `author`, `lastModified` |
| `wiki_recent_changes` | `pages[]` (each: `name`, `author`, `lastModified`, `version`), `since_days` |
| `wiki_file_push` | `page_name`, `action`, `version`, `source_format`, `converted`, `file_path`, `warnings`, `readback_failed` (plus `readback_error` when true; `version` is then `null`), `possible_overwrite` (plus `intervening_versions` when true) |
| `wiki_file_pull` | `page_name`, `file_path`, `format`, `version`, `bytes_written`, `converted` |
| `wiki_file_detect_format` | `file_path`, `format`, `encoding`, `size_bytes` |
| `timeline_search` | `events[]` (each: `kind`, `date`, `author`, `title`, `description`, `url`), `total`, `showing` |
| `user_activity` | `username`, `other_case_usernames[]`, `period` (`from`, `to`), `tickets_scanned`, `ticket_source`, `total`, `by_kind`, `comments`, `tickets`, `complete`, `activities[]` (each: `time`, `kind`; ticket entries `ticket`, `summary`, `url`; `ticket_change` also `fields[]`, optional `comment`, `attachments[]`; `wiki_edit` instead `page`, `version`, `comment`, `url`) |

## Schema Details

Structured JSON schemas follow these conventions:

- **Lists use plural keys**: `tickets`, `actions`, `fields`, `pages`
- **Metadata alongside data**: `total`, `showing`, `since_days` appear at the same level
- **Consistent field names**: `lastModified`, `author`, `version` used consistently across tools
- **No nested depth**: Schemas are flat or one level deep for easy parsing

---

[Back to Reference Overview](overview.md)
