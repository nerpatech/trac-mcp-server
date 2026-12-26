# HTTP Transport

By default `trac-mcp-server` speaks MCP over stdio, for one client per subprocess (Claude Desktop, Claude Code, etc.). `--transport http` instead serves MCP over **streamable HTTP** (the current MCP spec transport -- `POST`/`GET`/`DELETE` on a single endpoint), so one long-lived process can serve multiple clients and sessions: a daemon, a container, or a deployment behind a reverse proxy.

The legacy SSE transport (`/sse` + `/messages/`) is not implemented -- it is deprecated in the MCP spec.

```bash
TRAC_MCP_AUTH_TOKEN=$(openssl rand -hex 32) \
  trac-mcp-server --transport http --host 127.0.0.1 --port 8080
```

## Endpoints

| Method + Path | Auth required? | Description |
|----------------|-----------------|--------------|
| `POST/GET/DELETE <path>` (default `/mcp`) | Yes, if `auth_token` is configured; or requires an `Authorization: Bearer <token>` per caller if `oidc_rpc_url` is configured instead (mutually exclusive, see [OIDC Per-User Auth](#oidc-per-user-auth)) | The MCP JSON-RPC endpoint (streamable HTTP: `POST` for requests, `GET` for the SSE stream, `DELETE` to end a session) |
| `GET /healthz` | No, always open | Liveness/readiness probe. Returns `{"status": "ok", "release": "<40-hex sha>"}`, with `"unknown"` for a build without a stamp (an editable install, an sdist, the Docker image); `ci-live.sh --daemon <url> --expect-sha <sha>` compares it. With [`restart_holds_dir`](#restart-notice-and-holds) set, the body also has `"restart_holds": true`. |

Sessions are **stateful** (the SDK default; protocol [2026-07-28](#protocol-2026-07-28-modern_protocol) has none): the server returns an `Mcp-Session-Id` response header on `initialize`, and clients send it back on subsequent requests. Each session gets its own MCP protocol state; multiple concurrent sessions are supported, including calls that pass different `instance` arguments (see [Configuration: Multiple Instances](configuration.md#multiple-instances)). Sessions are bounded. A session with no request in flight and no open `GET` stream for 24 hours (30 minutes in [OIDC mode](#oidc-per-user-auth)) is closed: its `Mcp-Session-Id` then answers `404`, as after a daemon restart, and the client has to `initialize` a new one. At most 10,000 sessions are open at once: at the limit a request that would open another is answered `503`, existing sessions keep working, and room frees up as they are deleted or expire. A caller who fills the limit keeps new clients out (`503`) until those sessions idle out; in OIDC mode, where no verified token is needed to open one, that is 30 minutes after it stops.

Request bodies are limited, and a larger one is answered `413`. A `POST` in an open session may be three times `max_inline_bytes` plus 1 MiB, and at least 4 MiB: 16 MiB with the default setting. Everything else, an `initialize` request included, may be at most 16 KiB; a refused one opens no session. An `initialize` with more than 256 JSON items (objects, arrays, and the commas between entries; text does not count) is answered `413` too, also inside a session, which goes on; a request on protocol 2026-07-28 with an `Mcp-Method` header is not counted. A request naming an unknown or expired session is still answered `404`, unless its body is over the larger limit. A request whose id is already in flight in the session is answered `400`. An idle session holds its `initialize` parameters, its last message with that request's headers, and its last answer. So the server sends the session a small message of its own after a request over 4 KiB, with more than 64 JSON items (here punctuation in text counts too), with more than 64 headers or with more than 8 KiB of headers and query string (the `initialize` that opens the session included), and after an answer over 16 KiB. The session then keeps only its `initialize` parameters. An idle session therefore holds at most about 250 KiB, which is 2.5 GB at the limit of 10,000 sessions, and about 45 KiB with an ordinary client. The largest found by measuring was 248 KiB, with messages and an answer just under these limits (`mcp` 2.4.0; the total is calculated).

The endpoint must be reached at exactly the configured path (e.g. `http://127.0.0.1:8080/mcp`, no trailing slash) -- it is not a path *prefix*, so there is no redirect to `/mcp/`.

## Protocol 2026-07-28 (`modern_protocol`)

By default only protocol 2025-11-25 and older is served: a client that probes for 2026-07-28 with `server/discover` gets an error and falls back to `initialize`. `server.modern_protocol: true` (or `TRAC_MCP_MODERN_PROTOCOL=true`) serves 2026-07-28 as well, over http and stdio; clients of the older protocol keep working. It is read at startup, so changing it needs a restart, and the startup log states it.

`initialize` is the handshake under any `MCP-Protocol-Version`, as with the setting off, unless the request has an `Mcp-Method` header.

On 2026-07-28 over http:

- **No session.** There is no `initialize` and no `Mcp-Session-Id` (one that is sent is ignored), and every request is a `POST` of its own with its own token. The session limits above (idle timeout, 10,000 sessions) do not apply to it. `GET` and `DELETE` have nothing to act on.
- **Body limit.** A `POST` whose `MCP-Protocol-Version` header is `2026-07-28` and that has an `Mcp-Method` header, as the protocol requires, has the large limit of a `POST` in a session (16 MiB with the default setting). Every other request without a session, one naming an unknown version included, is still limited to 16 KiB.
- **Closing the connection does not stop a call.** A client cancels on this protocol by closing the response stream, which the server cannot tell from a lost connection, so a running call runs to its end, a batch included. (Over stdio `notifications/cancelled` stops a call on both protocols.)
- **Shutdown is bounded.** Nothing else cuts a running call when the server is stopped, so with the setting on it waits at most 10 s for open requests (those of the older protocol too), then exits. A call still running then gets a dropped or unfinished response, never a result, and what it was writing may be partly stored. With the setting off shutdown is as before.

**Turning the setting off** breaks the connections already open on 2026-07-28: every request gets `Bad Request: Missing session ID` until the client reconnects (`/mcp` in Claude Code). A new connection falls back to the older protocol by itself.

The [`trac-mcp` CLI](cli.md#trac-mcp) always uses the older protocol, whatever the setting.

## Configuration

Same precedence as the rest of the server's config: CLI flag > env var (`TRAC_MCP_*`) > YAML `server:` section > default.

| Setting | CLI flag | Env var | YAML (`server:`) | Default |
|---------|----------|---------|-------------------|---------|
| Transport | `--transport {stdio,http}` | `TRAC_MCP_TRANSPORT` | `transport` | `stdio` |
| Bind host | `--host` | `TRAC_MCP_HOST` | `host` | `127.0.0.1` |
| Bind port | `--port` | `TRAC_MCP_PORT` | `port` | `8080` |
| Mount path | `--path` | `TRAC_MCP_PATH` | `path` | `/mcp` |
| Bearer token | *(none -- see below)* | `TRAC_MCP_AUTH_TOKEN` | `auth_token` | unset |
| OIDC per-user RPC URL | -- | `TRAC_MCP_OIDC_RPC_URL` | `oidc_rpc_url` | unset |
| Accept plain http for that URL on a non-loopback host | -- | `TRAC_MCP_OIDC_ALLOW_INSECURE_HTTP` | `oidc_allow_insecure_http` | `false` |
| Serve protocol 2026-07-28 too | -- | `TRAC_MCP_MODERN_PROTOCOL` | `modern_protocol` | `false` |
| Allow unauthenticated non-loopback bind | `--allow-unauthenticated` | -- | `allow_unauthenticated` | `false` |
| Extra allowed `Host` headers | -- | `TRAC_MCP_ALLOWED_HOSTS` (comma-separated) | `allowed_hosts` | `[]` |
| Extra allowed `Origin` headers | -- | `TRAC_MCP_ALLOWED_ORIGINS` (comma-separated) | `allowed_origins` | `[]` |
| File tools may use server paths | `--file-access {local,off}` | `TRAC_MCP_FILE_ACCESS` | `file_access` | `off` for http, `local` for stdio |
| Largest inline file-tool result | -- | `TRAC_MCP_MAX_INLINE_BYTES` | `max_inline_bytes` | `5242880` (5 MiB) |
| Directory for holds against a restart | -- | `TRAC_MCP_RESTART_HOLDS_DIR` | `restart_holds_dir` | unset |
| Restart notice file | -- | `TRAC_MCP_RESTART_NOTICE_FILE` | `restart_notice_file` | unset |

```yaml
# .trac_mcp/config.yaml
server:
  transport: http
  host: 127.0.0.1
  port: 8080
  path: /mcp
  auth_token: ${TRAC_MCP_AUTH_TOKEN}
  allow_unauthenticated: false
  modern_protocol: false
  allowed_hosts: []
  allowed_origins: []
  file_access: "off"      # quoted: YAML reads a bare off as false (also accepted)
  max_inline_bytes: 5242880
  restart_holds_dir:      # unset: no hold tools
  restart_notice_file:    # unset: no notice
```

**There is deliberately no `--auth-token` CLI flag.** Command-line arguments are visible to every user on the host via the process list; the token must come from `TRAC_MCP_AUTH_TOKEN` or the YAML `server:` section instead.

## Authentication

When `auth_token` is set, every request to the MCP endpoint (not `/healthz`) must carry:

```
Authorization: Bearer <token>
```

A missing or incorrect token gets `401 Unauthorized` with a `WWW-Authenticate: Bearer` header. The comparison uses `secrets.compare_digest` (constant-time), checked against *every* configured token -- the static one and every identity's (see below) -- rather than stopping at the first match, so response timing never reveals which token, if any, was presented. When no token and no identities are configured, the endpoint is open to anyone who can reach it -- see Bind Safety below for when that's disallowed.

This is a single static shared secret, not per-user OAuth. The MCP SDK's OAuth machinery (`mcp.server.auth.*`) is a separate, larger feature and is out of scope here. For per-caller credentials without full OAuth, see Multiple Identities below.

## Multiple Identities (`TRAC_IDENTITIES`)

By default every request that presents a valid token -- the static `TRAC_MCP_AUTH_TOKEN` -- reaches Trac as the single identity `TRAC_USERNAME`/`TRAC_PASSWORD` configured for the whole process. Ticket #102 adds an alternative: a `TRAC_IDENTITIES` file mapping several *distinct* bearer tokens to their own Trac username/password, so one shared daemon can serve several callers under their own Trac identities instead of one process per identity.

```bash
TRAC_IDENTITIES=/path/to/identities.yml \
  trac-mcp-server --transport http --host 127.0.0.1 --port 8080
```

```yaml
# identities.yml -- YAML or JSON, ${VAR} interpolated from .env just like
# TRAC_INSTANCES.
identities:
  alice:
    token: ${ALICE_MCP_TOKEN}
    username: ${ALICE_TRAC_USER}
    password: ${ALICE_TRAC_PASSWORD}
    instances:              # optional: scope this identity (ticket #110)
      - /trac_test
  bob:
    token: ${BOB_MCP_TOKEN}
    username: ${BOB_TRAC_USER}
    password: ${BOB_TRAC_PASSWORD}
```

A request whose `Authorization: Bearer <token>` matches one of these resolves as that identity for the rest of that call: the default instance (and any declared/ad-hoc instance that doesn't set its own username/password) is reached using the identity's credentials instead of the process's own `TRAC_USERNAME`/`TRAC_PASSWORD`. The legacy static `TRAC_MCP_AUTH_TOKEN`, if still configured alongside identities, keeps resolving to no identity at all -- a caller using it gets the same behaviour as before this ticket.

**Precedence: a declared instance's own explicit credentials always win over the caller's identity.** If `instances:` (or `TRAC_INSTANCES`) gives an instance its own `username`/`password`, every token holder reaches that instance through those explicit credentials, never their own -- otherwise one identity's password could reach a host a *different* declared instance deliberately points credentials at. Only *inherited* credentials (the default instance itself, a declared instance that leaves username/password unset, or ad-hoc same-host addressing) are replaced by the caller's identity.

Validation, at startup:

- every identity needs a non-empty token, username, and password;
- every token must be unique, including against `TRAC_MCP_AUTH_TOKEN`;
- `TRAC_IDENTITIES` on the `stdio` transport is an error -- there is no per-request signal (a bearer header) for stdio to read an identity from;
- `TRAC_IDENTITIES` together with `allow_unauthenticated` and no `TRAC_MCP_AUTH_TOKEN` is an error -- declaring identities and then opting the endpoint out of authentication is contradictory, since no caller could ever present a token to be resolved as one of them.

Identities alone (no static token) still gate every request, so they satisfy the same bind-safety rule `TRAC_MCP_AUTH_TOKEN` does: a non-loopback bind is allowed once `TRAC_IDENTITIES` is configured, without also requiring a static token.

**Loaded once at startup; changing identities needs a restart.** Unlike `TRAC_INSTANCES` (which reloads on an mtime change), there is no live-reload here.

**A deployment using only `TRAC_MCP_AUTH_TOKEN` -- no `TRAC_IDENTITIES` at all -- behaves exactly as it did before ticket #102.** Nothing about the single-identity path changes.

### Restricting an identity to some instances (ticket #110)

An identity's reach is otherwise whatever its Trac user's permissions allow. Two paths make plain HTTP requests with the caller's credentials that the per-user `XML_RPC` permission does not gate (`ticket_render_check`'s page fetch, and the cross-instance link-target probes), so the server enforces a scope itself.

- `instances:` on an identity entry -- a YAML list, or a comma-separated string (what `${VAR}` interpolation yields) -- scopes that identity. Each entry is a `/path` on the default instance's host or an absolute `http(s)://` URL. Absent means unrestricted.
- `TRAC_ALLOWED_INSTANCES` (comma-separated, same entry forms) scopes the *default* credentials, i.e. a caller with no identity. An identity without `instances:` is unrestricted and is not bound by it.

The check is an exact match on the *resolved* instance URL (trailing slash ignored), so a declared instance name or full URL cannot route around it, and a non-canonical spelling such as `/trac_test/../auto_pm` is refused, not normalised. A refused call returns the `instance_not_allowed` error before any client is created. `list_instances` shows a scoped caller only its allowed instances (plus an `allowed` field). A cross-instance link target outside the scope is not fetched and is reported as the advisory `target_check_not_allowed`, which does not block a write.

Separately from the allowlist (ticket #267), the link probe follows a redirect only within the origin of the link it was asked about. A dispatcher that redirects to another host or port is not followed: the target is reported as the advisory `target_check_redirected` (not verified, not necessarily clean), which does not block a write, rather than from what the other host answered.

Startup errors: an empty `instances:` list or an empty `TRAC_ALLOWED_INSTANCES` (never read as "deny all"), an entry that is neither a `/path` nor an http(s) URL, and a `TRAC_URL` that is not on its own `TRAC_ALLOWED_INSTANCES`.

### Isolating an identity from the wiki or from tickets (Trac /trac_mcp_server #320)

To keep a caller from reading the wiki, or tickets, give it an identity whose Trac account lacks `WIKI_VIEW`, or `TICKET_VIEW`. Trac then checks reads and renders as that account. A [permissions file](tool-architecture.md#permission-filtering) is not a substitute: it limits which tools and arguments this server accepts, for the whole process, and not what the Trac account can read.

**On Trac 1.6 this works for the wiki, but not fully for tickets.** Measured with XML-RPC API 1.2.0 and two restricted accounts:

- **Without `WIKI_VIEW`**, no wiki page name or text came back: `[[TitleIndex]]` and `[[RecentChanges]]` rendered empty, and search, recent changes, the timeline and `user_activity` held ticket entries only.
- **Without `TICKET_VIEW`**, Trac still gives ticket data away (Trac /trac_mcp_server #362):
  - `[[TicketQuery]]` with `format=table` and `group=<field>` prints that field, `summary`, `description` and `cc` included, of tickets the account may not view. `format=count` and `rawcount` count them, and a table with more than one page shows their total ("6 - 10 of 130"), so ticket text can be guessed with `description~=text`. Trac has known this since 2008 ([its ticket 7608](https://trac.edgewall.org/ticket/7608), still open in December 2026) and this project ships no fix. On an instance with such an account, set `trac.ticket.query.TicketQueryMacro = disabled` in the `[components]` section of `trac.ini`; the macro is then gone for everyone there, `[[TicketQuery(...)]]` renders as a link to a missing page, and this server's link check refuses a write that contains it as `missing_local_target`.
  - Trac's own report pages count such tickets and head the groups with their values. The account needs `REPORT_VIEW` for that, which `anonymous` holds by default.
  - The XML-RPC method `ticket.getActions` names the owner of any ticket. The `ticket_actions` tool does not pass that on, but a direct call does.
  - Search, the timeline and `user_activity` held wiki entries only.
- **Either way**, `[[Image]]` shows the description of an attachment whose file name the caller knows (Trac /trac_mcp_server #363). A macro from a Trac plugin, such as `[[Include]]`, was not measured and has to check permissions itself.

Conditions, all of them on the Trac side or in the server's config:

- **No group grants the permission.** With Trac's default permission policy grants only add up, so an account also has whatever `anonymous` and `authenticated` hold on that instance, and by default `anonymous` holds both VIEW permissions.
- **The write permissions are taken away too.** The VIEW permissions stop reads only: with `WIKI_MODIFY`, which `authenticated` holds by default, the account can overwrite a page it cannot read by calling XML-RPC directly.
- **Every instance the account can log in to is covered.** Trac instances that share one account file accept the same login, and `instances:` above limits only what goes through this server.
- **The instance does not set its own credentials.** A declared instance with an explicit `username`/`password` is reached with those, not with the caller's (see the precedence rule above).

What such an account runs into (for the first three, the messages say so since Trac /trac_mcp_server #361):

- **Without `WIKI_VIEW`, the link check before a write never runs.** Trac's `wikiToHtml` needs that permission, so a write that carries text is stored with a note that it is UNCHECKED, which names the missing permission, and `convert_preview` fails.
- **Without `WIKI_VIEW`, `ticket_render_check` does not verify wiki links.** Trac marks each one `forbidden`, whether the page exists or not. The tool reports them in one advisory finding per section (the description, or a comment), `local_target_forbidden`, which never blocks a write.
- **Without `TICKET_VIEW`, a wiki write with a `#N` link to an existing ticket is refused** as `missing_local_target`: for a `#N` or `ticket:N` link Trac renders a ticket the account may not view like one that does not exist, and an `attachment:` link to a file on it likewise. The message names both possibilities, and for a `changeset:` or `log:` link it quotes the reason Trac gives. The `preview-checks: allow missing_local_target` comment lets the write through.
- **Existence is not hidden everywhere.** XML-RPC answers 404 for a ticket or attachment that does not exist and 403 for one the account may not view, `ticket_actions` answers for a ticket the account may not view, and a `comment:N:ticket:M` link renders as `forbidden` if the comment exists and `missing` if not.

## File Access (`file_access`)

Seven tools move files: `wiki_file_push`, `wiki_file_pull`, `wiki_file_detect_format`, and the ticket and wiki `*_attachment_put`/`*_attachment_get` pairs. Each takes its bytes inline (`content`, or `content_base64` for attachments, line-wrapped or not), and where `file_access` is `off` returns them inline. Each also accepts a `file_path`/`output_path` -- but that path is resolved on **the server's** filesystem, which over http is not the caller's: a caller's path does not exist there, and nothing confines a path to anything narrower than what the server process can read or write.

So over http those path arguments are refused by default (`file_access: off`), with a `permission_denied` error naming the alternative. Set `file_access: local` only where every bearer-token holder may read and write the server process's files -- in practice, a server that runs on its callers' own machine. stdio defaults to `local`, since a stdio server always does. With `local`, the output tools keep their original contract -- `file_path`/`output_path` is required -- so a stdio model that forgets the path gets an error, not an attachment's bytes in its transcript.

To move a file from the caller's machine, run the [`trac-mcp` CLI](cli.md#trac-mcp) there. It reads and writes the local file and calls the same tools over this transport with the inline forms, so the bytes never pass through a model's transcript and the call keeps the caller's identity, Markdown conversion and the link gate.

An inline payload larger than `max_inline_bytes`, in either direction, is refused rather than truncated. Raising `max_inline_bytes` also raises the request body limit (see [Endpoints](#endpoints)). A reverse proxy in front of the server has its own request-size limit (nginx's `client_max_body_size` defaults to 1 MB), which caps what `wiki_file_push` and `*_attachment_put` can send inline. Set it to at least the server's body limit.

## OIDC Per-User Auth

For a shared deployment where a single `trac-mcp-server` process serves many different people through one gateway (e.g. LibreChat, where each person already has their own Keycloak/OIDC login), the static bearer token above is the wrong tool -- it authenticates *the gateway*, not the individual user, so every Trac action would be attributed to (and limited by the permissions of) one shared identity.

`TRAC_MCP_OIDC_RPC_URL` switches the server into per-user mode instead: every request must carry the caller's own OIDC access token in the standard `Authorization: Bearer <token>` header, and that token is forwarded verbatim to the URL configured there. `trac-mcp-server` does not verify the token -- it trusts whatever sits in front of that URL (typically Apache + `mod_auth_openidc`, validating the token against your identity provider's JWKS and mapping it to a Trac username) to accept or reject it. Two things read the payload without checking the signature, and neither grants access: the expiry check (`exp`, see below) and `user_activity`, which takes the signed-in account from the claim `TRAC_MCP_OIDC_USER_CLAIM` names (default `preferred_username`). That claim must be the one the proxy maps to the Trac user (`OIDCOAuthRemoteUserClaim`), or the tool reports another account's activity, usually none, as complete. There is no fallback: a request without a bearer token gets `401 Unauthorized` before it ever reaches tool dispatch, and `TRAC_USERNAME`/`TRAC_PASSWORD` are not required in this mode (the URL may come from `TRAC_MCP_OIDC_RPC_URL` or `server.oidc_rpc_url` in the YAML) -- there is deliberately no shared service-account identity for a call to silently fall back to.

The standard header is used deliberately, not a custom one: an MCP client that performs its own OAuth flow per server (see the LibreChat example below) has no way to attach anything but a normal `Authorization` header -- it's acting as a generic OAuth client, not driving a bespoke per-server header scheme.

```bash
TRAC_MCP_OIDC_RPC_URL=https://trac.example.com/trac-api/login/xmlrpc \
  trac-mcp-server --transport http --host 127.0.0.1 --port 8080
```

```yaml
# .trac_mcp/config.yaml
server:
  transport: http
  oidc_rpc_url: ${TRAC_MCP_OIDC_RPC_URL}
  # oidc_allow_insecure_http: true  # only for a plain http URL on a non-loopback host
```

**Trac/Apache side.** This needs a *second* WSGI entry point onto the same Trac environment, distinct from the one used for the Basic/LDAP path, protected by `mod_auth_openidc` instead:

```apache
OIDCOAuthVerifyJwksUri   https://your-idp.example.com/realms/YOUR_REALM/protocol/openid-connect/certs
OIDCOAuthRemoteUserClaim preferred_username

WSGIScriptAlias /trac-api /path/to/trac.wsgi
<Location "/trac-api">
    AuthType oauth20
    AuthName "trac-api"
    Require claim aud:trac-mcp-api
    # ... plus whatever authorizes the mapped REMOTE_USER (LDAP group, etc.)
</Location>
```

`TRAC_MCP_OIDC_RPC_URL` must point at that Location's XML-RPC endpoint (here, `.../trac-api/login/xmlrpc`) -- not necessarily the same path suffix as the default Basic/LDAP endpoint (`.../login/rpc`), since it's a separate Apache `Location` block that can be mounted and routed however your Trac/XML-RPC plugin setup requires.

**The URL is checked at startup.** It must be an absolute `http` or `https` URL with a host, and plain `http` is refused unless the host is loopback, because every request forwards a user's access token to this URL. For a network where unencrypted traffic to Trac is an accepted risk, set `TRAC_MCP_OIDC_ALLOW_INSECURE_HTTP=true` (or `server.oidc_allow_insecure_http: true`); the server then logs a warning at startup. The variable is refused outside the http transport: stdio has no per-request token to read.

**A token Trac refuses gets a `401` with `error="invalid_token"` on the next request.** A request without a bearer token, and one whose JWT is past its `exp` (or within 30 s of it), is answered `401` before it reaches a tool. Any other token Trac rejects (a revoked JWT, an expired opaque token, a token that lapses while a tool runs) is only found out when the tool calls Trac: the refused call itself reports the error as tool-result text with HTTP 200, because its streamed response has already started, and the server remembers the token (as a SHA-256 digest, for up to five minutes, 1024 tokens at most) and answers the next request carrying it `401 invalid_token`, which is what makes a client such as LibreChat refresh its token.

**Mutually exclusive with the static bearer token.** `TRAC_MCP_AUTH_TOKEN` and `TRAC_MCP_OIDC_RPC_URL` cannot both be set -- `validate_server_config()` rejects that combination at startup. Both would be read off the same `Authorization` header for different purposes: a static shared secret can never equal an arbitrary per-user token, so every real caller would fail the comparison. In this mode, the "who may reach this endpoint" concern is instead handled by not exposing it beyond the trusted network (e.g. no published port in `docker-compose.yml`, matching the example below) plus the fact that Trac's own Apache layer rejects any token it doesn't recognize. The token is not checked until a tool calls Trac, so an unauthenticated caller that does reach the container can still open sessions, up to the limit of 10,000. What each of them holds is bounded (see [Endpoints](#endpoints) for the body limits, the refusal of a dense `initialize` and the thresholds after which the last request is dropped). A caller who fills the limit keeps new clients out (`503`) until those sessions idle out, 30 minutes after it stops (in this mode an idle session is closed after 30 minutes, not 24 hours). Keep the endpoint off untrusted networks.

**Multiple instances (`instance` argument) are not supported in this mode.** OIDC per-user auth serves only its single configured Trac endpoint; a tool call passing `instance` (other than `"default"`) is rejected with a clear error rather than silently ignored. `wiki_conventions` reading a style page that lives on another instance is refused the same way (`permission_denied` on the style page record), rather than served with the startup credentials.

**`list_instances` reports only this endpoint, and the write gate status** (`write_gate`, from the caller's client, which carries the startup config). It makes no outbound call in this mode: project discovery would need Basic credentials, and the only ones available belong to the shared account, which no caller may act as.

**A runnable setup.** [`examples/oidc/`](../../examples/oidc/README.md) starts Keycloak, Apache with `mod_auth_openidc` and Trac, with two test users, and checks that each caller's writes are attributed to them.

**Caching.** A `TracClient` is built once per distinct token and reused for subsequent calls (bounded to the 256 most recently used tokens, evicted oldest-first, closing the evicted client's connections) -- so a user's session doesn't pay the cost of a new HTTP connection pool on every tool call, without holding tokens past their natural turnover.

```bash
# Missing Authorization header -> 401, before JSON-RPC dispatch:
curl -s -o /dev/null -w '%{http_code}\n' -XPOST http://127.0.0.1:8080/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'

# With it, the caller's own Keycloak/OIDC access token is forwarded to Trac:
curl -s -XPOST http://127.0.0.1:8080/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -H "Authorization: Bearer $USER_OIDC_ACCESS_TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
```

### LibreChat Integration

LibreChat supports a per-MCP-server OAuth flow matching the pattern above: it performs its own Authorization Code + PKCE exchange against your identity provider (using a dedicated IdP client registered for this MCP server) and attaches the resulting per-user access token to every request as `Authorization: Bearer <token>` -- no header configuration needed on the LibreChat side, since it's a generic OAuth client, not something forwarding a custom header. In `librechat.yaml`:

```yaml
mcpServers:
  trac:
    type: streamable-http
    url: http://trac-mcp:8080/mcp
    requiresOAuth: true
    oauth:
      authorization_url: https://your-idp.example.com/realms/YOUR_REALM/protocol/openid-connect/auth
      token_url: https://your-idp.example.com/realms/YOUR_REALM/protocol/openid-connect/token
      client_id: trac-mcp
      client_secret: '...'
      redirect_uri: https://your-librechat-host/api/mcp/trac/oauth/callback
      scope: 'openid profile email offline_access'
      token_endpoint_auth_methods_supported: ['client_secret_post']
      code_challenge_methods_supported: ['S256']
```

This needs a dedicated Keycloak client (`trac-mcp` above) distinct from LibreChat's own login client, with the redirect URI registered, PKCE (`S256`) enabled, and its issued tokens carrying whatever `aud` claim your Apache `<Location "/trac-api">` block requires (see the `Require claim aud:...` line above) -- typically via an audience mapper on that client.

## Restart Notice and Holds

Restarting a shared server drops every session on it. Two settings help with that. Both are off by default and independent of each other, and both work over stdio too.

- `restart_notice_file`: a **notice** the operator writes. Its text is added to every tool result while it is valid, so sessions learn that a restart is coming or that a new release is running.
- `restart_holds_dir`: **holds**, with which a session asks a deploy to wait for a limited time. It adds the tools [`restart_hold_take`](mcp-tools.md#restart_hold_take), [`restart_hold_release`](mcp-tools.md#restart_hold_release) and [`restart_hold_list`](mcp-tools.md#restart_hold_list). A hold is a request: the server itself does not stop a restart. `--read-only` leaves only the list.

Each takes an absolute path. A relative path, or a notice file inside the holds directory, is refused at startup.

### Directory ownership

- The **holds directory** is written by the account the server runs as.
- The **notice file and its directory** must **not** be writable by that account. A symlink planted there would redirect a privileged program that writes the notice.

The server creates neither directory. At startup it logs a warning, and starts anyway, when the holds directory is missing or not writable, or when the notice file or its directory is writable by the server. An absent notice file is normal. While the holds directory is missing or the server lacks permission to list or search it, the hold tools answer `server_error` rather than report no holds.

### File formats

Both kinds of file are `key=value` lines, UTF-8, at most 4096 bytes, with times in epoch seconds (1 to 12 digits). Lines end with `\n`; a `\r` is not stripped. Unknown keys are ignored.

The notice:

```
text=A new release is being deployed
ends=1800003600
hold_before=1800000600
```

| Key | Required | Meaning |
|-----|----------|---------|
| `text` | Yes | The message. Non-printable characters are removed, and it is cut at 300 characters |
| `ends` | Yes | The notice is valid while the time is before this |
| `hold_before` | No | When new holds stop |

With `hold_before`, a hold taken before that time lasts 10 minutes at most, and from that time on new holds are refused (`restart_imminent`) until the notice ends. Without it the notice is information only. Holds already taken are not changed.

A hold, named `<8 lowercase hex digits>.hold`, mode 0644:

```
expires=1800000600
taken=1800000000
holder=#12, session a1b2, workstation
reason=batch update of 40 tickets
```

All four keys are required. `holder` is 1 to 100 and `reason` 1 to 200 printable characters. A hold is active while the time is before `expires`, so it survives a restart. At most 20 are active at once. Expired files are deleted by the next take or list. Any session may release any hold.

A file is ignored when it is not a regular file (a symlink, FIFO or directory), cannot be read, is larger than 4096 bytes, is not UTF-8, has a non-empty line without `=` or a repeated key, lacks a required key, or has a time that is not 1 to 12 digits. Such a file is logged at WARNING once per version; an ignored hold is neither listed, counted nor deleted. A notice with no text left after cleaning is ignored without a log line, as are an expired notice and other file names in the holds directory.

### In tool results

While the notice is valid, every tool result, errors included, ends with a text block `[notice: <text>]`, and a `structuredContent` object also gets `server_notice`. The file is read after the call has run. Schema-validation errors (`Input validation error: ...`) carry no notice.

With [OIDC per-user auth](#oidc-per-user-auth) the notice is only in `structuredContent`, so that JSON in the result text stays parseable; a result without `structuredContent` carries none.

`restart_holds_dir` together with OIDC per-user auth is refused at startup: the hold tools make no Trac call, so nobody would have checked the caller's token. The notice file alone is accepted.

`GET /healthz` gets `"restart_holds": true` when the holds directory is set, so a deploy script can tell whether the running release takes holds.

### For a deploy script

- Write the notice to a temporary name in the same directory, then rename it over the notice file, so the server never reads half a file.
- Set `ends` well past the longest wait, that is, later than the longest hold still possible (60 minutes) plus the restart: an expired notice also lifts the refusal of new holds.
- Read the holds directory 2 seconds after `hold_before`, because a hold accepted just before that time can appear a moment later.
- Read only regular files named `<8 hex>.hold`, not symlinks. Skip dot-files (holds being written) and holds past `expires`.
- Treat `holder` and `reason` as untrusted: strip control characters before printing them.
- The server's account can change the holds directory while the script reads it, so read it from an unprivileged account.

Write a notice that stops new holds in 10 minutes and ends in two hours:

```sh
#!/bin/sh
# usage: write-notice NOTICE_FILE
set -eu
notice=$1
now=$(date +%s)
tmp="$(dirname "$notice")/.notice.$$"
printf 'text=%s\nends=%s\nhold_before=%s\n' \
    'A new release is being deployed' \
    "$((now + 7200))" "$((now + 600))" > "$tmp"
chmod 0644 "$tmp"
mv -f "$tmp" "$notice"
```

List the active holds. It exits 2 when it cannot read the directory, which must not count as "no holds". Characters outside printable ASCII are shown as `?`:

```sh
#!/bin/sh
# usage: list-holds HOLDS_DIR
export LC_ALL=C
dir=$1
[ -d "$dir" ] && [ -r "$dir" ] && [ -x "$dir" ] || exit 2
now=$(date +%s)
hex='[0-9a-f]'

field() {
    printf %s "$(sed -n "s/^$1=//p" "$2")" | tr -c ' -~' '?'
}

for file in "$dir"/$hex$hex$hex$hex$hex$hex$hex$hex.hold; do
    [ -f "$file" ] && [ ! -L "$file" ] || continue
    [ "$(wc -c < "$file")" -le 4096 ] || continue
    expires=$(sed -n 's/^expires=//p' "$file")
    case $expires in '' | *[!0-9]*) continue ;; esac
    [ "${#expires}" -le 12 ] && [ "$expires" -gt "$now" ] || continue
    name=${file##*/}
    printf '%s until %s by %s: %s\n' "${name%.hold}" "$expires" \
        "$(field holder "$file")" "$(field reason "$file")"
done
```

## Bind Safety

The server refuses to start `--transport http` bound to a **non-loopback** host (anything other than `127.0.0.1`, `localhost`, or `::1`) unless *either*:

- `TRAC_MCP_AUTH_TOKEN` (or `server.auth_token`) is set, **or**
- `--allow-unauthenticated` (or `server.allow_unauthenticated: true`) is explicitly passed.

```
ERROR: Server configuration error: Refusing to bind non-loopback host '0.0.0.0' for
the http transport without authentication. Set TRAC_MCP_AUTH_TOKEN (or the
server.auth_token config value), or pass --allow-unauthenticated to explicitly opt out.
```

This exists because the server holds the operator's Trac credentials -- an open, unauthenticated `0.0.0.0` bind would let anyone on the network read and write Trac through those credentials. `--allow-unauthenticated` exists for trusted-network / development use; prefer setting a token instead.

## DNS-Rebinding Protection

The MCP endpoint validates the `Host` header (and, if present, `Origin`) against an allow-list, rejecting mismatches with `421`. The default allow-list covers loopback on any port (`127.0.0.1:*`, `localhost:*`) plus the exact configured `host:port`. If a client reaches this server by a name other than what it's bound to -- a reverse proxy that changes the `Host` header, or a docker-compose service name like `trac-mcp:8080` -- add it via `TRAC_MCP_ALLOWED_HOSTS` (and, for browser clients, `TRAC_MCP_ALLOWED_ORIGINS`), or the YAML `server:` section's `allowed_hosts`/`allowed_origins`. A set variable replaces the YAML list rather than extending it, so list every name there; an empty variable counts as unset.

A `Host` entry matches exactly, or by a trailing `:*` for any port (`host:*` needs a port in the header): write `host[:port]` or `host:*`. An `Origin` entry is compared with its scheme. A wrongly formed entry is accepted and never matches.

```bash
TRAC_MCP_ALLOWED_HOSTS=trac-mcp:8080,trac-mcp:*
TRAC_MCP_ALLOWED_ORIGINS=http://trac-mcp:8080
```

`/healthz` is not subject to this check, so container health probes work regardless of the `Host` header they send.

## Reverse Proxies and TLS

`trac-mcp-server` does not terminate TLS itself. For anything beyond loopback/trusted-network use, put a reverse proxy (nginx, Caddy, an ingress controller) in front, terminate TLS there, and keep `trac-mcp-server` bound to `127.0.0.1`. Make sure the proxy forwards the `Authorization` header unmodified, and add the proxy's public hostname to `allowed_hosts` if it differs from what the server would otherwise expect.

## Browser Clients (Out of Scope)

Browser-based MCP clients need CORS support -- an `Access-Control-Allow-Origin` response header, with `Mcp-Session-Id` explicitly exposed via `Access-Control-Expose-Headers` so the browser's JS can read it. This is **not implemented**; the http transport as shipped targets non-browser clients (CLI tools, server-to-server integrations, `claude mcp add --transport http`). Add CORS middleware yourself if you need browser access, being careful with the allowed-origin list for the same reason `allowed_hosts` matters above.

## Logging

Unlike stdio (which must keep stdout clean for JSON-RPC, so it logs to a file by default, or to stderr when the file is disabled, and never to stdout), the http transport logs to stderr, plus a file only when `--log-file` or the `LOG_FILE` environment variable names one (there is no default file), like the CLI. `uvicorn` and `uvicorn.access` are silenced to `WARNING` unless the level is DEBUG (`TRAC_DEBUG=true`, `LOG_LEVEL=DEBUG` or `logging.level: DEBUG`). The file and level settings are described in [Configuration](configuration.md#logging).

## Verifying

```bash
# Health check (unauthenticated)
curl -s http://127.0.0.1:8080/healthz

# Without a token configured, calls succeed directly:
curl -s -XPOST http://127.0.0.1:8080/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'

# With a token configured:
curl -s -XPOST http://127.0.0.1:8080/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -H "Authorization: Bearer $TRAC_MCP_AUTH_TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
```

Or register it as a real MCP server:

```bash
claude mcp add --transport http trac http://127.0.0.1:8080/mcp \
  --header "Authorization: Bearer $TRAC_MCP_AUTH_TOKEN"
```

---

[Back to Reference Overview](overview.md)
