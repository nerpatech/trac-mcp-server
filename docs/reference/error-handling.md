# Error Handling

## Error Response Format

All errors are returned as structured text content with consistent formatting:

```
Error ({error_type}): {message}

Action: {corrective_action}
```

## Error Types

| Error Type | Meaning | Common Causes |
|------------|---------|---------------|
| `not_found` | Resource does not exist | Invalid ticket ID, missing wiki page, unknown milestone |
| `permission_denied` | Insufficient permissions | Missing TICKET_VIEW, WIKI_CREATE, TICKET_ADMIN, etc. |
| `version_conflict` | Concurrent modification | Another user modified resource since you loaded it |
| `validation_error` | Invalid input parameters | Missing required fields, invalid values, format errors |
| `already_exists` | Resource already exists | Creating wiki page or milestone that exists |
| `timeout_ticket_created` | `ticket_create` timed out, but the ticket was created anyway | Slow Trac response; the write landed after the client gave up |
| `timeout_not_created` | `ticket_create` timed out and no matching ticket was found | Slow Trac response; the write most likely did not land |
| `write_outcome_unknown` | A write was sent and no usable answer came back; it may be stored | Read timeout, dropped connection, HTTP 5xx, a reply that is not XML-RPC |
| `restart_imminent` | `restart_hold_take` came too close to an announced restart | The restart notice's `hold_before` has passed |
| `too_many_holds` | `restart_hold_take` found 20 active holds | Holds not released |
| `server_error` | Server-side error | XML-RPC failure, network issues, Trac bugs |

## Corrective Actions by Error Type

### not_found

```
Error (not_found): Ticket #999 not found

Action: Use ticket_search to verify ticket exists.
```

**Resolution:** Search for valid resources before operating on them.

### permission_denied

```
Error (permission_denied): TICKET_CREATE permission required

Action: Try adding a comment instead, or contact ticket owner.
```

**Resolution:** Check user permissions, request elevated access, or use alternative actions.

### version_conflict

```
Error (version_conflict): Page has been modified. Current version is 7, you tried to update version 5.

Action: Fetch current content with wiki_get(page_name='Page'), then retry update with version=7.
```

**Resolution:** Re-fetch the resource, merge changes if needed, retry with correct version.

### validation_error

```
Error (validation_error): summary is required

Action: Provide summary parameter.
```

**Resolution:** Provide all required parameters with valid values.

### already_exists

```
Error (already_exists): Page 'WikiStart' already exists

Action: Use wiki_update to modify existing page, or choose a different name.
```

**Resolution:** Use update operation instead of create, or choose unique name.

### timeout_ticket_created

```
Error (timeout_ticket_created): ticket.create timed out after 60s, but the
ticket was created anyway as #77. Do not retry; read #77 to confirm its contents.

Action: Do NOT retry -- that would create a duplicate. Use
ticket_get(ticket_id=77) to confirm the ticket, and ticket_update to correct
it if needed.
```

**Resolution:** Treat the ticket as created. `ticket_create` is not idempotent,
so retrying produces a duplicate. `trac-mcp ticket-create` exits 4 on it.

### timeout_not_created

```
Error (timeout_not_created): ticket.create timed out after 60s and no ticket
matching this summary was found afterwards, so it most likely was not created.

Action: Retrying ticket_create is most likely safe. To be certain first, use
ticket_search to check whether a ticket with this summary already exists.
```

**Resolution:** Retry the create. The check is a heuristic (recent tickets by
the same reporter, matched on summary), so confirm with `ticket_search` first
if many tickets share this summary or were created concurrently. Raising
`TRAC_RPC_TIMEOUT` reduces how often this occurs. `trac-mcp ticket-create` exits 5
on it, since the ticket only most likely was not created.

### write_outcome_unknown

```
Error (write_outcome_unknown): The write of page 'Page' was sent, but no answer came back: 502 Server Error: Bad Gateway for url: ... The page may be stored.

Action: Read the page with wiki_get(page_name='Page') on the same instance before writing again.
```

```
Error (write_outcome_unknown): The update of ticket #5 was sent, but no answer came back: 502 Server Error: Bad Gateway for url: ... It may be stored.

Action: Read ticket #5 with ticket_get(ticket_id=5) on the same instance before writing again.
```

**Resolution:** Do what the Action line says, compare with what was sent, and write again only if it was not stored. Every tool that writes to Trac answers this way when the write request itself got a read timeout, a dropped connection, a broken reply, an HTTP 5xx, or a reply that is not XML-RPC (Trac /trac_mcp_server #354, #360). In the batch tools it is the failed item's error, `write_outcome_unknown: ...`. A connection that was never made, a certificate that does not verify, an HTTP 4xx and an XML-RPC fault mean nothing was stored and keep their own error type, as does a failing read before the write. `ticket_create` first looks for the ticket after a read timeout and answers `timeout_ticket_created` or `timeout_not_created`; it answers `write_outcome_unknown` if that search fails, and after any other lost answer. Two failures where nothing was sent are still reported as `write_outcome_unknown`: a TLS failure other than certificate verification (an `https://` URL on a plain HTTP port, for example), because the same error also covers failures after the request was sent; and an HTTP proxy that refuses the tunnel to Trac. `trac-mcp` exits 5 on it.

### restart_imminent

```
Error (restart_imminent): A restart is announced and too close for a new hold; the notice is valid until 2027-01-15T09:00:00Z.

Action: Wait for the restart, then take a hold if you still need one.
```

**Resolution:** Do not start work a restart would spoil until the server has restarted.

### too_many_holds

```
Error (too_many_holds): 20 holds are active already.

Action: Call restart_hold_list; release one that is no longer needed, or wait for one to expire.
```

**Resolution:** Release a hold of your own that is finished, or wait.

### server_error

```
Error (server_error): Connection refused

Action: Contact Trac administrator or retry later.
```

**Resolution:** Check server status, network connectivity, or contact administrator.

---

[Back to Reference Overview](overview.md)
