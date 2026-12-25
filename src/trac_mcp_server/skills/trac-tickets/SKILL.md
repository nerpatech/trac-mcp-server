---
name: trac-tickets
description: "Create, update, comment on and close Trac tickets, and write wiki pages, with the trac-mcp-server tools: the close action, conflict tokens, sending long text from a file, trac-mcp commands, TracWiki syntax. Use before the first Trac write in a session."
---

# Working with Trac tickets

Most servers reach several Trac instances. If the tools list an `instance` argument, such as `/project`, a call without it goes to the server's default instance, and the result names the instance that answered. If the ticket or page belongs to another project, pass `instance` on every call, reads included: the same ticket number usually exists on both. `list_instances` shows what is reachable.

All text is TracWiki, stored exactly as sent. Markdown is not converted. For syntax, read [references/tracwiki-syntax.md](references/tracwiki-syntax.md) before writing links, tables or code blocks.

## Update or comment

1. Read the whole ticket with `ticket_get(ticket_id=N)`. It returns the fields, the comments and a change token, `_ts`. A later comment often overrides the description.
2. Write with `ticket_update(ticket_id=N, comment="...", base_ts="<_ts>")`. Fields you do not pass stay as they are.
3. The result of `ticket_update` carries a new `_ts` for your next update. After any other write to the ticket, such as `ticket_comment_edit`, call `ticket_get` again: those change the token without returning it.

On `version_conflict`, someone changed the ticket after you read it. Read it again, take their change into account, then write. Do not just retry with a new token. Without `base_ts` there is no check, and the write can silently overwrite the other change.

Correct your own comment with `ticket_comment_edit`, not with a second comment. Take a comment's number from the result of the write or from `ticket_get`. Never count comments: an edit of the description uses up a number too.

## Close, accept, reopen

Status changes only through a workflow action. `ticket_actions(ticket_id=N)` lists what the ticket allows now.

- Close: `ticket_update(ticket_id=N, action="resolve", resolution="fixed", comment="...", base_ts="<_ts>")`
- Accept: `ticket_update(ticket_id=N, action="accept", base_ts="<_ts>")`
- Reopen: `ticket_update(ticket_id=N, action="reopen", base_ts="<_ts>")`

Always pass `resolution` when closing. `action="resolve"` alone succeeds and leaves a closed ticket with no reason. To repair one, reopen it, then resolve it again with a resolution. A `status` or `resolution` without an `action` is refused.

## Create

1. Search first with `ticket_search(query="status!=closed&summary~=word")`, and comment on an existing ticket instead of filing a duplicate.
2. `ticket_fields()` lists the types, components, priorities and custom fields of this instance.
3. `ticket_create(summary="...", description="...", ticket_type="defect", component="...", owner="...")`

If it answers `timeout_ticket_created`, the ticket exists. Do not create it again. On `timeout_not_created` or `write_outcome_unknown`, search for the ticket before you create it again.

## Send long text from a file

Write anything longer than a few lines to a file and send it with the `trac-mcp` command, if it is installed. Ticket text goes to Trac unchanged. Text retyped into a tool argument picks up errors, such as `\n` stored as two characters.

```sh
trac-mcp --instance /project ticket-comment 42 body.txt
trac-mcp --instance /project ticket-comment 42 body.txt --reply-to 3
trac-mcp --instance /project ticket-comment-edit 42 5 body.txt
trac-mcp --instance /project ticket-describe 42 body.txt
trac-mcp --instance /project ticket-create --summary "Title" --description-file body.txt --type defect --component server --owner alice
trac-mcp --instance /project ticket-pull 42 out.txt
trac-mcp --instance /project ticket-pull 42 out.txt --comment 5
trac-mcp --instance /project wiki-pull Some/Page page.txt --format tracwiki
trac-mcp --instance /project wiki-push Some/Page page.txt --format tracwiki --base-version 7 --comment "Why"
trac-mcp --instance /project attach-put --ticket 42 trace.log
trac-mcp --instance /project attach-get --ticket 42 trace.log trace.log
```

- `--instance` comes before the command name. `-` as the file means stdin or stdout.
- The server address comes from the nearest `.mcp.json`, from the entry named `trac-http`. Run it inside the project. For an entry with another name pass `--server`, before the command name as well.
- `ticket-comment` and `ticket-describe` read `_ts` themselves. To protect against a change made since you read the ticket, pass `--base-ts`.
- `wiki-pull` writes Markdown unless you pass `--format tracwiki`, and `wiki-push` converts a file that looks like Markdown unless you pass it. `wiki-pull` prints the page version: give it to `wiki-push` as `--base-version`, or an edit made in between is overwritten.
- `--dry-run` runs the link check and stores nothing. The commands that write a ticket or a wiki page have it, `attach-put` does not.
- `ticket-describe` replaces the whole description. Pull the current one first and edit that.
- A comment is limited to 10,000 characters. Split a longer one, or put the text in the description.

The exit code says whether to send again:

| Code | Meaning | Send again? |
|------|---------|-------------|
| 0 | done | no |
| 1 | the server answered with an error | **read the message, see below** |
| 2 | wrong usage or a problem with the local file | after fixing the cause |
| 3 | no connection or no access, nothing stored | after fixing the cause, or with the tool |
| 4 | stored, but reading it back failed or the create timed out | **no** |
| 5 | sent, but no answer came back: it may be stored | **read the ticket or page first** |
| 6 | only with `--dry-run`: the text could not be checked, nothing stored | your decision |

Read the message before you send again. With `timeout_ticket_created` the ticket exists and the message names it: do not send it again. With `write_outcome_unknown` or `timeout_not_created` the write may be stored: read the ticket or page, or search for the new ticket, first. `trac-mcp` exits 4 and 5 for these, but a version older than the server exits 1. Any other exit 1 means that nothing was stored: fix the cause and send again. The same is true when a tool gives these answers.

If `trac-mcp` is not installed or cannot connect (it cannot reach a server that runs over stdio), pass the text to the tool with real line breaks, then read it back once.

## Wiki pages

1. `wiki_get(page_name="Some/Page")` returns the text and its `version`.
2. `wiki_update(page_name="Some/Page", content="...", version=7, comment="Why")` replaces the whole page. An old `version` is refused with `version_conflict`: read again and merge.
3. `wiki_create(page_name="Some/New", content="...")` is for a page that does not exist yet.

On `write_outcome_unknown` the page may be stored. Read it before you write again.

## After a write

- Read the result. It names the ticket, comment or version that was stored. For a comment, `comment_stored_matches` says whether Trac kept the text exactly, so no second read is needed.
- `link_check_failed` means nothing was stored. The message names each broken link. Fix the text and send it again.
- Warnings in the result are about text that was stored. Read them, and correct the text where they are right.
- For tables, nested lists or code blocks, look at the page once with `ticket_render_check(ticket_id=N)` or `wiki_render_check(page_name="Some/Page")`. The `Ticket refs` line of its answer shows the title of each ticket the text links to: check that a `#N` is the ticket you meant.
