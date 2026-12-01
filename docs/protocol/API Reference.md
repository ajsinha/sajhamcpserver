# SAJHA MCP Server: API Reference

This page lists every HTTP and WebSocket route the server registers, grouped by the module in `sajha/routes/` that defines it. All modules are included in `sajha/app.py` without an extra prefix, so the paths below are the full paths. These modules set a router prefix: `admin_routes.py` (`/admin`), `studio_routes.py` (`/studio` for pages, `/admin/studio` for actions), `api_import_routes.py` (`/studio`, `/admin/studio/api-import`, `/api/studio/api-import`) `describe_routes.py` (`/studio`, `/admin/studio/describe`, `/api/studio/describe`), `studio_llm_routes.py` (`/studio`, `/admin/studio/llm`, `/api/studio/llm`) and `planner_editor_routes.py` (`/studio`, `/admin/studio/planners`, `/api/studio/planners`); their paths are shown with the prefix applied. `tests/test_documentation_rot.py` fails when a registered route is missing from this page.

The examples assume the default address `http://localhost:3002` (`server.port`, env `SERVER_PORT`).

FastAPI also serves its generated docs: `GET /api/docs` (Swagger UI, with its OAuth helper page `GET /docs/oauth2-redirect`), `GET /api/redoc` and `GET /openapi.json`, all without authentication. Static assets are mounted at `/static`.

**Auth column legend** used throughout:

| Value | Meaning |
|---|---|
| none | No credential checked. |
| optional | Credentials are read if present (they change what is shown) but not required. |
| user | Any valid credential (`require_auth`): SAJHA JWT, `sja_` API key or the `sajha_token` cookie. |
| admin | A user with the admin role (`require_admin`). API keys never qualify: they authenticate with the `api_consumer` role and `is_admin = false`. |
| studio | MCP Studio access (`require_studio`): a user with the admin role, or whose role has the `studio` permission (resource type `studio`, actions `*` or `use`; the seeded `developer` role has it). API keys never qualify. |
| MCP | MCP transport rules: see [MCP endpoints](#2-mcp-endpoints). |

---

## 1. Authentication

### 1.1 Credentials for REST calls

`AuthManager.authenticate_request` (`sajha/auth/__init__.py`) tries these in order and uses the first that validates:

1. `Authorization: Bearer <jwt>`: a SAJHA login JWT (HS256, from `POST /api/auth/login`).
2. `X-API-Key: sja_...`: an API key (from `/account/apikeys` or `/admin/apikeys`).
3. `Authorization: sja_...`: the same API key sent bare in the `Authorization` header.
4. Cookie `sajha_token`: the JWT the web UI stores at login (`POST /login`).

An API key with an owner authenticates as that user, with the user's roles, and its `tool_access_mode` and tool list narrow what it may see and run; a key without an owner authenticates as `apikey:<key name>` with the single role `api_consumer`, and its mode and list alone decide, on REST, MCP and A2A alike ([API keys](../security/Security%20Model.md#api-keys)). SAJHA JWTs carry the user's roles and can be revoked ([Revocable sign-in](../security/Security%20Model.md#revocable-sign-in)). JWT lifetime is `auth.jwt.expiry_minutes` (env `JWT_EXPIRY`, default 60); the web cookie's `max_age` follows it (at least a minute), and its `Secure` flag is `auth.cookie.secure`.

The OpenAI-compatible routes (`/v1/*`, section 4.23) authenticate on their own: an API key as `Authorization: Bearer sja_...` (the form OpenAI SDKs send), and the cookie only when `ai.openai_api.cookie_auth` is on.

**OAuth access tokens are not accepted on the REST API.** They are minted for the MCP resource and are validated only on the MCP endpoints (`sajha/auth/oauth/resource_server.py`); see [OAuth Guide](OAuth%20Guide.md).

```bash
# Bearer JWT
TOKEN=$(curl -s -X POST http://localhost:3002/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"user_id":"admin","password":"admin123"}' | jq -r '.token')
curl -H "Authorization: Bearer $TOKEN" http://localhost:3002/api/metrics

# API key
curl -H "X-API-Key: sja_your_key_here" http://localhost:3002/api/metrics
```

(`admin`/`admin123` is the seeded account from `db/scripts/<dialect>/seed.sql`; change it.)

### 1.2 Auth routes (`auth_routes.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/api/auth/login` | none | JSON login; returns a JWT and `password_change_required`. Too many failed sign-ins from one IP: 429; a locked account: 423 ([Security Model](../security/Security%20Model.md#web-login-and-passwords)). |
| GET | `/account/password` | user | Change-password page (also in the user menu). |
| POST | `/account/password` | user | Change-password form (`current_password`, `new_password`, `confirm_password`); sets a fresh cookie. |
| POST | `/api/auth/change-password` | user | `{"current_password", "new_password"}`; returns `{"success": true, "token": <new JWT>}`. Every other session of the user ends. Not for API keys. |
| POST | `/api/admin/users/{uid}/password` | admin | Reset a password: `{"password", "must_change_password": true}`; also unlocks the account and ends the user's sessions. |
| POST | `/api/auth/logout` | none | Revoke the presented SAJHA JWT (`Authorization: Bearer` or the cookie) until it expires; clears the cookie. `{"success": true, "revoked": true}`, plus `idp_logout_url` (the identity provider's end-session URL) when single sign-on started the session. |
| POST | `/api/auth/sessions/revoke` | user (not an API key; cookie callers send `X-CSRF-Token`) | Sign out everywhere: every SAJHA JWT and built-in OAuth token of the caller stops working, this one included. |
| POST | `/account/sessions/revoke` | user (form, CSRF) | The "Sign out everywhere" button on `/account/apikeys`; then redirects to `/login`. |
| POST | `/api/admin/users/{uid}/sessions/revoke` | admin (not an API key) | End every session of a user; returns the new `token_version`. |
| GET | `/login` | none | Login page (HTML), with a "Sign in with ..." button when single sign-on is on. With `auth.sso.auto_redirect`, redirects to `/auth/sso/login` (keeping `?next=`) unless `?local=1`. |
| POST | `/login` | none | Login form (`user_id`, `password`); signs out the browser's previous session, sets the `sajha_token` cookie and redirects to `?next=` (local paths only) or `/dashboard`. Same throttle (429) and lockout (423) as the JSON login. |
| GET | `/logout` | none | Revokes the session token, clears the cookie, redirects to `/`, or to the identity provider's end-session endpoint when single sign-on started the session (`auth.sso.idp_logout`). |
| GET | `/` | optional | Landing page, for everyone (the navbar logo links here); signed in, its buttons lead to `/dashboard` instead of `/login`. |

Console single sign-on (`sso_routes.py`; off unless `auth.sso.enabled`; [Security Model](../security/Security%20Model.md#console-single-sign-on)):

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/auth/sso` | none | `{"enabled", "label", "login_url", "auto_redirect"}`. |
| GET | `/auth/sso/login` | none | Starts an OpenID Connect sign-in (authorization code + PKCE): sets the `sajha_sso` browser-binding cookie and redirects to the identity provider. `?next=` (local paths only) is where the callback lands. 404 when off; 502 when the provider does not answer. |
| GET | `/auth/sso/callback` | none | The provider's redirect (`code`, `state`, or `error`): validates the ID token, maps it to a SAJHA user, starts the session (the `sajha_token` cookie) and redirects to `next`. A refused sign-in renders the login page with the reason (403). |

`POST /api/auth/login` accepts the user id as `user_id`, `username` or `uid`:

```bash
curl -X POST http://localhost:3002/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"user_id":"admin","password":"admin123"}'
```

```json
{"token": "eyJhbGciOiJIUzI1NiIs...", "user": {"user_id": "admin", "user_name": "Administrator", "roles": ["admin"]}}
```

Errors: 400 `{"error": "Missing credentials"}` (or a missing/non-object JSON body), 401 `{"error": "Invalid credentials"}`, 423 for a locked account, 429 when the caller's address is throttled.

---

## 2. MCP endpoints

Defined in `mcp_routes.py` and `ws_routes.py`. The protocol semantics (methods, capabilities, streaming, tasks, MRTR, subscriptions) are covered in [MCP Protocol Guide](MCP%20Protocol%20Guide.md); conformance detail is in [MCP 2026-07-28 Compliance](MCP%202026-07-28%20Compliance.md) and [MCP 2025-11-25 Compliance](MCP%202025-11-25%20Compliance.md). Header-level features (`x-mcp-header`, MCP Apps) are in [MCP Apps and Headers Guide](MCP%20Apps%20and%20Headers%20Guide.md).

**Authentication on MCP endpoints** (`authorize_mcp`): the REST credentials of section 1 always work. What happens without one depends on `mcp.auth.mode`:

| `mcp.auth.mode` | Anonymous request | OAuth bearer token |
|---|---|---|
| `off` (default) | allowed | not validated (only SAJHA JWTs are recognised) |
| `optional` | allowed | validated; invalid token gets 401 `invalid_token` |
| `required` | 401 with `WWW-Authenticate: Bearer resource_metadata="...", scope="..."` | validated; missing scope gets 403 `insufficient_scope` |

Every HTTP MCP route also rejects a disallowed browser `Origin` with 403 (`mcp.allowed_origins`).

| Method | Path | Purpose |
|---|---|---|
| POST | `/mcp`, `/api/mcp` | Streamable HTTP, both eras (below). |
| GET | `/mcp` | With a live `Mcp-Session-Id` and `Accept: text/event-stream`: the 2025-11-25 session's server-to-client SSE stream (`list_changed` notifications; 409 if one is already open, 404 unknown or another user's session, 406 without `text/event-stream`). 405 with `MCP-Protocol-Version` but no session id, or a 2026-07-28 version. The legacy HTTP+SSE stream for clients that send neither header. |
| DELETE | `/mcp`, `/api/mcp` | End a 2025-11-25 session (`Mcp-Session-Id` required): 204, or 404 unknown session, 400 no header. A 2026-07-28 `MCP-Protocol-Version` header gets 405. |
| GET | `/mcp/sse` | Legacy 2024-11-05 HTTP+SSE stream. |
| POST | `/mcp/message` | Legacy 2024-11-05 message endpoint; returns the JSON-RPC response directly. |
| WebSocket | `/mcp/ws` | JSON-RPC over WebSocket text frames. |

`GET /api/mcp` is not registered (404).

### 2.1 `POST /mcp`: 2026-07-28 (stateless)

A request whose `params._meta` carries `io.modelcontextprotocol/protocolVersion` is served statelessly: no `initialize`, no session, `Mcp-Session-Id` ignored. `_meta` must also carry `io.modelcontextprotocol/clientCapabilities`, and the `MCP-Protocol-Version`, `Mcp-Method` and (for `tools/call`, `prompts/get`, `resources/read`, ...) `Mcp-Name` headers must match the body.

```bash
curl -X POST http://localhost:3002/mcp \
  -H "Content-Type: application/json" -H "X-API-Key: sja_key" \
  -H "MCP-Protocol-Version: 2026-07-28" -H "Mcp-Method: tools/call" -H "Mcp-Name: calc_loan_amortization" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"calc_loan_amortization",
       "arguments":{"principal":250000,"annual_rate":6.5,"months":360},
       "_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28",
                "io.modelcontextprotocol/clientCapabilities":{}}}}'
```

### 2.2 `POST /mcp`: 2025-11-25 and earlier (sessions)

Everything else follows the handshake era: `initialize` returns an `Mcp-Session-Id` response header, which the client sends on later requests (unknown id: 404). Notifications and client responses get 202 with no body; JSON-RPC batches get 400 / `-32600`.

```bash
# initialize: note the Mcp-Session-Id response header
curl -i -X POST http://localhost:3002/mcp \
  -H "Content-Type: application/json" -H "X-API-Key: sja_key" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"my-agent","version":"1.0"}}}'

# call a tool in that session
curl -X POST http://localhost:3002/mcp \
  -H "Content-Type: application/json" -H "X-API-Key: sja_key" \
  -H "Mcp-Session-Id: <id from above>" -H "MCP-Protocol-Version: 2025-11-25" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"calc_loan_amortization","arguments":{"principal":250000,"annual_rate":6.5,"months":360}}}'
```

### 2.3 Legacy HTTP+SSE (2024-11-05)

```bash
curl -N -H "X-API-Key: sja_key" http://localhost:3002/mcp/sse
# event: endpoint
# data: /mcp?session=<id>
```

The client POSTs JSON-RPC to the announced `/mcp?session=<id>`; the server answers 202 and delivers the response as an `event: message` on the stream. The stream also carries `notifications/*/list_changed`. Events have IDs, but a reconnect with `Last-Event-ID` does not replay missed events (the tracker is per connection).

### 2.4 WebSocket `/mcp/ws`

Authenticate with a query parameter: `?token=<SAJHA JWT>` or `?api_key=<sja_ key>` (OAuth access tokens are not accepted here). A browser `Origin` outside the `/mcp` allow-list (`mcp.allowed_origins`; loopback origins pass) is closed with 1008 before the upgrade. An invalid credential, or no credential while `mcp.auth.mode` is `required` or `mcp.anonymous.enabled` is false, closes the connection with code 1008. `tools/list` and `tools/call` apply the caller's tool access. Batches are accepted on this transport, and the server pushes `list_changed` notifications.

```python
import asyncio, json, websockets

async def main():
    async with websockets.connect("ws://localhost:3002/mcp/ws?api_key=sja_key") as ws:
        await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}))
        print(await ws.recv())

asyncio.run(main())
```

### 2.5 MCP-shaped REST helpers

These take a JSON-RPC-like body (`{"params": {...}}`) and return a JSON-RPC-shaped result. They are separate from the MCP transports above, need a signed-in caller (401 otherwise), and show only the tools that caller may see (the `tools/list` policy).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/api/resources/list` | user | Tool catalog resource (counting the caller's visible tools) plus the data files (`sajha://data/*`) the caller may read ([Security Model](../security/Security%20Model.md#tool-access)). |
| POST | `/api/resources/read` | user | Reads `sajha://tools/catalog` (`params.uri`: the caller's visible tools) or a data file the caller may read (`-32002` otherwise). |
| POST | `/api/completion/complete` | user | Enum completion for an argument of a tool the caller may see (`params.ref`, `params.argument`). |
| POST | `/api/logging/setLevel` | admin | Sets the server's root log level (`params.level`). |

---

## 3. OAuth and discovery endpoints

Defined in `oauth_routes.py`. Full flow, configuration and client setup: [OAuth Guide](OAuth%20Guide.md).

Browser origins listed in `mcp.auth.cors.allowed_origins` get CORS (no credentials) on the metadata documents, `/oauth/jwks`, `/oauth/token` and `/oauth/register`, not on `/oauth/authorize` ([OAuth Guide](OAuth%20Guide.md#browser-based-clients-cors)).

All of these return **404 `{"error": "not_found"}` while `mcp.auth.mode` is `off`** (the default). The authorization-server endpoints (`/.well-known/oauth-authorization-server`, `/oauth/*`) also return 404 when `mcp.auth.authorization_server` names an external issuer rather than `builtin`; only the protected-resource metadata is served then.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/.well-known/oauth-protected-resource` | none | RFC 9728 metadata for `/mcp`. |
| GET | `/.well-known/oauth-protected-resource/mcp` | none | Same, path-specific form for `/mcp`. |
| GET | `/.well-known/oauth-protected-resource/api/mcp` | none | Metadata for the `/api/mcp` resource. |
| GET | `/.well-known/oauth-authorization-server` | none | RFC 8414 metadata of the built-in authorization server. |
| GET | `/oauth/authorize` | none (cookie used if present) | Consent page (HTML). PKCE `S256` required. Rate limited. |
| POST | `/oauth/authorize` | none (form sign-in or cookie) | Consent decision; redirects to the client with `code`, `state`, `iss`. Sign-in attempts rate limited. |
| POST | `/oauth/token` | client auth (`none`, `client_secret_basic`, `client_secret_post`) | `authorization_code` and `refresh_token` grants; body must be `application/x-www-form-urlencoded`. |
| GET | `/oauth/jwks` | none | Public signing key (JWKS). |
| POST | `/oauth/register` | none | RFC 7591 dynamic client registration. 404 unless `mcp.auth.builtin.dynamic_client_registration: true`. Rate limited. |

```bash
curl http://localhost:3002/.well-known/oauth-protected-resource/mcp
curl http://localhost:3002/.well-known/oauth-authorization-server
```

### A2A discovery (`a2a_routes.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/.well-known/agent.json` | optional | A2A agent card. Skills are the first 50 tools the caller may see; an anonymous caller gets the anonymous policy (`mcp.anonymous.*`), so by default a generic card with no skills. |
| POST | `/a2a` | optional | A2A JSON-RPC (methods below). Without credentials the anonymous policy applies (`mcp.anonymous.*`, 401 when disabled); a tool runs only with execute access; tasks are visible to their creator (and admins). |

The card declares `protocolVersion` (A2A 0.3.0) and the method names and shapes follow that
version. `capabilities.streaming` follows `a2a.streaming.enabled` and
`capabilities.pushNotifications` follows `a2a.push.enabled`
([Configuration Reference](../getting-started/Configuration%20Reference.md#a2a)).

| Method | Params | Result |
|---|---|---|
| `message/send` | `MessageSendParams`: `message` (`parts`: `text` and `data` parts), optional `configuration.pushNotificationConfig` | the `Task` when the call has finished (or, for a watch, while it is armed) |
| `tasks/send` | the same, under the name used before A2A 0.2; `sessionId` and a part's `type` are still read | the `Task` |
| `message/stream` | as `message/send` | an SSE stream (below) |
| `tasks/get` | `{id}` | the `Task` |
| `tasks/cancel` | `{id}` | the `Task`, now `canceled`; `-32002` when it has already finished |
| `tasks/resubscribe` | `{id}` | an SSE stream: the `Task` as it is now, then its events from then on |
| `tasks/pushNotificationConfig/set` | `TaskPushNotificationConfig`: `taskId`, `pushNotificationConfig` (`url`, optional `id`, `token`, `authentication` `{schemes, credentials}`) | the stored config, with its `id` and `token` (one is made when none was given); `credentials` are never returned |
| `tasks/pushNotificationConfig/get` | `{id, pushNotificationConfigId?}` | one of the caller's configs for the task |
| `tasks/pushNotificationConfig/list` | `{id}` | the caller's configs for the task |
| `tasks/pushNotificationConfig/delete` | `{id, pushNotificationConfigId}` | `null` |

**Which tool runs.** A `data` part `{"skill": "<tool>", "arguments": {...}}` names the tool and
its arguments. Otherwise the first tool whose name appears in the text runs, with a `data` part
(if any) as its arguments. With no tool named the answer lists the tools the caller may run. The
`Task` carries `id`, `contextId` (the message's `contextId`, else the task id), `status`
(`state`, `timestamp`, `message` on failure), `artifacts` (the tool's result as a `text` part,
plus a `data` part when it is an object or list) and, for a watch, `metadata["sajha.watch_id"]`.
The legacy `sessionId` is kept beside `contextId`.

**Streaming.** Each SSE `data:` line is a JSON-RPC response whose `result` is the `Task` (first),
a `TaskStatusUpdateEvent` (`kind: "status-update"`) or a `TaskArtifactUpdateEvent`
(`kind: "artifact-update"`). A tool call streams `working`, a `working` update per progress report
of the tool (`report_progress`, text `progress <n>/<total>: <message>`), the result artifact, then
the final status with `final: true`, after which the stream ends. A comment line
(`: keep-alive`) is sent after `a2a.streaming.keepalive_seconds` without an event, and a stream
ends after `a2a.streaming.max_stream_seconds` even when its task has not finished. The task runs
on when its client goes away. Events are kept per task in the state store (the last 200, until a
day after the last one) and a new one wakes followers through the change bus, so `tasks/resubscribe` works from any
worker with a shared state store. Open streams count against `mcp.subscriptions.max_streams`.
`tasks/cancel` marks the task `canceled`; a tool still running on the same worker sees
`is_cancelled()`.

**Push notifications** (`sajha/a2a/push.py`). When a task's state changes, SAJHA POSTs the
`Task` (`Content-Type: application/json`) to each config registered for it, off the request
path, with these headers:

| Header | Value |
|---|---|
| `X-A2A-Notification-Token` | the config's `token` |
| `Authorization` | `Bearer <credentials>` or `Basic <credentials>` when `authentication.schemes` names one and `credentials` is set |
| `X-Sajha-Timestamp` | Unix seconds |
| `X-Sajha-Signature` | `sha256=` HMAC-SHA256 of `<timestamp>.<body>` keyed with the token: the signing of workflow webhooks |
| `X-Sajha-Delivery` | one id per notification, the same on each retry |

A network error, 408, 429 or 5xx is retried with exponential backoff up to
`a2a.push.max_attempts`. Every attempt is audited (`a2a.push.attempt`; setting and deleting a
config are `a2a.push.config.set` and `a2a.push.config.delete`), and outcomes are counted in
`sajha_a2a_push_deliveries_total`. The URL passes the outbound fetch guard when it is set and
again on each delivery; private addresses are refused too unless
`a2a.push.allow_private_networks`. Configs are kept per task in the state store, and a caller
lists, reads and deletes only their own. With `a2a.push.durable_retries` (on by default) a retry
is a record in the state store that exactly one worker claims when it is due, so a retry outlives
the worker that queued it; a worker that stops mid-attempt is replaced after its lease
(`a2a.push.timeout_seconds` plus 30 s), and the receiver may then see the same `X-Sajha-Delivery`
twice (at-least-once). The queue is bounded (`a2a.push.queue_max`) and each record expires
(`a2a.push.queue_ttl_seconds`); the config is read again at each attempt. With durable retries off,
a retry waiting on a worker that stops is lost. The client SDK's `verify_push_notification` checks the token, signature and timestamp
([Client SDK Guide](../clients/Client%20SDK%20Guide.md#8-a2a-client-a2aclient)).

**Watches.** A message that runs `sajha_stream_watch` (`action: create`) binds the watch to the
task. With `a2a.watches.fire_mode: first` (the default) the task stays `working` until the watch
first fires, then gets an artifact named `watch fire` with the fire record and completes, and the
push and stream events go out. With `each`, every fire adds an artifact (`watch-<id>-fire-<n>`)
with an `artifact-update` event, a non-final `status-update` and a push of the `working` Task; the
fire that reaches `max_fires` completes the task, and an expiry completes it with the number of
fires. A watch that expires first completes the task (`fired: false` when it never fired), and
one deleted another way cancels it, both when the task is next read (`tasks/get`,
`tasks/resubscribe`) or an event reaches the expired watch; `tasks/cancel` deletes the watch
([Streaming Tools](../architecture/Streaming%20Tools.md#6-watches)).

```bash
curl -N http://localhost:3002/a2a -H 'X-API-Key: sja_...' -H 'Accept: text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"message/stream","params":{"message":{"role":"user",
       "messageId":"m1","parts":[{"kind":"data","data":{"skill":"calc_capm","arguments":{}}}]}}}'
```

---

## 4. REST API by module

JSON API routes first; HTML pages are collected in [section 4.14](#414-html-pages).

### 4.1 Health and operations probes (`health_routes.py`, `ops_routes.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/health` | none | Status, version, tool and prompt counts, DB type, hot-reload status, state store, sandbox backend. |
| GET | `/ready` | none | Readiness: `{"status": "ok" \| "degraded", "checks": {...}, "timestamp": ...}`. |

`GET /health` is served by `sajha/routes/health_routes.py`.

```bash
curl http://localhost:3002/health
curl http://localhost:3002/ready
```

### 4.2 Tools (`api_routes.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/api/tools/execute` | user | Run a tool: body `{"tool": "...", "arguments": {...}}`. 403 if the caller lacks access to the tool; 400 if the arguments do not satisfy its input schema; 428 with `error_code: connected_account_required` and `connect_url` when the tool acts through a connected account the caller has not linked ([Connected Accounts](../architecture/Connected%20Accounts.md)). For a versioned tool the body also has `_meta` naming the version that ran and any deprecation ([Tool Quality §6](../architecture/Tool%20Quality.md#6-tool-versions-and-canary)). An [LLM tool](../architecture/LLM%20Tools.md) whose run ended as an error (`stopped_by` such as `invalid_output` or `memory_pressure`) answers `success: false` with the result; one the server refused to protect itself (`stopped_by: busy`) answers 503 with `Retry-After`. Logged to tool usage. |
| GET | `/api/tools/list` | as MCP | The tools the caller may see. Each tool also carries `folder` (its tool folder, `''` the root, `null` without a config file). |
| GET | `/api/tools/{tool_name}/schema` | as MCP | One tool in MCP format (name, description, input schema); 404 for a tool the caller may not see. |
| GET | `/api/tool-groups/search?q=` | as MCP | Search the caller's visible tools by name/description (at least 2 characters; first 50 results). |
| GET | `/api/tool-groups/{group_name}` | as MCP | The caller's visible tools whose name prefix (before the first `_`) is `group_name`. |

"As MCP": the catalog follows the MCP `tools/list` rules ([Security Model, Tool access](../security/Security%20Model.md#tool-access)).
A signed-in user sees their roles' tools, an API key its allowlist, a caller without
credentials the `mcp.anonymous` policy (no tools by default). The endpoints answer 401 where
`/mcp` would: credentials that do not authenticate, `mcp.auth.mode: required`, or
`mcp.anonymous.enabled: false`.
| POST | `/api/admin/tools/{tool_name}/enable` | admin | Enable a tool. |
| POST | `/api/admin/tools/{tool_name}/disable` | admin | Disable a tool. |
| GET | `/api/admin/tools/{tool_name}/config` | admin | The tool's JSON config. |
| POST | `/api/admin/tools/{tool_name}/config` | admin | Replace the config and reload the tool. |
| POST | `/api/admin/tools/reload` | admin | Reload all tools. |
| GET | `/api/admin/tools/metrics/export` | admin | Tool metrics as CSV. |

```bash
curl -X POST http://localhost:3002/api/tools/execute \
  -H "Content-Type: application/json" -H "X-API-Key: sja_key" \
  -d '{"tool": "calc_loan_amortization", "arguments": {"principal": 250000, "annual_rate": 6.5, "months": 360}}'
# {"success": true, "result": {...}}

curl http://localhost:3002/api/tools/calc_loan_amortization/schema
```

### 4.3 Users (`api_routes.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/admin/users` | admin | List users. |
| POST | `/api/admin/users/create` | admin | Create a user: `user_id` (required), `user_name`, `email`, `password`, `roles`, `enabled`. 409 if it exists. |
| POST | `/api/admin/users/{uid}/enable` | admin | Enable a user. |
| POST | `/api/admin/users/{uid}/disable` | admin | Disable a user (not `admin`). |
| DELETE | `/api/admin/users/{uid}/delete` | admin | Delete a user (not `admin`). |

```bash
curl -X POST http://localhost:3002/api/admin/users/create \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"user_id": "analyst1", "user_name": "Analyst One", "password": "s3cret!", "roles": ["user"]}'
```

### 4.4 API keys (`apikeys_routes.py`)

Every route here needs a signed-in user (a console session or a SAJHA JWT); an API key gets 403, so a key cannot mint more. Requests that change something from the browser (cookie) send the page's CSRF token in `X-CSRF-Token`. Bodies are JSON. A response that carries `key` is the only time that raw key is shown. Key objects never contain the key, its hash or its ciphertext ([API keys](../security/Security%20Model.md#api-keys)).

Your own keys:

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/account/apikeys` | user | The My API keys page (user menu): your keys, a new-key form, "Sign out everywhere". |
| GET | `/api/account/apikeys` | user | `{"apikeys": [...]}`: your keys, the default key included. |
| POST | `/api/account/apikeys` | user | Create a key that signs in as you: `name`, `description`, `tool_access_mode` (`all`, `allowlist`, `denylist`, `regex`), `tool_list`, `prompt_list`, `resource_list` (stored as `prompt:` / `resource:` entries of the list), `expires_in_days`. At most `auth.api_keys.max_per_user` besides the default key. |
| POST | `/api/account/apikeys/{key_id}/rotate` | user | New value for your key (the old one stops working); returned once. |
| POST | `/api/account/apikeys/{key_id}/revoke` | user | Revoke your key for good (not the default key: 400). |

The administrators' credential files (`credential_files_routes.py`; admin, console session with CSRF or a SAJHA JWT; entries win over the database; owner guide: [Security Model](../security/Security%20Model.md)):

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/admin/apikeys/file` | admin | The API keys file page (`config/apikeys.json`). |
| GET | `/api/admin/apikeys/file` | admin | `{"path", "keys": [...]}`; keys masked. |
| POST | `/api/admin/apikeys/file` | admin | Add a key (`key` given or generated); the raw key is returned once. |
| PUT | `/api/admin/apikeys/file/{kid}` | admin | Change a record (name, owner, roles, enabled, expiry, tool access, `test_admin`, `key`). |
| DELETE | `/api/admin/apikeys/file/{kid}` | admin | Remove a record. |
| GET | `/api/admin/apikeys/file/{kid}/reveal` | admin | The raw key of a record (audited). |
| GET | `/admin/users/file` | admin | The users file page (`config/users.json`). |
| GET | `/api/admin/users/file` | admin | `{"path", "roles", "users": [...]}`; passwords never returned. |
| POST | `/api/admin/users/file` | admin | Add a user; applied to the database at once. |
| PUT | `/api/admin/users/file/{uid}` | admin | Change a user (name, email, roles, enabled, `test_admin`, a new `password`). |
| DELETE | `/api/admin/users/file/{uid}` | admin | Remove a user from the file (the database user stops being managed by it). |

Every key (administrators):

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/admin/apikeys` | admin | The API keys page (`?owner=<user ID>`, `?owner=-` for keys without an owner, `?status=`). |
| GET | `/admin/apikeys/create` | admin | The new-key page. |
| GET | `/admin/apikeys/{key_id}/view` | admin | One key, with its actions. |
| GET | `/api/admin/apikeys` | admin | `{"apikeys": [...]}`; `?owner=<user ID>` or `?owner=-` (no owner). |
| POST | `/api/admin/apikeys` | admin | Create a key: `name`, `description`, `owner` (a user ID; empty for a key without an owner), `tool_access_mode`, `tool_list`, `prompt_list`, `resource_list`, `expires_in_days`, `persistent`. |
| POST | `/admin/apikeys/create` | admin | The older path of `POST /api/admin/apikeys`. |
| POST | `/api/admin/apikeys/{key_id}/rotate` | admin | New value for any key; returned once. |
| POST | `/api/admin/apikeys/{key_id}/revoke` | admin | Revoke for good (`revoked_at`, `revoked_by`); not a default key. |
| POST | `/api/admin/apikeys/{key_id}/enabled` | admin | `{"enabled": true}` or `false`; a revoked key cannot be enabled. |
| POST | `/admin/apikeys/{key_id}/toggle` | admin | The older enable/disable switch (flips `enabled`). |
| POST | `/api/admin/apikeys/{key_id}/owner` | admin | `{"owner": "<user ID>"}`: give a key without an owner one; it then signs in as that user. |
| POST | `/api/admin/apikeys/{key_id}/persistent` | admin | `{"persistent": true}` or `false`: keep (or stop keeping) the key's hashed record in `config.apikeys.path`. |
| POST | `/api/admin/apikeys/{key_id}/access` | admin | `{"tool_access_mode", "tool_list", "prompt_list", "resource_list"}`: the key's own tool, prompt and data-resource access. |
| DELETE | `/api/admin/apikeys/{key_id}` | admin | Delete a key and its record (not a default key; prefer revoke). |
| DELETE | `/admin/apikeys/{key_id}/delete` | admin | The older path of the delete. |

```bash
curl -X POST http://localhost:3002/api/account/apikeys \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"name": "reporting-bot", "tool_access_mode": "allowlist", "tool_list": ["wiki_*"]}'
# {"success": true, "key": "sja_...", "apikey": {"id": "...", "owner": "admin", "status": "active", ...}, "note": "..."}
```

### 4.5 Prompts (`prompts_routes.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/prompts/list` | optional | The prompts the caller may see: for a signed-in caller its roles' `prompt` permissions and its API key's `prompt:` entries ([Security Model](../security/Security%20Model.md#tool-access)), `mcp.anonymous.prompts` for an anonymous one; 401 where `/mcp` would answer one. |
| GET | `/api/prompts/{prompt_name}` | optional | One prompt, under the same rule (404 when hidden or unknown). |
| POST | `/api/prompts/create` | admin | Create: `name` (letters, digits, `_`, `-`; max 100), `prompt_template` (or `template`), `description`, `arguments`, `metadata`. |
| POST | `/api/prompts/{prompt_name}/update` | admin | Update the same fields. |
| POST | `/api/prompts/{prompt_name}/delete` | admin | Delete. |
| POST | `/api/prompts/{prompt_name}/render` | user | Render with `{"arguments": {...}}`; returns `{"success": true, "rendered": ...}` (404 for a prompt the caller may not see). |

### 4.6 Composite tools (`composite_routes.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/composite-tools` | user | List composite definitions. |
| GET | `/api/composite-tools/{name}` | user | One definition, with live input/output schemas when registered. |
| POST | `/api/composite-tools` | studio:composite | Create and register. Required: `name`, `master_tool`. Optional: `arrangement` (default `sibling`), `description`, `master_output_key`, `record_path`, `steps`. 409 if the name exists. |
| PUT | `/api/composite-tools/{name}` | studio:composite | Update and rebuild. A non-admin may change only composites they created (403 otherwise). |
| DELETE | `/api/composite-tools/{name}` | studio:composite | Delete and unregister. A non-admin may delete only composites they created (403 otherwise). |
| GET | `/api/composite-tools/{name}/preview-schema` | user | Generated input/output schemas. |

```bash
curl -X POST http://localhost:3002/api/composite-tools \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"name":"rates_snapshot","arrangement":"sibling","master_tool":"fred_10yr_treasury","master_output_key":"ten_year",
       "steps":[{"tool_name":"fred_2yr_treasury","output_key":"two_year","execution_mode":"parallel","param_mapping":{},"static_params":{}}]}'
```

### 4.7 AI gateway (`ai_routes.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/ai/providers` | user | Providers with health. |
| POST | `/api/ai/providers/{provider_type}/config` | admin | Update `api_key`, `base_url`, `region`, `enabled`. |
| POST | `/api/ai/providers/{provider_type}/health` | admin | Run a provider health check. |
| POST | `/api/ai/defaults` | admin | Set default `provider` / `model`. |
| GET | `/api/ai/models` | user | All models. |
| POST | `/api/ai/models` | admin | Create a model (`provider_type`, `model_id` required). |
| PUT | `/api/ai/models/{model_id}` | admin | Update a model. |
| DELETE | `/api/ai/models/{model_id}` | admin | Delete a model. |
| GET | `/api/ai/preferences` | user | The caller's provider/model preferences. |
| POST | `/api/ai/preferences` | user | Set `provider`, `model`, `temperature`, `max_tokens`. |
| DELETE | `/api/ai/preferences` | user | Clear them. |
| GET | `/api/ai/usage` | user | The caller's token usage and cost. |
| GET | `/api/ai/usage/all` | admin | Usage for all users, plus cache stats. |
| POST | `/api/ai/resolve-tool` | user | Natural-language tool search: `query`, `top_k` (default 5), `extract_params`. |
| POST | `/api/ai/resolve-tool/rebuild` | admin | Rebuild the tool search index. |
| POST | `/api/ai/complete` | user | LLM completion: `prompt` (required), `provider`, `model`, `system`, `temperature`, `max_tokens`. |
| GET | `/api/ai/stats` | admin | Gateway and resolver statistics. |
| GET | `/api/ai/registry` | admin | Registered provider classes. |
| POST | `/api/ai/ask` | user | Answer a question with SAJHA's tools: `question` (required), `model`, `confirm`, `conversation_id` (`"new"` or an id of the caller's; another user's or an expired id is 404), `planner` (admins; 403 otherwise: a planner reference, an inline definition or an overlay), `locality` (`any`, `local` or `net:<name>`: where offered tools may run; anything else is 400). JSON `AskResult`, or an SSE step stream with `Accept: text/event-stream` or `?stream=1`. Event schema: [Intelligence Layer](../architecture/Intelligence%20Layer.md#post-apiaiask). |
| GET | `/api/ai/config` | admin | Effective `ai.*` configuration, each value with its source; secrets redacted. |
| GET | `/api/ai/planners` | user | Every planner (files in `ai.planners.dir` and Python registrations) with version, kind, `use_when` and kept versions; the Ask SAJHA default (`ai.ask.planner`) and the LLM-tool default (`ai.planners.default`); for admins, `problems` (each file's validation errors and warnings, [Planner Reference](../architecture/Planner%20Reference.md) §12) and `unavailable` (planners not loaded for a missing optional dependency, with the reason). A role-limited planner (`code_act`) carries `roles`; it is left out for a caller without one of them, and administrators see it with `permitted: false` ([Quantitative Planners](../architecture/Quantitative%20Planners.md) §3.5). |
| GET | `/api/ai/planners/{name}` | user | One planner (`name` or `name@version`): its stages with their outcomes, settings, model roles and warnings. 404 when unknown. |
| POST | `/api/ai/planners/dry-run` | admin | Run a planner against the mock model (`ai.planners.dry_run_model`). Tools are offered as usual, but only those annotated `readOnlyHint: true` and those named in `run_tools` run; any other call returns an error result "not run in a dry run". Body `{planner: name \| name@version \| inline object \| overlay, question, tools?: [names], run_tools?: [names], input?: {}}`. Returns `{planner, version, path (the top planner's stages), trace (every stage, sub-runs as chain/stage), stopped_by, answer, loops_exhausted, tools_offered, tool_calls: [{name, ok, run}], events}`; 400 for a planner that does not validate. |
| GET | `/api/ai/conversations` | user | The caller's conversations, most recent first: the Ask SAJHA page's by default, `?tool=<name>` one LLM tool's, `?tool=*` all. Each carries `tool_name` and `expires_ts`. |
| GET | `/api/ai/conversations/{conversation_id}` | user | One of the caller's conversations with its turns and summary; 404 for anyone else's. |
| DELETE | `/api/ai/conversations/{conversation_id}` | user | Delete one of the caller's conversations. |
| DELETE | `/api/ai/conversations` | user | Delete all of the caller's conversations (`{"deleted": n}`). |
| GET | `/api/ai/conversation-counts` | admin | Stored conversations per scope (`{counts: {ask \| <tool>: n}, total, retention_days}`), counts only (`conversations_routes.py`). |
| POST | `/api/ai/docs/search` | user | Search the document index: `query` (required), `top_k`, `source`. Passages with citations. Callers who may not run `sajha_search_docs` search SAJHA's guides only. |
| GET | `/api/ai/docs/status` | admin | The document index: store, embedder, documents, sources, uploads, last build. |
| POST | `/api/ai/docs/reindex` | admin | Re-sync the index now; `{"force": true}` re-embeds everything. |
| POST | `/api/ai/docs/uploads` | admin | Add a document: `{"filename", "content"}` (UTF-8 `.md`, `.markdown`, `.txt`, `.rst`, `.html`, `.htm`), or `{"filename", "content_base64"}` for `.pdf` (needs `pypdf`) and `.docx` (needs `python-docx`); 201. A missing reader answers 400 naming the package. |
| DELETE | `/api/ai/docs/uploads/{filename}` | admin | Remove an uploaded document from storage and the index. |
| GET | `/api/ai/docs/mine` | user (signed in) | The caller's connected-account document sources (`ai.rag.accounts.sources`): linked or not, documents indexed, last sync; the OCR engine. 503 when no sources are configured; 403 for API keys (a key bound to a user too). |
| POST | `/api/ai/docs/mine/sync` | user (signed in) | Sync the caller's sources in the background: `sources` (some names), `force` (re-read every file); 202 with `syncing`. With the session cookie, `X-CSRF-Token` is required (both `POST` routes). |
| POST | `/api/ai/docs/mine/search` | user (signed in) | Search the caller's own documents: `query` (required), `top_k`, `source`. Passages with citations, and `syncing` (stale sources whose sync it started). |

```bash
curl -X POST http://localhost:3002/api/ai/resolve-tool \
  -H "Content-Type: application/json" -H "X-API-Key: sja_key" \
  -d '{"query": "monthly payment on a mortgage", "top_k": 5}'

curl -X POST http://localhost:3002/api/ai/complete \
  -H "Content-Type: application/json" -H "X-API-Key: sja_key" \
  -d '{"prompt": "Explain the Sharpe ratio in one paragraph", "max_tokens": 200}'
```

### 4.8 Reporting (`reporting_routes.py`)

`period` takes `<n>h` or `<n>d`.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/reports/overview?period=24h` | user | Platform usage summary. |
| GET | `/api/reports/tools/usage?period=7d` | user | Per-tool usage. |
| GET | `/api/reports/tools/{tool_name}/detail?period=30d` | user | One tool's usage detail. |
| GET | `/api/reports/users/activity?period=30d` | admin | Per-user usage. |
| GET | `/api/reports/heatmap?days=30&tool=` | user | Hour-of-day usage heatmap. |
| GET | `/api/reports/audit?limit=100&action=` | admin | Recent audit entries. |
| GET | `/api/reports/library/runs/{run_id}/{fmt}` | user | A report run's rendered file (`markdown`, `html`, `pdf`, `xlsx`, `pptx`, `docx`) as an attachment; the runner and administrators only, else 404 ([Reports](../architecture/Reports.md) §9). |

### 4.9 Operations (`ops_routes.py`, `observability_routes.py`, `sandbox_routes.py`)

**Metrics, versions, contract tests**

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/metrics` | user | Metrics summary. |
| GET | `/api/metrics/tools` | user | Metrics for all tools. |
| GET | `/api/metrics/tools/{tool_name}` | user | Metrics for one tool. |
| GET | `/metrics` | `observability.metrics.auth` (default admin) | Prometheus text format ([Observability](../architecture/Observability.md)); 404 when `observability.metrics.enabled` is false. |
| GET | `/monitoring/usage` | user | The Usage & cost page (administrators see everyone, others their own calls). |
| GET | `/api/observability/usage?since=&until=&user=&api_key=&role=&provider=&model=&tool=` | user | Every figure the Usage & cost page shows (non-administrators: own calls only). |
| GET | `/api/observability/usage.csv?dimension=user\|api_key\|role\|model\|tool\|day` | user | One usage table as CSV. |
| GET | `/api/observability/alerts` | admin | Alert rules and their state. |
| GET | `/api/observability/status` | admin | Effective observability settings and the OpenTelemetry state. |
| GET | `/api/tool-versions` | user | Every version of every versioned tool (`config/tool_versions/`; [Tool Quality §6](../architecture/Tool%20Quality.md#6-tool-versions-and-canary)). |
| POST | `/api/tool-versions/{tool_name}/deprecate` | admin | Deprecate one version in the tool's versions file: `{"version", "sunset_date"?, "successor"?}`. |
| POST | `/api/contract-test/{tool_name}` | admin | Contract-test one tool (optional body `{"arguments": {...}}`). |
| POST | `/api/contract-test` | admin | Contract-test every tool; returns totals and per-tool results. |

**Plugins**

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/plugins` | admin | Plugins and status, each with its signature verdict (`signature`, `publisher`). |
| POST | `/api/plugins/discover` | admin | Scan for plugin manifests. |
| POST | `/api/plugins/{name}/load` | admin | Load a plugin. |
| POST | `/api/plugins/{name}/unload` | admin | Unload a plugin. |
| GET | `/admin/plugins/catalog` | admin | The Plugin catalog page (`?review=<id>` shows one review) ([Security Model](../security/Security%20Model.md#plugins)). |
| POST | `/admin/plugins/catalog/review` | admin (form, CSRF) | `source`, `ref`: fetch, verify and keep a review of a trusted package; redirects to it. |
| POST | `/admin/plugins/catalog/install` | admin (form, CSRF) | `review`, `hash`, `approve`, `replace`: install the reviewed package through the gate. |
| GET | `/api/plugins/catalog` | admin | `{sources, packages, errors, trusted_publishers, crypto, allow_unsigned}`: every package with its signature verdict and installed version. |
| POST | `/api/plugins/catalog/review` | admin (CSRF) | `{"source", "ref"}` → the review (`id`, `hash`, `manifest`, `signature`, `files`); 409 when the package is not trusted. |
| POST | `/api/plugins/catalog/install` | admin (CSRF) | `{"review", "hash", "approve": true, "replace"?}` → the install; 403 refused by policy, 409 a precondition (approval, hash, changed package, name taken, second approval needed). |
| GET | `/api/plugins/catalog/reviews/{id}` | admin | One review. |

**Entropy guard, cache, circuits, providers, replay**

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/entropy/tool/{tool_name}` | user | Confidence and entropy for one tool. |
| POST | `/api/entropy/pipeline` | user | Pre-execution check for `{"tools": [...], "threshold": 3.0}`. |
| GET | `/api/cache/stats` | user | Tool cache statistics. |
| POST | `/api/cache/invalidate` | admin | Invalidate one tool (`{"tool_name": "..."}`) or everything (`{}`). |
| GET | `/api/circuits` | user | Circuit breaker states. |
| GET | `/api/providers/health` | user | Provider health: one entry per tool domain of the live registry, with its tool count and the worst circuit-breaker state of its tools. |
| GET | `/api/providers/graph` | user | The registry's tools grouped by tool domain, with the providers their configs name (`metadata.provider`). |
| GET | `/api/replay/recent` | admin | Last 50 executions. |
| GET | `/api/replay/tool/{tool_name}` | admin | Execution history for one tool. |
| GET | `/api/replay/stats` | user | Replay store statistics. |

```bash
curl -X POST http://localhost:3002/api/entropy/pipeline \
  -H "Content-Type: application/json" -H "X-API-Key: sja_key" \
  -d '{"tools": ["fred_10yr_treasury", "calc_loan_amortization"], "threshold": 2.0}'

curl -X POST http://localhost:3002/api/cache/invalidate \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"tool_name": "fred_10yr_treasury"}'
```

**Webhooks and audit**

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/webhooks` | admin | Subscriptions and delivery stats. |
| POST | `/api/webhooks/subscribe` | admin | `{"event": "...", "url": "..."}` (both required). |
| DELETE | `/api/webhooks/unsubscribe` | admin | Same body. |
| GET | `/api/audit?action=&user_id=&limit=` | admin | Audit log, newest first (`limit` default 100, max 500). |

Audit actions written by the server include `user.login`, `user.create`, `user.enable`, `user.disable`, `user.delete`, `tool.enable`, `tool.disable`, `tool.config_update`, `apikey.create`, `apikey.toggle` and `apikey.delete`.

**Async execution**

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/api/tools/{tool_name}/execute-async` | admin or `async:execute` | Queue a run (also needs execute access to the tool). The body is the tool arguments plus an `async` object: `delivery` (`webhook`, `kafka` or `file`) and `destination` (required): a URL under `async.delivery.webhook.allowed_urls`, a Kafka topic, or a relative path inside `async.delivery.file.base_dir`. 400 for a refused destination, 503 when the queue is full or `async.enabled` is false. |
| GET | `/api/async/tasks?status=&limit=` | user | List your tasks (admins: all) plus executor stats. |
| GET | `/api/async/tasks/{task_id}` | user | Task status and result (your own tasks; admins: any). |
| POST | `/api/async/tasks/{task_id}/cancel` | user | Cancel one of your queued tasks. |
| POST | `/api/async/tasks/{task_id}/retry` | user | Retry one of your failed tasks. |
| GET | `/api/async/stats` | user | Executor statistics. |

```bash
curl -X POST http://localhost:3002/api/tools/calc_loan_amortization/execute-async \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"principal": 250000, "annual_rate": 6.5, "months": 360,
       "async": {"delivery": "webhook", "destination": "https://my-app.example.com/results"}}'
# {"task_id": "...", "status": "queued", "tool_name": "calc_loan_amortization", "delivery": "webhook",
#  "destination": "https://my-app.example.com/results", "poll_url": "/api/async/tasks/..."}
```

**Shell execution** (disabled unless `shell.enabled: true`; bash additionally needs `shell.bash.enabled: true`; otherwise 403)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/api/shell/python` | admin or `shell:execute` | Run `{"code": "..."}` in the sandbox. |
| POST | `/api/shell/bash` | admin or `shell:execute` | Run `{"command": "..."}` in the sandbox. |
| GET | `/api/shell/capabilities` | user | What is enabled and the security policy. |
| GET | `/api/shell/history` | admin | Last 50 executions. |
| GET | `/api/sandbox/status` | admin | Active [sandbox](../architecture/Sandbox.md) backend, every backend's availability on this host, and the active one's guarantees from a live probe. |

**System monitor**

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/admin/system-monitor` | admin | CPU, memory, disk, network and process data (psutil when installed). |

### 4.10 WebSocket sessions (`ws_routes.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/ws/sessions` | admin | Active `/mcp/ws` sessions and count. |

### 4.11 Studio (`studio_routes.py`, prefixes `/studio` and `/admin/studio`)

The pages under `/studio` are in section 4.14. The creators post to these JSON actions;
each needs the permission of its creator, `studio:<creator>` or `studio:*` (shown as
`studio:x` below; `studio` means any Studio permission), admins always, and answers JSON (a 401
or 403 too). A deploy records the deploying user as the tool's creator; a non-admin's delete or
edit of something another user created answers 403
([MCP Studio User Guide](../studio/MCP%20Studio%20User%20Guide.md#permissions)). A non-admin gets 403 from `/admin/studio/deploy` and `/admin/studio/script/deploy` while `sandbox.enforce_for_generated_tools` is `false`. Errors are
`{"success": false, "error": "..."}`.
What each creator's fields mean is in the [MCP Studio User Guide](../studio/MCP%20Studio%20User%20Guide.md).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/admin/studio/analyze` | studio:python | Python code creator: parse `{"code", "tool_name"}` and return the generated JSON config and Python module without writing anything. |
| POST | `/admin/studio/deploy` | studio:python | Python code creator: write the files and load the tool into the running server; if it fails to load, the files are removed (500). |
| POST | `/admin/studio/validate-name` | studio | `{"tool_name"}` → `{"valid", "error"}`. |
| POST | `/admin/studio/delete` | studio | `{"tool_name"}`: unload a Studio-generated tool and remove its files (a non-admin: only tools that record them as creator). |
| POST | `/admin/studio/rest/preview`, `/admin/studio/dbquery/preview`, `/admin/studio/script/preview`, `/admin/studio/powerbi/preview`, `/admin/studio/powerbidax/preview`, `/admin/studio/livelink/preview`, `/admin/studio/sharepoint/preview` | studio:x | One per creator: the generated config and code, without writing anything. |
| POST | `/admin/studio/rest/deploy`, `/admin/studio/dbquery/deploy`, `/admin/studio/script/deploy`, `/admin/studio/powerbi/deploy`, `/admin/studio/powerbidax/deploy`, `/admin/studio/livelink/deploy`, `/admin/studio/sharepoint/deploy` | studio:x | One per creator: write the files and load the tool, as above. Each (and `/admin/studio/deploy`) takes an optional `folder`: the tool folder of the new config (default the root); the answer adds `config_file` and `folder`. |
| POST | `/admin/studio/json/preview` | admin | `{text \| config, folder?}` → `{config (without its folder key), folder, suggested_folder, path, errors, folders}`. Writes nothing. |
| POST | `/admin/studio/json/deploy` | admin | `{text \| config, folder?}`: Import JSON; the folder defaults to the config's `folder` key, else its `metadata.category` as a folder name, else the root. Writes the config (less `folder`), records the creator, loads the tool; 400 with `errors` when the name exists anywhere or the folder is not valid. |
| POST | `/admin/studio/olap/deploy` | studio:olap | Add an OLAP dataset (`name`, `dimensions`, `measures`, ...) and reload the OLAP tools. |
| POST | `/admin/studio/olap/delete` | studio:olap | `{"name"}`: remove a dataset that Studio created (403 for any other, and for a non-admin's request for another user's dataset). |

API Import (`api_import_routes.py`, prefixes `/studio`, `/admin/studio/api-import` and `/api/studio/api-import`; design
in [API Import](../architecture/API%20Import.md)). Every body is the import request
(`kind`, `url` or `text`, `prefix`, `server_index`, `server_variables`, `base_url`, `auth`,
`filters`, `timeout_seconds`, `rate_limit_per_minute`, `graphql_depth`, `names`, `pagination`: operation key →
`paginate` block, absent to keep what the import record holds); errors are
400 with `{"success": false, "error"}`.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/admin/studio/api-import/parse` | studio:api_import | The preview: API facts, one entry per operation (proposed name, schemas, annotations, flags, `new`/`changed`/`unchanged`), operations gone from the spec. Writes nothing. |
| POST | `/admin/studio/api-import/test` | studio:api_import | Plus `operation` and `arguments`: call one operation once without deploying it. |
| POST | `/admin/studio/api-import/deploy` | studio:api_import | Plus `selected` (operation keys), `remove` and `folder` (the tool folder of new tools; default the prefix): write and hot-load the tools, delete the removed ones, save the import record. |
| GET | `/api/studio/api-import/apis` | studio:api_import | Every import: id, kind, title, server, tools, how many are loaded. |
| GET | `/api/studio/api-import/apis/{api_id}` | studio:api_import | An import's saved request, to re-import it. |
| POST | `/admin/studio/api-import/delete` | studio:api_import | `{"api_id"}`: remove the import's tools and its record. |

Provider packs (`packs_routes.py`, prefix `/api/admin/packs`; design in
[Connected Accounts §11](../architecture/Connected%20Accounts.md#11-provider-packs)). The install inputs
are `client_id`, `client_secret_ref` (a reference: `env:NAME`, `file:/path`, `db:...`), `tenant` and
`redirect_uri`, as the pack asks; a cookie session sends `X-CSRF-Token` on POST. A refusal is
`{"success": false, "error"}` with 400, 403 (CSRF, or the policy engine), 404 (no such pack or not
installed) or 409 (plan errors, a changed plan with the current `hash`, a second approval pending with
`approval_id`).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/admin/packs` | admin | `{packs, problems}`: every pack (id, title, version, provider, prefix, operations, licence and source, `installed`, `upgrade`) and the folders that are not valid packs. |
| GET | `/api/admin/packs/{pack_id}` | admin | One pack: summary, the provider preset, the licence text, the install record. |
| POST | `/api/admin/packs/{pack_id}/plan` | admin (CSRF) | The install inputs → the plan: the provider as it would be built (with the redirect URI to register), each operation as API Import plans it, `errors`, `warnings`, `policy` and the review `hash`. Writes nothing. |
| POST | `/api/admin/packs/{pack_id}/install` | admin (CSRF) | The inputs plus `hash` and `approve: true` → the preset saved and the operations deployed; `{record, import, message}`. |
| POST | `/api/admin/packs/{pack_id}/uninstall` | admin (CSRF) | Remove the pack's tools and the preset it created. |

Describe a tool (`describe_routes.py`, served through `studio_routes.py`'s router; prefixes
`/studio`, `/admin/studio/describe` and `/api/studio/describe`; design in
[Tool Generation](../architecture/Tool%20Generation.md)). Each answer is the draft
(`id`, `proposal`, `hash`, `errors`, `warnings`, `files`, `policy`, `tests_run`, `deployed`)
with `"success": true`; a refusal is `{"success": false, "error"}` with 400, 403, 404, 409
(a deploy precondition; `approval_id` when a policy holds it) or 503 (no model). `kind` may be `llm` (an LLM tool; its tests run on the mock model).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/admin/studio/describe/propose` | studio:describe | `{"description", "kind"?}`: the model's proposal, checked, with the files a deploy would write and the policy preview. Writes no tool. |
| POST | `/admin/studio/describe/revise` | studio:describe | `{"draft_id", "proposal"}`: an edited proposal, checked again (new hash, tests cleared). |
| POST | `/admin/studio/describe/test` | studio:describe | `{"draft_id", "live"?}`: run the test cases (Python in the sandbox, REST against fixtures). |
| POST | `/admin/studio/describe/deploy` | studio:describe | `{"draft_id", "hash", "approve": true, "accept_failures"?}`: deploy the reviewed version; also needs the permission of the kind (`studio:python`, `rest`, `dbquery`, `composite`, `llm`). |
| GET | `/api/studio/describe/drafts/{draft_id}` | studio:describe | A draft (a non-admin sees only their own; 404 otherwise). |

LLM tool creator (`studio_llm_routes.py`, served through `studio_routes.py`'s router; guide
[MCP Studio LLM Tool Creator Guide](../studio/MCP%20Studio%20LLM%20Tool%20Creator%20Guide.md)). A body
carries either `form` (the page's fields) or `config` (a whole tool config); answers are
`{"success": true, ...}`, refusals `{"success": false, "error"}` with 400, 403 (not the creator)
404 or 500 (written but did not load; the old file is put back on an edit).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/studio/llm/options` | studio:llm | Modes, the keys each mode takes, model aliases, planners and their versions, prompts, the `ai.llm_tools.limits` ceilings, the dry-run model. |
| GET | `/api/studio/llm/tools` | studio:llm | Every LLM tool: name, mode, `created_by`, loaded, load error, `editable` by the caller. |
| GET | `/api/studio/llm/tools/{name}` | studio:llm | One LLM tool: `config`, `form`, `editable`, `created_by`, `check`. |
| POST | `/admin/studio/llm/build` | studio:llm | `{form, edit?}` → `{config, check}`: the generated config (schemas per mode) and its check. Writes nothing. |
| POST | `/admin/studio/llm/check` | studio:llm | `{config, edit?}` → `{check}`: `errors` (the loader's messages), `warnings`, `lint`, `limits` (effective, asked, clamped), `annotations` (derived), `matching`, `valid`. |
| POST | `/admin/studio/llm/match` | studio:llm | `{allow, deny, name?, nesting_allow?, confirm?}` → `{matching: {allowed, count, patterns, excluded, catalog}}`: the live allow/deny matching. |
| POST | `/admin/studio/llm/test` | studio:llm | `{form \| config, arguments, run_all?}` → `{run: {ok, result, stopped_by, steps, planner, planner_path, models, model, duration_ms, usage}}`: one run on `ai.planners.dry_run_model`; only read-only tools run unless `run_all` (then those the caller may execute). Nothing remembered or audited. |
| POST | `/admin/studio/llm/deploy` | studio:llm | `{form \| config, edit?, folder?}`: write `config/tools/<folder>/<name>.json` (`folder` default `llm`; an edit stays in its file) and load it; `edit: true` replaces a tool the caller created (admins: any), keeping its creator. |

Stream creator (`studio_stream_routes.py`, served through `studio_routes.py`'s router; guide
[MCP Studio Stream Tool Creator Guide](../studio/MCP%20Studio%20Stream%20Tool%20Creator%20Guide.md)). Every
route answers 404 while `streams.enabled` is false or `streams.studio.enabled` is off. Refusals are
`{"success": false, "error"}` with 400 (bad input, errors, no approval), 403 (not the creator, or the
policy engine denies), 404, 409 (the config changed since it was reviewed, with the new `hash`; or a
second approval is pending, with `approval_id`) or 500 (written but did not load, so removed).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/studio/stream/options` | studio:stream | Source kinds from the source registry (each with its `form`, or null, `event_fields`, whether it is switched on), tools the caller may poll, broker connections (`connections`: every kind of the stream family, each with its `kind`), SQL connections (`sql_connections`, for a change feed), approved proxied resources, modes, aggregates, retention ceilings, topic switches, the streams gate state. |
| GET | `/api/studio/stream/tools/{name}` | studio:stream | A tool to poll: its input schema and the list paths and item fields of its output schema. |
| GET | `/api/studio/stream/topics?connection=<id>` | studio:stream | The topics (on ActiveMQ, typed destinations: `topic/<name>`, `queue/<name>`) of a broker connection its allowlist lets through, from the broker, or the names the allowlist spells out when the broker does not answer. |
| GET | `/api/studio/stream/tables?connection=<id>` | studio:stream | The tables a SQL connection's allowlist lets through (a change feed's table picker); the connection must be one the caller may describe (`<id>__describe_table`). |
| POST | `/admin/studio/stream/build` | studio:stream | `{form}` → `{config, check, hash, policy}`: the generated config, its check (`errors` and `warnings` as `{field, message}`, `lint`, `held`, `valid`), the hash a deploy must name and the policy preview. Writes nothing. |
| POST | `/admin/studio/stream/deploy` | studio:stream | `{form, hash, approve: true}`: rebuild and check, then the policy engine's `studio.deploy` (`kind: stream`); write `config/tools/[<folder>/]<name>.json` and load it; an administrator's `enable_topic` / `materialized` also save the topic record. |

Planner editor (`planner_editor_routes.py`, served through `studio_routes.py`'s router;
administrators only; [Planner Reference](../architecture/Planner%20Reference.md#141-the-planner-editor)).
The dry run is `POST /api/ai/planners/dry-run` (section 4.7).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/studio/planners` | admin | `{planners, refused: [{file, name, errors, last_good, in_use}], problems, dir, default, dry_run_model, files}`. |
| GET | `/api/studio/planners/{ref}` | admin | One planner file (`name` or `name@version`): `text`, `file`, `versions`, `load_errors`, and the check below. 404 for a Python planner or an unknown one. |
| POST | `/admin/studio/planners/check` | admin | `{text}` → `{valid, errors, warnings (each {code, level, location, message}), graph: {nodes, edges, start}, doc, name, version, kind}`. |
| POST | `/admin/studio/planners/save` | admin | `{text}`: write a new version (`<name>.yaml`; the replaced version kept as `<name>@<version>.yaml`) → `{saved, file, kept, name, version, load_errors, message}`; 400 with `check` when it has errors (nothing written), 409 when that version exists with other content. |

### 4.12 Misc, help and docs (`misc_routes.py`, `help_routes.py`)

Only HTML pages and redirects (section 4.14). The help pages are rendered from `sajha/web/help_catalog.py`; the superseded help URLs in its `REDIRECTS` answer 301.

### 4.13 Dashboard (`dashboard_routes.py`)

Only the HTML page `GET /dashboard` (user).

### 4.14 HTML pages

These render templates; they are not JSON APIs. Unauthenticated requests to `user`/`studio`/`admin` pages are redirected to `/`.

| Auth | Paths |
|---|---|
| none / optional | `/`, `/login`, `/help`, `/help/c/{cid}`, `/help/guides`, `/help/guides/{name}`, `/glossary`, `/help/tools`, `/about`, `/comparison`, `/oauth/authorize`; and the 301 redirects `/help/ai`, `/help/enterprise`, `/help/tutorials`, `/help/glossary`, `/help/storage`, `/docs`, `/docs/view/{doc_path}` |
| user | `/dashboard`, `/account/password`, `/account/apikeys`, `/tools` (`?domain=<name>` preselects a tool domain; `unfiled` for the root), `/tools/domains` (one card per tool domain with the caller's visible tool count), `/tools/{tool_name}/execute`, `/tools/{tool_name}/schema`, `/prompts`, `/prompts/{prompt_name}`, `/prompts/{prompt_name}/test`, `/prompts/category/{category}`, `/prompts/tag/{tag}`, `/reports` (Usage), `/reports/library` (the reports you may run), `/reports/library/{name}` (one report: parameters, runs, files), `/composite/builder`, `/ai/settings`, `/ask`, `/conversations`, `/playground`, `/monitoring/usage`, `/net/instances`, `/net/instances/this`, `/net/instances/{net}/{instance}`, `/net/access` |
| admin | `/admin/users`, `/admin/users/create`, `/admin/tools`, `/admin/system-monitor`, `/admin/prompts`, `/admin/async-tasks`, `/admin/apikeys`, `/admin/apikeys/create`, `/admin/apikeys/{key_id}/view`, `/admin/federation`, `/admin/sajhanet`, `/admin/sajhanet/overview`, `/admin/sajhanet/tools`, `/admin/sajhanet/reviews`, `/admin/sajhanet/users`, `/admin/sajhanet/blocks`, `/admin/sajhanet/keys`, `/admin/sajhanet/snapshots`, `/admin/sajhanet/activity`, `/admin/sajhanet/certificates`, `/admin/sajhanet/settings`, `/admin/sajhanet/sponsored`, `/admin/sajhanet/changes`, `/admin/connectors`, `/admin/streams`, `/admin/streams/topics`, `/admin/streams/subscriptions`, `/admin/streams/watches`, `/admin/streams/settings`, `/prompts/create`, `/tools/{tool_name}/config`, `/monitoring/tools`, `/monitoring/users` |
| studio | `/studio`, `/studio/rest`, `/studio/dbquery`, `/studio/script`, `/studio/livelink`, `/studio/olap`, `/studio/powerbi`, `/studio/powerbidax`, `/studio/sharepoint`, `/studio/examples`, `/studio/api-import`, `/studio/describe`, `/studio/llm`, `/studio/stream` (each needs its creator's permission; `/studio/stream` only while streams are on) |
| admin (Studio) | `/studio/planners`, `/studio/json` |

### 4.15 Python Playground (`playground_routes.py`)

The playground runs Python in the browser; none of these routes executes code. Its tool
calls use `POST /api/tools/execute` and `POST /api/ai/ask` above, with the user's session.
Headers and settings: [Python Playground](../getting-started/Python%20Playground.md).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/playground` | user | The page. Sends COOP `same-origin`, COEP `require-corp` and its own CSP; 404 when `playground.enabled` is false. |
| GET | `/api/playground/worker.js` | user | The Web Worker script (an ES module); the only response whose CSP allows `'wasm-unsafe-eval'`. |
| GET | `/api/playground/sajha.py` | user | Source of the `sajha` module installed into Pyodide (`text/x-python`). |
| GET | `/api/playground/runtime.py` | user | Source of the cell runner installed into Pyodide. |
| GET | `/api/playground/tools` | user | `{tools: [{name, description, category}], count}`: the enabled tools this caller may execute (what `sajha.tools()` returns). |

### 4.16 Federation (`federation_routes.py`)

Proxied MCP servers (upstreams) behind SAJHA, managed on the Proxied MCP servers page. Every route is admin only and every change is written to
the audit log. Errors are `{"error": "message"}` (400 invalid or unsafe definition, 404 no
such upstream or item, 502 the upstream failed). Behaviour: [Federation](../architecture/Federation.md).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/admin/federation` | admin | The Proxied MCP servers page (federation): every proxied server, its vendor, internal or external, prefix, transport, status and tools, then discovered items and approvals. |
| GET | `/api/federation/upstreams` | admin | `{summary, upstreams: [...]}`: every upstream (proxied MCP server) with its `source` (`config`, `file` for the mcpServers file, `store`), `vendor`, `external`, prefix, transport, state (`connected`, `connecting`, `error`, `disabled`, `needs_sign_in`), `tools` (the number registered), protocol version, server info, last error, counts, breaker and discovered items. |
| GET | `/api/federation/upstreams/{upstream_id}` | admin | One upstream's status. |
| POST | `/api/federation/upstreams` | admin | Add an upstream (body: the upstream fields; secrets as references). 201. |
| PUT | `/api/federation/upstreams/{upstream_id}` | admin | Replace an upstream added on the page (not one from configuration or the mcpServers file). |
| DELETE | `/api/federation/upstreams/{upstream_id}` | admin | Remove an upstream added on the page; its tools leave the registry. |
| POST | `/api/federation/upstreams/{upstream_id}/refresh` | admin | Reconnect if needed and re-discover now. |
| POST | `/api/federation/upstreams/{upstream_id}/items` | admin | `{"kind": "tool" \| "prompt" \| "resource", "name", "action"}`; actions `approve`, `reject`, `disable`, `enable`, `reset`, `approve_all`. Returns `{ok, changed}`; 400 when approving an `invalid` tool (the reason is in the message). |
| POST | `/api/federation/test` | admin | Connect to an unsaved upstream definition: `{ok, protocol_version, server_info, tools, prompts, resources}` or `{ok: false, error}`. |

### 4.17 Connected accounts (`accounts_routes.py`)

Users' links to third-party services. Pages and forms use the session cookie; every form
that changes state carries the page's CSRF token. No route ever returns a token.
Behaviour: [Connected Accounts](../architecture/Connected%20Accounts.md).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/account/connections` | user | The Connected accounts page (`?connect=<id>&scope=...` highlights one service). |
| POST | `/account/connections/{provider}/connect` | user (form, CSRF) | Start linking: 303 to the provider's authorize URL; sets the `sajha_acct_flow` cookie. |
| GET | `/account/connections/{provider}/callback` | user | The provider's redirect back: 303 to the page on success, 400 with the reason otherwise. |
| POST | `/account/connections/{provider}/disconnect` | user (form, CSRF) | Revoke at the provider where possible and delete the link. |
| GET | `/api/accounts/connections` | user | `{providers, connections, connect_url}`: configured providers and the caller's links (metadata). |
| DELETE | `/api/accounts/connections/{provider}` | user | Disconnect; a cookie session needs `X-CSRF-Token`. 404 when there was no link. |
| GET | `/admin/connections` | admin | Every user's links, providers, vault keys; unlink and re-encrypt. |
| POST | `/admin/connections/revoke` | admin (form, CSRF) | Unlink `provider` for `user_id`. |
| POST | `/admin/connections/rotate` | admin (form, CSRF) | Re-encrypt every link with the current vault key. |
| GET | `/api/admin/accounts/connections` | admin | Every link's metadata (`?user=`, `?provider=`). |

#### Server connections (`server_connections_routes.py`)

Each user's own credential for proxied MCP servers that act as them: a personal token
(`auth.type: token_user`) or an OAuth sign-in at the vendor (`auth.type: oauth_user`). Forms carry the
page's CSRF token; a cookie session calling the JSON API sends `X-CSRF-Token`. No route ever returns a
saved token: status carries `token_hint` (`••••` and the last four characters) for a personal token, and
`scopes`, `expires_at`, `refreshable` and `write_granted` for an OAuth sign-in. Behaviour:
[Federation §3, Per-user credentials](../architecture/Federation.md#per-user-credentials-token_user) and
[Per-user OAuth sign-in](../architecture/Federation.md#per-user-oauth-sign-in-oauth_user).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/account/server-connections` | user | The Server connections page: each per-user proxied server with connected, needs re-connect or not connected. |
| GET | `/account/server-connections/{upstream}` | user | The connect page for one server (where "connect your account" answers point). |
| POST | `/account/server-connections/{upstream}/token` | user (form, CSRF) | Save or replace the token (`token`; tested with `tools/list` unless `skip_test`); 303 to the list, 400 with the reason. |
| POST | `/account/server-connections/{upstream}/oauth/start` | user (form, CSRF) | `oauth_user`: 303 to the vendor's authorization page (state, PKCE `S256`, resource indicator; read scopes, plus the write scopes when `write=1`), setting the HttpOnly flow cookie `sajha_upstream_flow`; 400 with the reason when discovery or registration fails. |
| GET | `/account/server-connections/oauth/callback` | user | The one redirect URI of every `oauth_user` upstream: checks `state` (issued to this user, unused, unexpired) and the flow cookie, exchanges `code` with the PKCE verifier, stores the tokens; 303 to `/account/server-connections?saved=<upstream>`, or `?error=<reason>`. |
| POST | `/account/server-connections/{upstream}/remove` | user (form, CSRF) | Forget the caller's token (an OAuth token is revoked at the vendor first where it offers revocation). |
| GET | `/api/accounts/server-connections` | user | `{connections}`: the caller's status per per-user server. |
| PUT | `/api/accounts/server-connections/{upstream}` | user | `{"token", "test": true}`: save; `{connection}` or 400 `{error}`. |
| DELETE | `/api/accounts/server-connections/{upstream}` | user | Remove; 404 when there was none. |
| GET | `/admin/server-connections` | admin | Who is connected to which server; revoke. |
| POST | `/admin/server-connections/revoke` | admin (form, CSRF) | Remove `upstream`'s token of `user_id`. |
| GET | `/api/admin/server-connections` | admin | Every connection's metadata (`?server=`, `?user=`). |
| DELETE | `/api/admin/server-connections/{upstream}/{user}` | admin | Revoke one; 404 when there was none. |

### 4.18 Policies, approvals and audit (`policy_routes.py`)

The policy engine and the tamper-evident audit. Every route is admin only; a cookie session
sends the page's CSRF token (form field `csrf`, or header `X-CSRF-Token`) on state changes.
Behaviour: [Policy and Audit](../architecture/Policy%20and%20Audit.md). How a tool call
answers a policy outcome (403, 202 with `approval_id`, 429 with `Retry-After` on
`POST /api/tools/execute`) is in its section 5.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/admin/policies` | admin | The Policies page: files, rules, parse errors, test bench. |
| GET | `/api/policy/policies` | admin | Every policy file with its rules, errors and the engine's settings. |
| POST | `/api/policy/reload` | admin (CSRF) | Reload the policy directory now. |
| POST | `/api/policy/test` | admin | The test bench: `{tool, arguments, user, roles, api_key, anonymous, auth_type, source, time, include_disabled, output}` → `{decision, would_run, output?}`. Nothing runs. |
| GET | `/admin/approvals` | admin | The Approvals page. |
| POST | `/admin/approvals/{aid}/decide` | admin (form, CSRF) | `decision=approve` or `deny`, optional `note`. |
| GET | `/api/policy/approvals` | admin | `{approvals: [...]}` (`?status=pending` and so on). |
| POST | `/api/policy/approvals/{aid}/approve` | admin (CSRF) | Approve (`{"note"}` optional); 409 when already decided, expired or your own call. |
| POST | `/api/policy/approvals/{aid}/deny` | admin (CSRF) | Deny. |
| GET | `/admin/audit` | admin | The Audit page (`?event=policy.*`, `?actor=`). |
| GET | `/api/audit/records` | admin | Recent hash-chained records, merged across chains (`?limit`, `?event`, `?actor`, `?chain`). |
| GET | `/api/audit/verify` | admin | Verify every chain (`?chain=` one): `{ok, chains: [{chain_id, ok, problems, warnings, ...}]}`. |
| POST | `/api/audit/anchor` | admin (CSRF) | Sign this worker's chain head now. |
| GET | `/api/audit/sinks` | admin | This worker's chain writer and SIEM sink status. |

### 4.19 Tool quality (`quality_routes.py`)

Probes, saved test runs, the linter, evals and tool versions. Every route is admin only; a
cookie session sends the page's CSRF token (form field `csrf`, or header `X-CSRF-Token`) on
state changes. Behaviour: [Tool Quality](../architecture/Tool%20Quality.md).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/admin/tool-health` | admin | The Tool Health page (`?run=<id>` a saved test run, `?lint=1&level=` the linter). |
| POST | `/admin/tool-health/probes/{tool}/run` | admin (form, CSRF) | Run the tool's probe now. |
| POST | `/admin/tool-health/tests/run` | admin (form, CSRF) | Run the test harness: `tool` (glob), `mode` (`replay`, `auto`, `live`); saves the run. |
| GET | `/api/quality/probes` | admin | `{enabled, probes: [...]}`: every probe with its schedule, last result and history. |
| POST | `/api/quality/probes/{tool}/run` | admin (CSRF) | Run one probe now; 404 when the tool has none. |
| GET | `/api/quality/check` | admin | `{cron, results}`: the live tool check's latest outcome per tool (`results[tool]`: folder, outcome, message, arguments and where they came from, duration, error class, `at`). Run the check with `python -m sajha.quality check`. |
| GET | `/api/quality/lint` | admin | `{summary, findings}` (`?tool=` glob). |
| POST | `/api/quality/tests/run` | admin (CSRF) | `{"tool", "mode"}` → `{id, summary, results}`. |
| GET | `/api/quality/runs` | admin | Saved runs (`?kind=test|eval`). |
| GET | `/api/quality/runs/{id}` | admin | One saved run with its detail. |
| GET | `/admin/evals` | admin | The Evals page (`?run=<id>`, `?a=<id>&b=<id>` compares). |
| POST | `/admin/evals/run` | admin (form, CSRF) | Start a run: `set_name`, `model`, `planner`. |
| GET | `/api/quality/evals` | admin | `{sets, runs}`. |
| POST | `/api/quality/evals/run` | admin (CSRF) | `{"set", "model"?, "planner"?}` → 202 `{id, status: "running"}`. |
| GET | `/api/quality/evals/compare` | admin | `?a=<id>&b=<id>` → metric deltas, regressed and improved questions. |
| GET | `/admin/tool-versions` | admin | The Tool Versions page (`?new=<tool>` starts a versions file). |
| POST | `/admin/tool-versions/{tool}/{action}` | admin (form, CSRF) | `save` (`text`), `canary` (`version`, `percent`), `promote` (`version`), `clear` (`version`: clear a rollback). |
| GET | `/api/quality/versions` | admin | Every versioned tool: versions, routing, window statistics, rollbacks, file errors. |
| PUT | `/api/quality/versions/{tool}` | admin (CSRF) | The versions file as the YAML body; validated before it is written (400 with the reason). |
| POST | `/api/quality/versions/{tool}/canary` | admin (CSRF) | `{"version", "percent"}`. |
| POST | `/api/quality/versions/{tool}/promote` | admin (CSRF) | `{"version"}`: make it stable and clear its rollback. |
| DELETE | `/api/quality/versions/{tool}/rollback/{version}` | admin (CSRF) | Clear an automatic rollback. |

#### Planner routing (`planner_routing_routes.py`)

Planners ranked from results, proposals approved by a person, versions, rollback and the online
bandit's kill switch. Admin only; CSRF as above. Behaviour:
[LLM Tools](../architecture/LLM%20Tools.md#913-automatic-planner-selection) §9.13.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/admin/planner-routing` | admin | The Planner routing page (`?proposal=<id>` opens one). |
| POST | `/admin/planner-routing/learn` | admin (form, CSRF) | Rank planners now and write a proposal. |
| POST | `/admin/planner-routing/{id}/approve` | admin (form, CSRF) | `hash` (the reviewed one), `approve`, `note`: the rules become a new active version. |
| POST | `/admin/planner-routing/{id}/reject` | admin (form, CSRF) | `reason`. |
| POST | `/admin/planner-routing/activate` | admin (form, CSRF) | `version` (`0`: no rules), `reason`: roll back or forward. |
| POST | `/admin/planner-routing/bandit` | admin (form, CSRF) | `action`: `stop` (set the kill switch), `resume`, `reset` (clear the statistics). |
| GET | `/api/ai/planner-routing` | admin | `{settings, dir, active, rules, versions, history, proposals, bandit}`. |
| GET | `/api/ai/planner-routing/proposals/{id}` | admin | One proposal: rules with their evidence, `diff`, `hash`, `status`. |
| POST | `/api/ai/planner-routing/learn` | admin (CSRF) | → `{success, notice, doc}` (the proposal). |
| POST | `/api/ai/planner-routing/proposals/{id}/approve` | admin (CSRF) | `{"hash", "approve": true, "note"?}`; 409 for another hash, a decided or empty proposal, or a pending second approval (`approval_id`); 403 when the policy engine denies. |
| POST | `/api/ai/planner-routing/proposals/{id}/reject` | admin (CSRF) | `{"reason"?}`. |
| POST | `/api/ai/planner-routing/activate` | admin (CSRF) | `{"version", "reason"?}`; 404 for an unknown version. |
| POST | `/api/ai/planner-routing/bandit` | admin (CSRF) | `{"action": "stop" or "resume" or "reset"}`. |

### 4.20 Workflows (`workflow_routes.py`)

Workflow definitions, runs and inbound webhooks. Signed-in users manage their own
workflows; administrators see and manage all; only administrators may publish one as a
tool. Behaviour, the definition format and the webhook signature:
[Workflows](../architecture/Workflows.md).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/workflows` | user | The Workflows page. |
| GET | `/api/workflows` | user | `{workflows: [...], status}`. |
| POST | `/api/workflows` | user | Create or update: a JSON definition, a YAML body (`Content-Type: application/yaml`), or `{"text": "..."}`. 400 with the reason when invalid, 403 when not yours. |
| POST | `/api/workflows/validate` | user | `{valid, definition, yaml, order}`; nothing is saved. |
| GET | `/api/workflows/{name}` | owner, admin | One workflow (`?format=yaml`; `?reveal=1` shows webhook secrets). |
| PUT | `/api/workflows/{name}` | owner, admin | Update (version + 1). |
| DELETE | `/api/workflows/{name}` | owner, admin | Delete it and its run history (active runs are cancelled). |
| POST | `/api/workflows/{name}/enable`, `/api/workflows/{name}/disable` | owner, admin | Switch its triggers and published tool on or off. |
| POST | `/api/workflows/{name}/runs` | owner, admin | `{"input", "wait"?, "idempotency_key"?}` (or an `Idempotency-Key` header) → `{run}`; 200 when finished within `wait`, else 202. |
| GET | `/api/workflows/{name}/runs` | owner, admin | `{runs}` (`?status`, `?limit`). |
| GET | `/api/workflows/runs/{id}` | owner, admin | `{run}` with its `steps`. |
| POST | `/api/workflows/runs/{id}/cancel` | owner, admin | Cancel. |
| POST | `/api/workflows/runs/{id}/rerun` | owner, admin | `{"from_step"?, "latest_definition"?}` → 202 `{run}`. |
| POST | `/api/workflows/{name}/hooks/{trigger}` | HMAC signature | Inbound webhook: `X-Sajha-Timestamp`, `X-Sajha-Signature`, optional `X-Sajha-Delivery`; 202 `{run_id}`, 401 bad signature or stale timestamp, 409 replay, 404 unknown trigger. |

### 4.21 Data connectors (`connectors_routes.py`)

Connections to databases, warehouses, vector stores and search clusters, and the tools generated
for them. Every route is admin only; changes are audited. Behaviour:
[Data Connectors](../architecture/Data%20Connectors.md).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/admin/connectors` | admin | The Data Connectors page. |
| GET | `/api/connectors` | admin | `{connections: [...]}`: each record's summary, its tools (loaded or not), idle pooled connections. |
| GET | `/api/connectors/kinds` | admin | `{kinds: [...]}`: each kind, its family, Python package, whether it is installed, per-user support. |
| POST | `/api/connectors` | admin | Create or replace a connection (the record; `"create": true` refuses an existing id); writes it and syncs its tools. 400 with the field at fault. |
| POST | `/api/connectors/test` | admin | Connect with an unsaved definition: `{success, server_version, tables}` or `{success: false, error}`. |
| POST | `/api/connectors/sync` | admin | Regenerate every connection's tools and remove orphans (no database is opened). |
| POST | `/api/connectors/view-preview` | admin | `{"connection": <record>}`: the input schema its last view would get. |
| GET | `/api/connectors/{cid}` | admin | `{connection}`: the stored record (secret references, never values). |
| DELETE | `/api/connectors/{cid}` | admin | Remove the connection and its tools. |
| POST | `/api/connectors/{cid}/refresh` | admin | Re-read the catalog: `{tables, truncated}`. |
| GET | `/api/connectors/{cid}/tables` | admin | The allowed tables (or collections). |
| GET | `/api/connectors/{cid}/describe` | admin | `?table=`: what `<id>__describe_table` (or `__describe_collection`, or for a `kafka` connection `__describe_topic`) returns. |

### 4.21a Streams (`streams_routes.py`)

The Streams console pages and their API, for administrators; every change is audited and a
cookie session sends the page's `X-CSRF-Token`. Callers do not read streams here: they use the
streaming tools and `sajha_stream_*` tools over MCP, REST or A2A. With streams off (or unable to
run here) the pages say why and the actions answer 409. Behaviour:
[Streaming Tools](../architecture/Streaming%20Tools.md).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/admin/streams` | admin | Overview: state (or the reason it is off), backend, live topics with their source lease holder, retained events, freshness and subscribers. |
| GET | `/admin/streams/topics` | admin | Topics: enable, retention and idle TTL within the ceilings, materialize, purge; `?connection=` narrows to one broker connection. |
| GET | `/admin/streams/subscriptions` | admin | Open subscriptions; force-close. |
| GET | `/admin/streams/watches` | admin | Watches; pause, resume, delete, fire history. |
| GET | `/admin/streams/settings` | admin | Every `streams.*` key: configured value and origin, runtime override, effective value. |
| GET | `/api/streams/overview` | admin | What the overview page shows, as JSON. |
| GET | `/api/streams/topics` | admin | `{topics, families, ceilings, default_enabled, allow_materialize}`. |
| POST | `/api/streams/topics/{topic:path}` | admin | `{enabled?, materialized?, retention?: {max_events, max_age_seconds}, ttl?: {topic_idle_seconds}}`; 400 above a ceiling. |
| POST | `/api/streams/topics/{topic:path}/purge` | admin | Delete the retained events (and state view) of every live instance of the topic; readers get a gap. |
| GET | `/api/streams/subscriptions` | admin | `{subscriptions, remote}`: owner, tool, topic, mode, age, reads, events, bytes, cursor position against the head, and `net` (net, peer, user, home handle) for a subscription held for another instance of a SAJHA Net; `remote`: the handles this server's users hold at other instances (host, net, qualified name, host subscription; [Streaming Tools](../architecture/Streaming%20Tools.md) §15). |
| POST | `/api/streams/subscriptions/{sid}/close` | admin | `{reason}`: close it; the owner's next read is told the reason. |
| GET | `/api/streams/watches` | admin | `{watches}`. |
| GET | `/api/streams/watches/{wid}/fires` | admin | `{fires}`: the bounded fire history. |
| POST | `/api/streams/watches/{wid}/pause` | admin | Pause an armed watch. |
| POST | `/api/streams/watches/{wid}/resume` | admin | Re-arm a paused watch. |
| DELETE | `/api/streams/watches/{wid}` | admin | Delete a watch and its history. |
| GET | `/api/streams/settings` | admin | `{settings, meta}` as the settings page. |
| POST | `/api/streams/settings` | admin | `{changes: {key: value or null}}`: switch off, lower a `max` or raise a `min` limit, or restore (null); 400 for anything beyond configuration or a key that needs a restart. |

### 4.22 System notices (`notices_routes.py`)

What needs attention, as the console's banner, navbar badge and dashboard panel show it. A
signed-in user sees notices with audience `everyone`; an administrator sees all. Fields,
lifecycle and sources: [System Notices](../architecture/System%20Notices.md).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/notices` | user | The caller's view: `{enabled, notices, banner, others, badge, is_admin, version}`; `?cleared=1` adds `cleared` (recently cleared); an administrator signed in by cookie also gets `csrf`. |
| GET | `/api/notices/stream` | user | Server-sent events: `event: notices` with the same view, at once and after every change (`?cleared=1` as above). |
| GET | `/api/admin/notices` | admin | `{enabled, notices}`: `?state=open` (default), `cleared` or `all`; `?source=`. 400 for another state. |
| POST | `/api/admin/notices/{id}/acknowledge` | admin (CSRF) | Acknowledge an active notice → `{notice}`; 404 unknown id. |
| POST | `/api/admin/notices/{id}/clear` | admin (CSRF) | Clear it now (reason `admin`) → `{notice}`; a source whose condition still holds raises it again. 404 unknown id. |

### 4.23 OpenAI-compatible endpoint (`openai_routes.py`)

SAJHA's gateway in the OpenAI wire format, so an OpenAI SDK or tool uses it by changing only its
base URL (`http://host:3002/v1`) and key. Off by default: with `ai.openai_api.enabled: false`
every route here answers 404. Behaviour, identity and governance:
[LLM Tools](../architecture/LLM%20Tools.md#134-sajha-as-an-openai-compatible-endpoint) section 13.4.

**Auth.** A SAJHA API key as the bearer token (`Authorization: Bearer sja_...`; an owned key acts
as its owner), or `X-API-Key`, or a SAJHA JWT as the bearer; the console's session cookie only
with `ai.openai_api.cookie_auth: true`. A missing or bad credential is 401 with code
`invalid_api_key`.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/v1/chat/completions` | key | A Chat Completions request; `stream: true` answers server-sent `chat.completion.chunk` events ending with `data: [DONE]` (`stream_options.include_usage` adds the usage chunk). `model` is an alias (`default`, `fast`, ...), `provider/model`, or `sajha:<tool>` for an LLM tool. The optional `sajha` object (`extra_body={"sajha": {...}}` in the SDKs) takes `conversation_id` (`"new"` or an id) and `arguments` for an LLM tool; it never sets the caller. The response carries SAJHA's details in `sajha` (provider, cost, cache, and for a tool `stopped_by`, `conversation_id`). |
| GET | `/v1/models` | key | The models the caller's role may use: the gateway's aliases, every allowed `provider/model`, and `sajha:<tool>` for each enabled LLM tool the caller may execute (`ai.openai_api.llm_tools`). |
| GET | `/v1/models/{model}` | key | One of those models; 404 `model_not_found` otherwise. |
| POST | `/v1/embeddings` | key | `{model, input, encoding_format?}` (`float` or `base64`, the SDKs' default) through the embedding alias's candidates. |

Errors use OpenAI's shape, `{"error": {"message", "type", "param", "code"}}`: 400
`invalid_request_error`, 401 `invalid_api_key`, 403 `permission_error` (a policy denial), 404
`model_not_found` (an unknown model and one the caller may not use look the same), 413 a body over
`ai.openai_api.max_body_bytes`, 429 `rate_limit_error` (a policy rate limit, with `Retry-After`)
or `insufficient_quota` (a token budget), 502/503 `server_error` (no model available, a provider
failure, an LLM tool that ended `busy` or `failed`). An error after streaming began arrives as a
`data: {"error": ...}` event before `data: [DONE]`.

```bash
curl http://localhost:3002/v1/chat/completions -H "Authorization: Bearer sja_key" \
  -H "Content-Type: application/json" \
  -d '{"model": "default", "messages": [{"role": "user", "content": "Hello"}]}'
```

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:3002/v1", api_key="sja_key")
client.chat.completions.create(model="sajha:llm_docs_qa", messages=[{"role": "user", "content": "How do I enable OAuth?"}],
                               extra_body={"sajha": {"conversation_id": "new"}})
```

### 4.24 SAJHA Net (`sajhanet_routes.py`)

SAJHA servers joined into nets. Off by default (`sajhanet.enabled`); the keys are in the
[Configuration Reference](../getting-started/Configuration%20Reference.md#sajha-net) and the design
in [SAJHA Net](../architecture/SAJHA%20Net.md).

**Protocol endpoints.** `/sajhanet/{path}` (every method) carries the SAJHA Net protocol on the
normal port: the paths, bodies, signatures and refusals are specified, not repeated here, in the
[SAJHA Net Protocol](SAJHA%20Net%20Protocol.md#72-endpoints) §7. The server answers a bare `404`
(no body, no signature) when SAJHA Net is off, when `Sajha-Net-Name` is missing or names a net it
is not in, for a browser navigation (`Sec-Fetch-Mode: navigate`), and on the paths of features it
does not offer; its responses never carry CORS headers. Requests are signed by participants, not
authenticated by session or API key. Served today: gossip ping and ping-req, membership sync and
leave, the revocation list, the catalog and conflicts endpoints, the key directory and blocks, visibility
(`POST /sajhanet/v1/catalog/visibility`, protocol §10.5) where a key directory runs, the token endpoint
(`POST /sajhanet/v1/token`, protocol §15.9) in nets where this server accepts the `token_exchange`
identity, and on the CA instance enrollment and renewal. With `sajhanet.mtls: require`, a net request here
or at `/mcp` without a verified TLS client certificate matching its signing certificate gets an unsigned
`401` (`certificate_invalid`). A participant this server sponsors (kind
`sponsored`) shares its URL: a request whose `Sajha-Net-To` names it is served by its node.

**Admin API.** Admin only; every change is written to the audit log. Errors are
`{"error": "message", ...}`: 400 a bad request or an address the network rules refuse, 404 a net
this server is not configured for, 409 a state conflict (a held name, with `holder`; a CA that is
not here or already initialised), 429 too many peer additions, 502 the peer or CA refused or did
not answer (with `reason`), 503 SAJHA Net is off.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/admin/sajhanet` | admin | The SAJHA Net page: each net, this server's name and certificate there, joined or not, the members and their states; add a peer by address; runtime seeds with Remove; the admission panel (open mode: the remembered first-use keys with Forget; manual mode: the pins, add and remove; `builtin_ca`: the CA's issued certificates with Revoke, waiting enrollment tokens, Create token, and Initialise when the CA has no key yet), each change confirmed first; identity and access (blocks here and published by others, add and remove a block, remote users, the key directory and a re-sync). |
| GET | `/net/instances` | user | The Instances page: every participant of this server's nets, this server first (a net of one when SAJHA Net is off or nobody else has joined), with kind, vendor, region, labels, state, last seen and how many of its tools the signed-in user may use here; search and filters. Read-only. |
| GET | `/net/instances/{net}/{instance}` | user | One participant's tools offered to the signed-in user (this server: its own tools): name, qualified name, alias, description, inputs, outputs, health, latency, and a Try it link to `/tools/{name}/execute`. 404 for a participant this server does not know. `/net/instances/this` shows this server's entry in its first net. For an administrator and another member, `?tab=traffic\|users\|keys\|blocks\|history` opens its other tabs (the detail route below). |
| GET | `/api/sajhanet/instances` | user | The Instances page as JSON: `{enabled, nets: [{net, instance, networked, single_member, state, instances: [{net, name, kind, vendor, region, labels, state, last_seen, url, self, networked, tools_total, tools_usable, note}]}]}`. |
| GET | `/api/sajhanet/instances/{net}/{instance}` | user | One participant and the tools it offers the caller (`{net, instance, tools: [{name, qualified_name, alias, description, inputs, outputs, state, version, latency_ms, try_it}]}`); 404 when unknown. |
| GET | `/admin/sajhanet/tools` | admin | The Remote tools page: the host and tool table with filters (net, host, state, trust), Approve and Withdraw for tools under `review` trust (the approve API below), each tool's data classes, and the contract conflicts with every offer and description warnings. |
| GET | `/api/sajhanet/status` | admin | `{enabled, protocol_versions, nets: [...], plugins: [...], sponsored: [...]}`: per net the instance name, URL, founder, seeds and runtime seeds, error, joined, refused (a `name_conflict` with the holder), features, incarnation, certificate, revocation-list version, the gossip agent's holder, `vendor` (this server's, [SAJHA Net](../architecture/SAJHA%20Net.md) §5.6) and the members (name, state, URL, kind, `sponsor` for a sponsored member, `vendor`, incarnation, last seen); `plugins` the third-party plug-ins loaded at start (`source`, `kind`, `name`, `error`, empty when it loaded); `sponsored` as `GET /api/sajhanet/sponsored`. |
| POST | `/api/sajhanet/nets/{net}/peers` | admin | `{"address": "ip:port" \| "host:port" \| URL, "keep_as_seed"?}`: contact that address now with an ordinary signed join. Refused before any contact when the address fails the SSRF rules (`sajhanet.allowed_networks`). On success `{ok, peer, url, kept_as_seed}`; on failure nothing is stored. |
| DELETE | `/api/sajhanet/nets/{net}/seeds` | admin | `{"url"}`: remove a runtime seed. 404 when it is not one. |
| GET | `/api/sajhanet/nets/{net}/first-use` | admin | Open mode: `{net, keys}`, each instance name and the key thumbprint first seen for it. |
| DELETE | `/api/sajhanet/nets/{net}/first-use/{instance}` | admin | Open mode: forget the key remembered for an instance that was replaced on purpose, with the member record, name lineage and cached certificates this server holds for it (404 if none). |
| POST | `/api/sajhanet/nets/{net}/rejoin` | admin | Clear this server's held `name_conflict` refusal and try to join now (after the members forgot the old key of its name): `{net, joined, had_refusal, refused}`; a new refusal is held again. |
| POST | `/api/sajhanet/nets/{net}/ca/init` | admin | On the net's CA instance (`ca.enabled`, or any net of one: a net with no seeds), once: create the CA key (owner-only file at `ca.key_ref`) and certificate, and this server's own certificate. `{ca_certificate, thumbprint, key_ref}`. |
| GET | `/api/sajhanet/nets/{net}/ca` | admin | On the CA instance: issued certificates (instance, serial, host, thumbprint, not after, `renews`), pending tokens and the revocation list. |
| POST | `/api/sajhanet/nets/{net}/ca/tokens` | admin | `{"instance", "host"?}`: a single-use enrollment token for that name (shown once), with the CA URL and certificate to give the new server. 409 with `holder` when the name is held by an unrevoked certificate. |
| POST | `/api/sajhanet/nets/{net}/ca/revoke` | admin | `{"instance"}` (removal from the net) or `{"serial"}` (one certificate), `reason?`: a new signed revocation list version, spread by gossip. |
| POST | `/api/sajhanet/nets/{net}/enroll` | admin | `{"ca_url", "token"}`: this server generates a key, obtains its certificate from the CA instance and joins. |
| POST | `/api/sajhanet/nets/{net}/renew` | admin | Renew this server's certificate now with a new key (it also renews by itself when a third of its validity remains). |
| POST | `/api/sajhanet/nets/{net}/pins` | admin | Manual mode: `{"thumbprint"}` pins a peer's self-signed certificate for the net. |
| DELETE | `/api/sajhanet/nets/{net}/pins` | admin | Manual mode: `{"thumbprint"}` removes a pin (the revocation in manual mode). |
| GET | `/api/sajhanet/nets/{net}/blocks` | admin | This server's blocks in the net (`id`, `level`, `target_instance`, `tool` and `direction` or `user`, `reason`, `set_at`, `set_by`, `expires_at`, `active`), its blocks-document `version`, and the blocks other members publish (`published`, by member). |
| POST | `/api/sajhanet/nets/{net}/blocks` | admin | `{"level": "instance"\|"inbound"\|"outbound"\|"tool"\|"user", "target_instance", "reason", "tool"?, "direction"? ("inbound": refuse calls to a host tool; "outbound": hide a remote tool by qualified name, glob allowed), "user"? (`alice@risk-eu`), "expires_in_minutes"?, "withhold_reason"?}`. A reason is required. Takes effect on the next request, is audited and published (§12 of the protocol); answers the block with `effect`, a sentence naming what changes. |
| DELETE | `/api/sajhanet/nets/{net}/blocks/{id}` | admin | `{"reason"?}`: remove a block. 404 when there is none. |
| GET | `/api/sajhanet/nets/{net}/users` | admin | Remote users: explicit `links`, the merged `role_maps` (configuration and runtime), instances whose users are not matched by name, the `unknown` and `remote_admin` settings, and `seen`: each remote user who called recently and how they resolved (`link`, `name`, `role_map`, `admin`, `refused`, `blocked`). |
| POST | `/api/sajhanet/nets/{net}/users/links` | admin | `{"remote_user": "alice@risk-eu", "local_user"}`: calls by that remote user run as the local account. 404 when the local account does not exist. |
| DELETE | `/api/sajhanet/nets/{net}/users/links` | admin | `{"remote_user"}`: remove a link. |
| PUT | `/api/sajhanet/nets/{net}/role-maps/{instance}` | admin | `{"map": {"analyst": ["risk_analyst"]}}`: the roles users of `instance` (or `*`) get here when `sajhanet.users.unknown` is `map_roles`; an empty map removes it. |
| PUT | `/api/sajhanet/nets/{net}/name-matching/{instance}` | admin | `{"on": false}`: never match users of `instance` to local accounts by name (`true` matches them again). |
| GET | `/api/sajhanet/nets/{net}/keys` | admin | The net key directory, read-only: per home its record count, revoked and disabled records, highest version, unusable mark (`left`, `revoked`) and last received; with `?home=<instance>` that home's records (key id, prefix, name, owner, state, expiry, access mode, version; never a hash). |
| POST | `/api/sajhanet/nets/{net}/keys/resync` | admin | Re-pull every member's key records from version 0 and compare digests at the next gossip round. |
| GET | `/api/sajhanet/tools` | admin | The host and tool table (`?net=` for one net): `rows` (qualified name, net, host instance, host tool (the host's published name), tool part, `vendor` (an external server's, else the host's) and `external` (an external server's tool offered by the host, §5.6), `version`, `contract_hash`, `description_hash`, `trust`, `state`: `active`, `unavailable`, `held`, `hidden`, `invalid`, `blocked`, `quarantined`; `alias`; `resolution`: the row's place in its plain name's order and why, or why it is not eligible, such as `residency rule`; `data_classes`: `{arguments, results}` of the tool's data classes), `resolution` per plain name (`kind` `local`, `plain` or `unknown`, `order`, `skipped`), the `aliases` offered, `preferences`, `max_fallbacks` and `bare_aliases`. |
| GET | `/api/sajhanet/conflicts` | admin | Per net (`?net=`): the `quarantined` tool names with their reports (every offer and contract hash, `agreeing`, `differing`, the first differing JSON Pointer or annotation, `reported_by`, `since`, the text logged), this server's signed conflicts `document`, and description-only differences as `warnings`. |
| GET | `/api/sajhanet/catalogs` | admin | Per net: this server's catalog digest and exported tool count, each peer's live catalog (tools, hash, flags such as `contract_hash_mismatch` or `too_many_tools`, state, pulled at), the conflicts-document version, the quarantined names and pull counters. |
| GET | `/api/sajhanet/topology` | admin | The data of the topology map (`?net=` for one net): `{nets: [{name, nodes: [{name, kind, region, state, self, vendor, sponsor?}], edges: [{from, to, kind, tools, calls}]}]}`. `nodes` are this server (`self: true`, state `alive`) and every member it holds, with the member state (and, for a sponsored member, its `sponsor`). `edges` are what this server knows, by instance name: `offers` (own tools offered to a peer, or a peer's own tools offered here; `tools` the count), `reexports` (tools offered onward, with `origins`: the origin instances within the net, or `<net>/<instance>` for a bridge's source) and `calls` (call paths observed since this process started: calls this server sent and every step of the chains that reached it; `calls` the count, `tools` the distinct tools). `calls` is 0 on the other kinds. With SAJHA Net off: 503. |
| POST | `/api/sajhanet/nets/{net}/peers/{peer}/trust` | admin | `{"trust": "auto"\|"review"\|"pinned", "pinned"?: [tool, ...]}`: the peer's trust level for its tools ([SAJHA Net](../architecture/SAJHA%20Net.md) §7.3); the peer's catalog is pulled again at once. |
| POST | `/api/sajhanet/nets/{net}/peers/{peer}/tools/{tool}/approve` | admin | Under `review` trust: approve the peer's tool at the contract it offers now (a later change is held at this version until approved again). 404 when the peer does not offer it. |
| DELETE | `/api/sajhanet/nets/{net}/peers/{peer}/tools/{tool}/approve` | admin | Withdraw that approval. |
| GET | `/api/sajhanet/sponsored` | admin | `{sponsored: [...]}`: the plain MCP servers this server sponsors into its nets ([SAJHA Net](../architecture/SAJHA%20Net.md) §5.1): per entry `net`, `instance_name`, `upstream` (the federation upstream), `vendor`, `rename`, `tools` (globs), `region`, `labels`, `source` (`config` or `admin`), `sponsor`, `kind: "sponsored"`, `running`, `joined`, `error`, the `tools` it offers and its certificate thumbprint. |
| POST | `/api/sajhanet/sponsored` | admin | `{"net", "instance_name", "upstream", "vendor", "rename"?, "tools"?, "region"?, "labels"?}`: sponsor a federation upstream into a net under that instance name (`vendor` required; `rename` maps an upstream tool name to a published name; `external: true` is refused: a sponsored server is a member, an external server is configured in `sajhanet.external_servers` or the mcpServers file); kept in `<sajhanet.data_dir>/sponsored.json` and started at once. 400 an invalid name, no upstream, a missing or invalid vendor, or `external: true`; 404 a net this server is not configured for; 409 already sponsored. The answer is the entry as `GET` lists it; `error` says when it still needs a certificate (an instance that is not the net's CA participant: enroll it). |
| DELETE | `/api/sajhanet/sponsored/{net}/{instance}` | admin | Stop sponsoring (the participant leaves the net). 404 when it is not sponsored here; 409 when it comes from `sajhanet.sponsored` (remove it there). |
| POST | `/api/sajhanet/sponsored/{net}/{instance}/enroll` | admin | `{"ca_url", "token"}`: a certificate for the sponsored participant from the net's CA participant (a token for its instance name); it then joins. 502 when the CA refuses. |
| GET | `/admin/sajhanet/overview` | admin | The Net overview page for one net (`?net=`, the first configured net by default): totals, the topology map (drawn from `GET /api/sajhanet/topology`, with a table equivalent; members without links when that answers nothing), members and gossip health, open notices, quarantined and held tools (Approve), blocks, the admission panel, recent forwarded calls with trace ids, call-chain refusals and residency decisions. Read-only apart from the actions it names. |
| GET | `/api/sajhanet/overview` | admin | The Net overview as JSON (`?net=`): `{enabled, nets, net}`; `net` holds `instance`, `vendor`, `refused_tools` (own tools not offered because of their published name: local name -> `published`, `reason`), `admission`, `admission_detail` (`first_use` in open mode, `pins` in manual mode, `ca` in `builtin_ca` mode), `members`, `counts`, `gossip` (`state`, `level`, `words`, `joined_via`, `last_errors`, intervals), `notices`, `quarantined`, `warnings`, `held`, `remote_tools` (count by state), `router_counters`, `blocks` (`mine`, `published`), `activity` (`calls`, `chain_refusals`, `outcomes`, `residency` with `by_flow` and `recent`, read from the newest `net.*` audit records) and `fallback_topology`. With SAJHA Net off: `{enabled: false, nets, net: null, self}`. |
| GET | `/api/sajhanet/nets/{net}/pins` | admin | Manual mode: `{net, admission, configured, runtime}`, the pinned thumbprints from configuration and those added with `POST .../pins`. 404 for a net this server is not configured for. |
| GET | `/net/access` | user | The Net access page: every remote tool by name, the hosts offering it in resolution order with their state, and which of them this server lets the signed-in user call (Try it); this server's own tool count. Read-only. |
| GET | `/api/sajhanet/access` | user | The Net access page as JSON: `{enabled, local_total, local_usable, nets: [{net, instance, usable, listed, tools: [{name, alias, local, usable_hosts, hosts: [{instance, qualified_name, state, member_state, usable, try_it, order}]}]}]}`. |
| GET | `/admin/sajhanet/reviews` | admin | Conflicts and reviews (`?net=`): contract conflicts, tools held for review (Approve, Reject, Approve selected), name conflicts, description differences, refused own tool names, flagged catalogs ([SAJHA Net](../architecture/SAJHA%20Net.md) §17.1). |
| GET | `/admin/sajhanet/users` | admin | Users across the net (`?net=`): per other instance its users seen and how each resolved, links, role map, name matching; link, unlink, block a user. |
| GET | `/admin/sajhanet/blocks` | admin | Access and blocks (`?net=`): the access matrix, the blocks set here and those published by others; add and remove blocks. |
| GET | `/admin/sajhanet/keys` | admin | The key directory (`?net=`, `?home=`): records per home and one home's records; Re-sync now. |
| GET | `/admin/sajhanet/snapshots` | admin | The retained snapshots with chain and signature status; compare, download, restore. |
| GET | `/admin/sajhanet/activity` | admin | Live activity (`?net=`, `?trace=` for one call's records): cross-instance calls from the audit chain, refreshed every 5 seconds. |
| GET | `/admin/sajhanet/certificates` | admin | This server's certificate per net; on the CA instance issued certificates (Revoke, Re-issue), Create token, waiting tokens, the revocation list. |
| GET | `/admin/sajhanet/settings` | admin | Net settings: the nets in preference order, names, seeds and runtime seeds, gossip health, routing preferences, user defaults. |
| GET | `/admin/sajhanet/sponsored` | admin | Sponsored servers: list, sponsor, stop sponsoring, enroll. |
| GET | `/admin/sajhanet/changes` | admin | The change history of a net (`?net=`) with Undo. |
| GET | `/api/sajhanet/reviews` | admin | The conflicts and reviews queue as JSON (`?net=`): `{enabled, nets, net, items: [{kind: conflict\|held\|name\|description\|refused\|flagged, severity, tool, ...}], counts}`. |
| GET | `/api/sajhanet/nets/{net}/users/by-instance` | admin | Users across the net as JSON: `{available, instances: [{instance, seen, links, name_matching, role_map}], defaults}`. |
| GET | `/api/sajhanet/nets/{net}/access-matrix` | admin | `{instance, instances, matrix: [{caller, cells: [{host, state, by}]}], mine, published, members}`; `state` is `allowed`, `blocked`, `inbound`, `outbound`, `partial` or `self`. |
| GET | `/api/sajhanet/nets/{net}/instances/{instance}/detail` | admin | One member's tabs: `member`, `tools_in`, `tools_out`, `trust`, `traffic` (`to`, `from`, `outcomes`, `latency_p50_ms`, `recent`), `users`, `keys`, `blocks` (`mine`, `theirs`), `history`. |
| GET | `/api/sajhanet/activity` | admin | Cross-instance calls, newest first: `?net=&instance=&user=&tool=&outcome=ok\|refused&since=<ts>&limit=`; `{calls: [{at, from, to, side, tool, outcome, ok, attempt, user, trace_id}], newest, members}`. |
| GET | `/api/sajhanet/activity/trace/{trace_id}` | admin | This server's `net.*` audit records of one call and, per other instance, the address of its Live activity page for the same trace. |
| GET | `/api/sajhanet/certificates` | admin | Per net: this server's certificate and, on the CA instance, `ca` with `issued` (each `revoked` or not), `pending_tokens` and `revocation_list`. |
| GET | `/api/sajhanet/settings` | admin | Per net: name, region, labels, URL, admission, certificate, seeds, runtime seeds, gossip health, `default_name`; `routing` (preferences with `matches` per entry, fallbacks, aliases, strategy, default trust, hops) and user `defaults`. |
| GET | `/api/sajhanet/nets/{net}/blast-radius` | admin | What a change would take away, before it is made: `?kind=block_add&level=...&target_instance=...` (also `tool`, `user`, `direction`, `instance`, `peer`, `trust`, `remote_user`; kinds `block_add`, `block_remove`, `revoke`, `sponsor_remove`, `forget_key`, `unlink`, `trust`, `unapprove`): `{remote_users, remote_tools, local_users, local_tools, words}`. |
| GET | `/api/sajhanet/nets/{net}/changes` | admin | The net's change history, newest first (`?instance=`, `?limit=`): `{changes: [{id, at, by, kind, target, summary, reason, undo, final, undo_of, undone_at, undone_by, undo_reason}]}`. 503 with SAJHA Net off. |
| POST | `/api/sajhanet/nets/{net}/changes/{id}/undo` | admin | `{"reason"}` (required): apply the change's inverse as a new change. 404 unknown, 409 already undone or final. |
| GET | `/api/sajhanet/snapshots` | admin | `{status, snapshots: [{name, seq, created, size, sections, chain, signature, problems}], ok, problems, notes}`. |
| GET | `/api/sajhanet/snapshots/diff` | admin | `?a=&b=` (names, `latest`, `previous`): `{a, b, diff, lines}`. |
| GET | `/api/sajhanet/snapshots/{name}/download` | admin | The snapshot file (audited as `snapshot.downloaded`). |
| POST | `/api/sajhanet/snapshots/{name}/restore` | admin | `{"dry_run": true}` plans; `{"confirm": "<name>", "reason", "keys"?}` restores the roles, users and persistent key records the verified snapshot holds and the database lacks (audited as `snapshot.restored`). 409 when it does not verify. |

**Changes.** Every changing SAJHA Net admin route above (peers, seeds, CA, enrollment, renewal, pins, blocks,
links, role maps, name matching, key re-sync, trust, approvals, sponsoring) takes an optional `"reason"` in its
body, is kept in the net's change history (the `changes` routes above; [SAJHA Net](../architecture/SAJHA%20Net.md)
§17.1) and, from a console session (a cookie), needs the page's CSRF token in `X-CSRF-Token` (403 without it);
API keys and bearer tokens need none.

The block, link, role-map and name-matching changes refuse (403) a caller that arrived through the
net (`auth_type` `sajhanet`): net settings are changed only by an administrator signed in to this
server ([SAJHA Net](../architecture/SAJHA%20Net.md) §11.3).

**Forwarded calls on the MCP endpoint.** A `POST /mcp` that carries any `Sajha-Net-*` header is a
signed request from a participant ([SAJHA Net Protocol](SAJHA%20Net%20Protocol.md#15-tool-call-forwarding)
§15): it is verified and served by the net (`tools/call` in the order of §15.4, `tools/list` equal to
the catalog endpoint, `server/discover` and `initialize` with only that net's extension object), or
answered with a bare `404` when SAJHA Net is off or the net is not one of this server's. It is never
served as an anonymous or ordinarily authenticated request.

The command line wraps these as `sajha net ...` ([Command Line](../clients/Command%20Line.md)).


---

## 5. Error format

**REST (JSON) routes.** Handlers return an HTTP status with a JSON body of the form `{"error": "message"}`; prompt and some admin routes use `{"success": false, "error": "message"}`. Successful writes usually return `{"success": true, ...}`.

Framework-level responses (`sajha/app.py`, `sajha/security.py`):

| Status | When | Body |
|---|---|---|
| 401 | `user`/`studio`/`admin` route without a valid credential, from an API caller: a path starting with `/api/`, `/mcp`, `/a2a`, `/admin/studio/` or `/oauth/`, any method other than GET/HEAD, or an `Accept` that asks for JSON and not HTML (`_wants_json` in `sajha/app.py`) | `{"error": "Authentication required"}` with `WWW-Authenticate` |
| 302 | Same, from a browser page navigation (any other GET) | Redirect to `/` |
| 403 | `admin` route called by a non-admin, or `studio` route called by someone without Studio access | `{"error": "..."}` for an API caller (as above); otherwise an HTML error page |
| 404 | No such route | HTML error page. Route handlers' own 404s (unknown tool, user, prompt...) are JSON. |
| 400 | `Host` header not in `security.allowed_hosts` (when set) | `{"error": "Invalid host header"}` |
| 403 | A `POST`/`PUT`/`PATCH`/`DELETE` with the `sajha_token` cookie from another site's `Origin` (or `Referer`) ([Security Model](../security/Security%20Model.md#cross-site-requests-csrf)) | `{"error": "cross-site request refused", "detail": "..."}` |
| 413 | Request body over `server.max_request_bytes` (default 10 MB), by `Content-Length` or while a streamed body is read | `{"error": "Request body too large. Maximum: <n> bytes"}` (`{"detail": ...}` when the limit is passed while the route reads the body) |
| 422 | Query/path parameter of the wrong type (e.g. `days=abc`) | FastAPI's `{"detail": [...]}` |
| 429 | Sign-in throttle (per address) on `POST /api/auth/login`; other rate limits ([Security Model](../security/Security%20Model.md#rate-limiting-and-lockout)) | `{"error": "..."}` |
| 500 | Unhandled exception | HTML error page |

**MCP endpoints.** JSON-RPC 2.0 error objects: `{"jsonrpc": "2.0", "id": ..., "error": {"code": ..., "message": ...}}`. HTTP statuses used by the transport: 400 (parse error `-32700`, invalid request or batch `-32600`, missing `Mcp-Session-Id` on DELETE, unsupported `MCP-Protocol-Version`), 403 (disallowed `Origin`, `-32000`), 404 (unknown session, `-32001`), 405 (GET/DELETE where no stream or session exists). The 2026-07-28 path adds `-32020` (header/body mismatch) and `-32022` (unsupported protocol version). Authorization failures are OAuth challenges, not JSON-RPC errors: `{"error": "invalid_token" | "insufficient_scope" | "unauthorized", "error_description": "..."}` with a `WWW-Authenticate: Bearer resource_metadata="...", scope="..."` header.

**OAuth endpoints.** RFC 6749 style `{"error": "...", "error_description": "..."}` with `Cache-Control: no-store`; `{"error": "not_found"}` with 404 when OAuth is off. Authorization errors that cannot safely redirect (unknown client, redirect URI mismatch) render an HTML error page.

See also: [Security Model](../security/Security%20Model.md), [Configuration Reference](../getting-started/Configuration%20Reference.md), [Client SDK Guide](../clients/Client%20SDK%20Guide.md).

---

Copyright © 2025–2030, Ashutosh Sinha. All rights reserved.
