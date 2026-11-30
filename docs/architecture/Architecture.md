# SAJHA MCP Server — Architecture

How the server is built inside: the process, the request paths, the main components
and where their code lives. It describes structure, not usage. Usage belongs to the
guides named in [How SAJHA Fits Together](../getting-started/How%20SAJHA%20Fits%20Together.md),
protocol behaviour to the [MCP Protocol Guide](../protocol/MCP%20Protocol%20Guide.md),
and every configuration key to the [Configuration Reference](../getting-started/Configuration%20Reference.md).

---

## 1. Shape of the system

SAJHA is one FastAPI (ASGI) application served by Uvicorn, started by
`run_sajha_web.py` (`--config`, `--host`, `--port`, `--reload`, `--workers`,
`--log-level`, and `--stdio`, which serves MCP on stdin/stdout instead of HTTP; see
section 11). Everything a client can reach over HTTP comes through one of five doors:

```
 MCP clients ──► /mcp, /api/mcp (Streamable HTTP, both eras)
                 /mcp/sse + /mcp/message (legacy HTTP+SSE) · /mcp/ws (WebSocket)
 OAuth clients ─► /.well-known/oauth-* · /oauth/*      (only when mcp.auth.mode ≠ off)
 Programs ─────► /api/...  REST (JWT or API key) · /api/ai/ask · /a2a, /.well-known/agent.json
                 /v1/chat/completions, /v1/embeddings, /v1/models (only with ai.openai_api.enabled)
                 /metrics, /health, /ready
 SAJHA Net ────► /sajhanet/v1/* (signed, peer to peer; only with sajhanet.enabled)
 People ───────► HTML pages (Jinja2, cookie session or single sign-on at /auth/sso/*):
                 landing, dashboard, tools, prompts, Studio, Ask SAJHA, Python Playground,
                 SAJHA Net, admin, monitoring, help, /glossary, /comparison (section 10)
                                   │
   middleware, outermost first: observability → cross-site request check → no CORS on
   /sajhanet/ → allowed hosts → request-size limit → security headers → CORS
   (sajha/observability/middleware.py, sajha/security.py, sajha/net/integration/asgi.py;
   added in sajha/app.py)
                                   │
                    route modules: sajha/routes/*_routes.py
                                   │
   ┌───────────────────────────────┼───────────────────────────────────────────┐
   │ MCPHandler + MCPModern        │ ToolsRegistry ◄── tool JSON configs       │
   │ (sajha/core/mcp_*.py)         │   + composites (DB), federated tools,     │
   │ sessions · MRTR · tasks ·     │   Studio tools (sandboxed stand-ins)      │
   │ apps · change bus             │ PromptsRegistry ◄── prompt configs        │
   │                               │ connectors · workflows · plugins ·        │
   │                               │ tool versions · policy engine             │
   │ IntelligenceService → LLMFactory → GovernedModel → providers (sajha/ai/)  │
   └───────────────┬───────────────┴───────────────┬───────────────────────────┘
                   │ execution: cache → circuit breaker → tool.execute() → metrics, usage
                   │ (user code runs out of process, in the sajha/sandbox/ runner)
                   ▼                               ▼
   storage backend (local | s3 | azure | gcs)   database (SQLite | PostgreSQL)
   configs, prompts, Studio output, guides,     users, roles, keys, audit, LLM config,
   federation store                             usage ledger, ...
                                   │
              state store (memory | redis | database): sessions, tasks, OAuth, counters
```

The default is one process. Cross-request state (MCP sessions, MCP tasks, OAuth codes
and refresh tokens, rate limits, change notifications) goes through the state store,
which is process memory by default and Redis or the database when several workers run;
see section 9 and [Scaling and State](Scaling%20and%20State.md).

---

## 2. Startup

`SajhaMCPServerWebApp` in `sajha/app.py` builds the app: middleware, static files at
`/static`, every router in `sajha/routes/`, error handlers. Its lifespan then runs, in
order:

1. **Database.** `sajha/db/engine.py::init_db` connects to the database (`db.type`). On
   SQLite it runs `db/scripts/sqlite/schema.sql`; on PostgreSQL it runs no DDL and checks
   that every table and column the code uses exists, refusing to start while one is
   missing (`db.schema_check`; [Database Setup](../getting-started/Database%20Setup.md)).
2. **State store.** `sajha/core/state/` builds the store named by `state.backend`; a
   shared store that does not answer stops start-up
   ([Scaling and State](Scaling%20and%20State.md)).
3. **Configuration and storage.** `PropertiesConfigurator` loads
   `config/application.yml` (so tool configs can use `${...}` placeholders), and
   `init_storage()` selects the storage backend. The policy files are then loaded and
   this process's audit hash chain and SIEM sinks opened
   ([Policy and Audit](Policy%20and%20Audit.md)).
4. **Registries.** `ToolsRegistry` loads every tool config; `PromptsRegistry` loads
   prompts. On a cloud backend an `S3SyncManager` polls the bucket and reloads them;
   locally the registries' own pollers do.
5. **Handlers.** `MCPHandler` is created over the registries with `SessionToolAccess`
   (per-caller tool access); the hot-reload manager (`sajha/core/hot_reload_manager.py`)
   starts.
6. **Optional subsystems**, in this order, each failing soft (logged, server still
   starts): federation (upstream tools registered before anything indexes the catalog;
   waits at most `federation.startup_wait_seconds`), data connectors' generated tools (no
   database is opened), composite tools from the database, workflows (scheduler,
   triggers, run recovery), observability (metrics, OpenTelemetry, the usage ledger,
   alert rules), plugins, the LLM gateway, the tool-search index, the
   intelligence service (with the optional `sajha_ask` MCP tool), the document index
   behind `sajha_search_docs`, the tool-quality health probes, the system-notice watcher,
   the credential-file jobs (`config/users.json` applied, `config/apikeys_db.json`
   written; `sajha/auth/credential_jobs.py`), snapshots, the conversation purge and,
   last, SAJHA Net membership of each configured net (`sajha/net/integration/`).
7. **Template globals** (version, theme, navigation, help) are registered.

On shutdown, in order: the conversation purge stops, SAJHA Net leaves its nets, the
credential-file jobs, snapshots and workflows stop, this process's audit chain is closed
with a signed anchor and the SIEM sinks drained, the probes and the notice watcher stop,
observability flushes the usage ledger and stops its threads, federation and the data
connectors close their connections, the change bus is closed (ending listen streams
cleanly), the state store stops its heartbeat and pub/sub threads, and the reload
manager and registry pollers stop.

---

## 3. Configuration

One YAML file, `config/application.yml`, with `${ENV:default}` substitution, flattened
to dotted keys. `sajha/core/config.py::_get(key)` resolves a key as: environment
variable `SAJHA_<KEY_WITH_UNDERSCORES>` → YAML → code default. `--config` or
`SAJHA_CONFIG_FILE` choose another file; a `.env` file is loaded if present. The
version shown everywhere is `app.version`. Details:
[Configuration Reference](../getting-started/Configuration%20Reference.md).

---

## 4. The MCP layer

| Module | Responsibility |
|---|---|
| `sajha/routes/mcp_routes.py` | HTTP endpoints; Origin check; authorization; era detection; session lookup; SSE responses |
| `sajha/core/mcp_handler.py` (`MCPHandler`) | The shared method implementations: tools, prompts, resources, completion, logging; the legacy (handshake) JSON-RPC dispatcher |
| `sajha/core/mcp_2025_11_25.py` | Version negotiation, `MCPError`, Origin validation, icon building, the legacy task/elicitation/sampling managers, SSE event tracking |
| `sajha/core/mcp_sessions.py` | `Mcp-Session-Id` sessions (in the state store) and server→client request correlation |
| `sajha/core/mcp_modern.py` | The 2026-07-28 envelope: `_meta` validation, header ladder, `server/discover`, `resultType`, caching hints, streamed `tools/call`, `subscriptions/listen`, `x-mcp-header` validation |
| `sajha/core/mcp_tool_context.py` | Per-call context a tool uses to report progress and logs and to see cancellation |
| `sajha/core/mcp_mrtr.py` | Multi Round-Trip Requests: `InputRequired`, HMAC-signed `requestState` |
| `sajha/core/state/` | The state store (`state.backend`: memory, Redis, database): key/value with TTLs, atomic updates and counters, sliding windows, pub/sub; worker heartbeats |
| `sajha/core/mcp_tasks.py` | The tasks extension store (`TaskStore`): per user, records in the task record store, TTL and cap, orphan detection |
| `sajha/core/mcp_apps.py`, `mcp_app_views/` | MCP Apps: `ui://` views and `_meta.ui` validation |
| `sajha/core/change_bus.py` | Thread-safe, coalescing fan-out of list-changed and resource-updated events |
| `sajha/core/mcp_conformance_fixtures.py` | Conformance-suite fixtures, off by default |
| `sajha/routes/ws_routes.py` | The WebSocket transport `/mcp/ws` |
| `sajha/auth/oauth/` | OAuth 2.1: settings, resource server (token validation, challenges), built-in authorization server, clients (CIMD, static, DCR), signing keys |
| `sajha/routes/oauth_routes.py` | Discovery documents and `/oauth/*` endpoints |

**Dual era.** A POST is classified once (`mcp_modern.is_modern_request`). The modern
path owns the envelope and delegates the method itself to `MCPHandler`, so tools,
prompts and resources have one implementation. The modern path holds no session
state: everything it needs between rounds travels in the signed `requestState`.

**Change bus.** The registries publish on register, unregister, enable, disable and
reload; the bus delivers to `subscriptions/listen` streams, the legacy SSE stream and
WebSocket sessions. While an event is queued for a subscriber, identical events are
dropped, so a bulk reload is one notification.

**Authorization.** `authorize_mcp` runs before era detection on every MCP endpoint.
In mode `off` it only resolves SAJHA credentials (API key, JWT, cookie) if present, and
answers 401 when a sent `Authorization` or `X-API-Key` does not authenticate; in
`optional` / `required` it also validates OAuth bearer tokens and produces the 401/403
challenges. The resolved caller travels in the MCP session dict, and `MCPHandler`'s
`SessionToolAccess` (`sajha/auth/access.py`) filters `tools/list` and checks `tools/call`
on every transport. See the [OAuth Guide](../protocol/OAuth%20Guide.md) and the
[Security Model](../security/Security%20Model.md#tool-access).

---

## 5. Tools

- **Definition.** Each tool is a JSON file in `config/tools/` or one of its tool folders
  (through the storage backend; see "Tool config files and folders" below): `name`, `implementation` (a Python class path), `description`,
  `inputSchema`, optional `outputSchema`, `title`, `annotations`, `icons`,
  `execution.taskSupport`, `_meta.ui`, `cache_ttl`, `enabled`, `version`.
- **Implementation.** Classes derive from `BaseMCPTool` (`sajha/tools/base_mcp_tool.py`);
  provider implementations live in `sajha/tools/impl/`.
- **Registry.** `ToolsRegistry` (`sajha/tools/tools_registry.py`) loads, enables and
  disables tools, polls for config changes, notifies reload listeners and publishes to
  the change bus.
- **Execution path** (`execute_with_tracking`, shared by MCP, REST, async execution, A2A,
  Ask SAJHA and federated calls; composite steps call `execute()` through
  `sajha/core/composition.py`): enabled check → argument validation → output cache (`sajha/core/cache.py`,
  per-tool `cache_ttl`) → per-provider circuit breaker (`sajha/core/circuit_breaker.py`)
  → `execute()` in a worker thread → metrics, usage ledger, trace span and
  recent-execution history ([Observability](Observability.md)).
- **Around it:** tool versions with canary routing and rollback (`sajha/quality/versions.py`, called first
  in `execute_with_tracking`; [Tool Quality](Tool%20Quality.md)), plugins (`plugins.py`),
  provider health (`tool_health.py`), webhooks
  (`webhooks.py`), async background execution with webhook/Kafka/file delivery
  (`async_executor.py`), and the sandboxed shell tools (`shell_executor.py`, disabled
  by default).
- **User code** (Studio Python code and script tools, the shell) runs outside the
  process through `sajha/sandbox/`: the registry loads such tools as sandboxed stand-ins
  that never import their code. See [Sandbox](Sandbox.md).
- **Federated tools** are `FederatedTool` instances (`sajha/federation/tool.py`) that
  `FederationManager` registers as `<prefix>__<name>` and routes to an upstream MCP server
  on its own background event loop. See [Federation](Federation.md). `__` in a tool name is
  reserved for such namespaced tools; the registry refuses any other tool that uses it
  (`sajha/tools/naming.py`).
- **Remote tools.** With SAJHA Net on, the tools other members of a net offer are proxy tools
  in the same registry, under qualified names (`<net>__<instance>__<tool>`) and bare aliases,
  forwarded as signed calls to their host ([SAJHA Net](SAJHA%20Net.md)).

### Tool config files and folders

A tool config is `<tools dir>/<name>.json` (the root) or `<tools dir>/<folder>/<name>.json` (a
**tool folder**), exactly one level deep. `config.tools.dir` (env `SAJHA_CONFIG_TOOLS_DIR`, a path relative
to the storage base) sets the tools directory, `config/tools` unless changed; every reader and writer (the
registry, the creators, Ask SAJHA's config, tool groups, the console) gets it from
`sajha/tools/tool_files.py` (`default_prefix`). The shipped tools are
filed one folder per provider; list them with `python -m sajha.tools folders`.

- **Folders organise; they never rename.** A tool's name is the `name` in its config (the file stem
  when it has none), wherever the file is. The `__` rule for namespaced tools is unchanged.
- **One place per name.** A tool name may exist in one file only, root or any folder. If two files
  carry the same name, the registry loads **neither**, logs an error on every load and reload, and
  raises the critical notice `tools.duplicate:<name>` naming both files ([System
  Notices](System%20Notices.md)). The tool is absent from `tools/list`, calls and SAJHA Net until one
  file is removed; it then loads on the next check and the notice clears. So a tool is **moved, never
  copied**: `git mv`, `mv`, or `python -m sajha.tools move` ([Command
  Line](../clients/Command%20Line.md#6-tool-folders)). Creators and the move command
  refuse a name that exists anywhere.
- **Deeper files are ignored.** `config/tools/<a>/<b>/<name>.json` is never loaded; the warning notice
  `tools.too_deep` names every such file.
- **Folder names** (and so domain names): letters, digits and `_` only, with at least one letter
  (`fred`, `bank_of_canada`, `Fx_2`). A folder named otherwise (`market-data`, `2024`, `café`) is
  ignored with everything in it, its `domain.txt` included, and the warning notice
  `tools.bad_folder` names it. Creators and the move command also refuse more than 32 characters,
  `__` and the name of a tool.
- **One authority.** `sajha/tools/tool_files.py` maps names to files (`ToolFileIndex`, built from the
  storage backend's recursive listing). Everything that turns a tool name into a path asks it: the
  registry's save, enable, disable and reload; Studio ownership; the creators; API Import; data
  connectors. An edit writes the tool back to its current file (it never moves a tool); a new tool
  goes to the folder its writer names, else the root. Plugin tool folders (`config/plugins/<p>/tools`)
  are unchanged.
- **Where new tools go.** The Studio creators and Import JSON have an optional Folder field. It starts at
  **Unfiled** (the root); its list offers Unfiled and the existing folders, and a new valid name creates
  that folder when the tool is written (the storage backend makes parents; an object store has none to
  make). On the server `Unfiled` (any case) and empty both mean the root, so `unfiled` cannot name a
  folder. Import JSON offers the config's optional `"folder"` key, else its `metadata.category`; the LLM tool
  creator defaults to `llm` and API Import to the import's prefix when the field is left empty; Describe a tool files a tool under its category when that is a valid
  folder name; API Import uses the import's prefix ([API Import](API%20Import.md)); a data connection
  uses its id ([Data Connectors](Data%20Connectors.md)); a report definition's `report_<name>` tool goes
  to `reports` ([Reports](Reports.md)).
- **Changes on disk.** With the local backend the registry polls the directory and its folders every
  5 s, and every hot-reload check (`hot_reload.interval_seconds`) runs the same scan: a new file or
  folder registers its tools, a changed file reloads its tool, a deleted file or removed folder
  unregisters its tools, and removing one file of a duplicate pair loads the other. On an object store
  the sync manager reloads when an object under the directory is added, changed or deleted ([Storage
  Guide](../getting-started/Storage%20Guide.md)). Studio writes apply at once.
- **Retry of failed tools.** A tool that failed to load (a missing environment variable, API key,
  package or upstream) is tried again without a change to its file: `tools.retry_failed_seconds`
  after the failure (default 300, the rhythm of the hot-reload check), then twice as long each time, at most 30 minutes; `0` turns it off.
  It is logged when retrying starts, when the error changes and when the tool loads; a load publishes
  the catalog change. A duplicate name or a deleted file is not retried. Every worker process retries
  its own registry (each process holds its own catalog), so there is no cross-worker claim.
- **Optional dependencies (`requires`).** A tool config may declare `"requires": ["<module>", ...]`,
  the Python modules its implementation needs beyond SAJHA's own requirements. Before loading such a
  tool the registry checks that each module is importable (without importing it). If one is missing
  the tool is **skipped**: not loaded, not a failed tool (absent from `tool_errors` and the failed-tool
  retry), absent from `tools/list`; `ToolsRegistry.get_skipped_tools()` lists the skipped tools. One
  info notice `tools.requires:<module>` per missing module counts the tools waiting for it ("qlrisk is
  not installed: N qlrisk tools are skipped") and names them. The retry loop re-checks skipped tools
  every `tools.retry_failed_seconds`, so installing the module loads them without a restart and clears
  the notice; with `0` the check happens on reload only. The qlrisk tools use it
  ([QLRisk Tool Reference Guide](../tools/qlrisk/QLRisk%20Tool%20Reference%20Guide.md)).

### Domain descriptions

A **domain description** tells a model what a tool folder as a whole is for, once, instead of
repeating it in every tool's description: the source, the key it needs, units and codes, how to
cite it. The code is `sajha/tools/domain_text.py`.

- **The file.** An optional `<tools dir>/<folder>/domain.txt`, holding plain UTF-8 text with no
  markup. It is read through the storage backend like the configs beside it. The shipped folders
  that have one are the ones with a `domain.txt` under `config/tools/`.
- **Size.** At most `tools.domain_description_max_chars` (default 600) characters after trimming. A
  longer file is **refused, not truncated**, because a cut sentence can change its meaning. A
  refused file (too long, or not UTF-8) raises the warning notice
  `tools.domain_description:<folder>`, and the folder's tools are served without it until the file
  is fixed; the notice clears then.
- **Root.** A `domain.txt` at the root of the tools directory is ignored, with the info notice
  `tools.domain_description_root`. Unfiled tools have no domain to describe. A file nested deeper
  than one folder is ignored.
- **Where it appears.** A tool's `served_description` is its own description, a blank line, then
  the domain description (`BaseMCPTool.to_mcp_format` serves it). So it reaches every surface that
  lists tools: `tools/list` in both eras, `/api/tools/list` and `/api/tools/{name}/schema`, the
  Tools and execute pages, Ask SAJHA's tool definitions and its tool search index (vector and
  lexical), the OpenAI-compatible endpoint's model list, and SAJHA Net catalogs.
- **Never written into a tool's JSON.** The registry's configs (`tool_configs`), a tool's
  `description` and every editor keep the tool's own description; saving a configuration or the
  enabled flag writes only that. The tool's configuration page shows the domain text beside the
  description, read-only. Generated tools filed in the folder (data connectors, API Import) get it
  too.
- **Shown in MCP Studio.** Every creator's Folder field shows the chosen folder's domain text below
  it, marked "Domain description" with the file it comes from, since SAJHA adds it to the new tool's
  description once deployed. Each creator's preview response carries `domain` (`folder`,
  `domain_description`, `served_description`: the description as SAJHA will serve it), and an LLM
  tool's detail in Studio (`GET /api/studio/llm/tools/{name}`) carries the same for the loaded tool
  (`studio_view` in `sajha/tools/domain_text.py`).
- **Not for every tool.** Proxied MCP server tools and remote SAJHA Net tools have no tool folder
  here, so they get no domain description. A remote host composes the description itself before
  publishing.
- **Hot reload.** The registry's file monitor rescans the `domain.txt` files with the configs;
  adding, changing or removing one changes the served description of every tool in the folder, and
  the registry publishes the catalog change (`list_changed`) and re-indexes Ask SAJHA's search, as it
  does when a tool file changes. On an object store, a change reloads the tools as any change does.
  SAJHA Net's contract hash covers schemas and annotations, not descriptions (`contract_of` in
  `sajha/net/catalog.py`), so a description change does not quarantine a tool.
- **The SAJHA Net 1024-character limit.** A member's catalog flags and cuts descriptions longer
  than `limits.max_description_chars` (1024 by default; `sajha/net/catalog.py`). When a tool's own
  description plus its domain description would be longer than this server's
  `sajhanet.limits.max_description_chars`, the exported description **leaves the domain text out
  entirely**, so the tool's own words are never cut. Lint reports every such tool
  (`description-length`, [Tool Quality §12.6](Tool%20Quality.md#126-lint-additions)).
- **Shown on the Domains page.** Each folder's card shows its description: the first sentence is
  always visible and the rest expands. A folder with no file shows only its label.

## 6. Composition

Composite tools chain registered tools into one tool. They are defined in the
database (`composite_tools`, `composite_tool_steps`), built by `CompositeToolEngine`
(`sajha/tools/composite_tool.py`) at startup and on save, and registered like any
other tool, so a saved composite is callable over MCP at once (and re-registered after a
registry reload). Each step's result is a `StepResult` envelope; `ParamLens` projects
parameters between steps; `EntropyGuard` tracks cumulative confidence
(`sajha/core/composition.py`). Design and theory:
[Composition Framework](Composition%20Framework.md).

## 7. Prompts, Studio, AI, Playground

- **Prompts.** `PromptsRegistry` (`sajha/core/prompts_registry.py`) loads prompt
  configs, serves `prompts/list` / `prompts/get`, and publishes changes to the bus.
  Guide: [Prompts Management Guide](../tools/prompts/Prompts%20Management%20Guide.md).
- **MCP Studio.** Generators in `sajha/studio/` turn a description (Python function,
  REST call, SQL query, script, Power BI, DAX, LiveLink, SharePoint, OLAP) into a tool
  config, written through the storage backend, and an implementation module, written
  locally; the registry then hot-loads the config. `sajha/routes/studio_routes.py` serves
  the pages (`/studio/*`) and the actions their forms post to
  (`/admin/studio/*`: analyze, preview, deploy, delete), all behind `require_studio`
  (an admin, or a role with the `studio` permission such as `developer`). Guide:
  [MCP Studio User Guide](../studio/MCP%20Studio%20User%20Guide.md). Two Studio pages
  build tools differently: Import an API (`sajha/api_import/`) turns an OpenAPI, Swagger
  or GraphQL description into configs run by one generic executor
  ([API Import](API%20Import.md)), and Describe a tool (`sajha/studio/describe.py`) has a
  model propose a tool that is checked, tested and deployed only on approval
  ([Tool Generation](Tool%20Generation.md)).
- **Governed data access.** Data connectors (`sajha/connectors/`) generate read-only tools
  over databases, warehouses and vector stores ([Data Connectors](Data%20Connectors.md));
  connected accounts (`sajha/accounts/`) let a tool act as its caller at another service
  ([Connected Accounts](Connected%20Accounts.md)).
- **Streaming tools.** `sajha/streams/` offers realtime feeds (SAJHA's own events, polled tools,
  Kafka topics through a `kafka` data connection) as ordinary tool configs with a `stream` block:
  a bounded event log per topic in the state store, signed cursors, digests, a state view and
  watches, off by default behind `streams.*` ([Streaming Tools](Streaming%20Tools.md)).
- **Workflows and quality.** `sajha/workflows/` runs DAGs of tool, composite and ask steps
  on schedules and triggers ([Workflows](Workflows.md)); `sajha/quality/` holds the test
  harness, linter, probes, evals and tool versions ([Tool Quality](Tool%20Quality.md)).
- **AI.** `sajha/ai/llm/` is the one LLM package and its boundary: the public API
  (`sajha.ai.llm`: the canonical OpenAI-style types, the abstract `LLMProvider` and
  `LLMModel`, `llm_factory()`, the errors), the provider SPI (`spi.py`), one module per
  provider in `providers/`, and the factory (`factory.py`, `LLMFactory`) whose
  `model(alias)` returns a `GovernedModel` proxy (`governed.py`) that resolves aliases to
  models with policy, budgets, retries, fallback, caching, audit and tracing. Nothing outside
  the package imports a vendor SDK or a private module of it (`tests/test_llm_boundary.py`);
  `sajha/ai/intelligence.py` (`IntelligenceService`) is the ask loop behind
  `POST /api/ai/ask`, the Ask SAJHA page (`/ask`) and the optional `sajha_ask` MCP tool,
  with pluggable planners (planner files in `config/planners/` run by `sajha/ai/planners_engine/`,
  and the Python `Planner` protocol in `sajha/ai/planners.py`), per-user conversation memory
  (`sajha/ai/memory.py`) and the document index behind `sajha_search_docs`
  (`sajha/ai/rag/`). LLM tools (`sajha/ai/llm_tools/`) are tools whose work a model does,
  configured like any tool and run as the caller ([LLM Tools](LLM%20Tools.md)); with
  `ai.openai_api.enabled`, `sajha/ai/openai_api.py` and `sajha/routes/openai_routes.py`
  serve the gateway's aliases as an OpenAI-compatible endpoint (`/v1/chat/completions`).
  `sajha/ai/tool_resolver.py` answers natural-language tool searches: a lexical BM25 index
  by default (`sajha/ai/lexical.py`), optionally an embedding index
  (`sajha/ai/embedders.py`), re-synced in the background whenever tools reload. Design:
  [Intelligence Layer](Intelligence%20Layer.md); extension points:
  [Extending the Intelligence Layer](Extending%20the%20Intelligence%20Layer.md).
- **Python Playground.** `/playground` (`sajha/routes/playground_routes.py`) serves a
  Pyodide notebook that runs in the browser; its `sajha` module calls tools through the
  REST API with the user's session, so nothing of the user's code runs on the server.
  Guide: [Python Playground](../getting-started/Python%20Playground.md).

## 8. Persistence

| Store | What lives there | Code |
|---|---|---|
| Database (SQLite default, PostgreSQL) | Users, roles, permissions, API keys, audit log and its hash chain and anchors, prompts metadata, composite tools, tool usage, LLM providers, models and usage, the observability usage ledger (`obs_usage_events`), connected-account tokens, workflows and their runs, quality runs, conversations; every table is in the schema files | `sajha/db/`, `db/scripts/<type>/`, `sajha/observability/usage.py` |
| Storage backend (local, S3, Azure Blob, GCS) | Tool and prompt configs, Studio output, the federation store (upstreams and approvals), the Streams pages' settings overrides and topic records (`streams.records_dir`), guides served at `/help/guides` | `sajha/core/storage.py`; [Storage Guide](../getting-started/Storage%20Guide.md) |
| Local disk (`data/`) | Tool output cache, async results, shell scratch, DuckDB/SQL data files, the OAuth signing key, snapshots, SAJHA Net keys, certificates and saved peers | config keys under `cache`, `async`, `shell`, `data`, `mcp.auth.builtin`, `snapshots`, `sajhanet` |
| Administrators' credential files (`config/`, git-ignored) | `config/users.json` and `config/apikeys.json`, which win over the database; `config/apikeys_db.json`, the database's keys written periodically as a fallback | `sajha/auth/users_file.py`, `sajha/auth/credential_jobs.py`; [Security Model](../security/Security%20Model.md) |
| State store (`state.backend`: memory, Redis or the database) | MCP sessions, MCP task records, OAuth pending consents, codes, refresh tokens and DCR clients, rate-limit windows, LLM budgets, change-bus relay, stream event logs, subscriptions and watches (`memory` and `redis` only) | `sajha/core/state/`; [Scaling and State](Scaling%20and%20State.md) |
| Process memory | Listen streams and other open connections, upstream connections, caches, circuit breakers, metrics | see the inventory in [Scaling and State](Scaling%20and%20State.md#3-inventory-of-process-state) |

Mutable state (the SQLite file, audit log, cache) does not belong on an object store;
keep it on a real filesystem or a managed database.

## 9. Security layers

Credential checks (`sajha/auth/`: `AuthManager`, `AuthContext`, the JWT handler and
password policy, the credential files, console single sign-on with OpenID Connect in
`sajha/auth/sso.py`), per-caller tool access (`sajha/auth/access.py`, shared by REST, MCP, A2A and async), generated server secrets (`sajha/core/server_secrets.py`), OAuth on MCP endpoints, the
Origin allow-list on `/mcp`, security headers and CSP with a per-response script nonce,
the cross-site request check, the allowed-hosts check (`sajha/security.py`), request
size limits, native TLS (`server.tls.*`), rate limiting, the sandbox for user code (`sajha/sandbox/`), the policy
engine on every tool call (`sajha/policy/`) and the audit log (`sajha/core/audit.py`)
with its tamper-evident hash chain (`sajha/audit/`;
[Policy and Audit](Policy%20and%20Audit.md)). The model, the defaults and the deployment checklist are in
the [Security Model](../security/Security%20Model.md).

**Scaling out.** Several workers or hosts need a shared `state.backend` and shared
secrets; what is shared, what stays per process and why is
[Scaling and State](Scaling%20and%20State.md). Container images, the Helm chart
(`charts/sajha`) and the Kustomize manifests (`deployment/k8s/`) are
[Kubernetes Deployment](../getting-started/Kubernetes%20Deployment.md).

## 10. Web UI

Server-rendered Jinja2 templates in `sajha/web/templates/` with Bootstrap and
vendored assets (no CDN), one design-token file
(`sajha/web/static/css/tokens.css`) and four themes: Crimson, Dark, Blue and Green.
`render()` in `sajha/app.py` supplies common context.

The in-app help is data-driven. `sajha/web/help_catalog.py` is the registry of help
topics (rendered at `/help` and `/help/c/{cid}`); `sajha/web/guides.py` finds each guide
under `docs/` by its unique file name and renders it server-side at
`/help/guides/{name}` (`docs/archive/` is never served); `/glossary` is rendered from
`GLOSSARY.md`; `/help/tools` is derived from the tools registry.

**The Tools page** (`/tools`) groups tools by domain: a tool's tool folder; a proxied MCP server's
tools by their prefix; a remote SAJHA Net tool by the folder its host publishes, when it publishes
one (else none). Local tools at the root of the tools directory are under one "Unfiled" chip. The domain
drives the chips, the Group column, the group filter and the sort (`tool_domain` in
`sajha/tools/domains.py`, which also holds the one map of folder names to readable labels; a folder it
does not map is title-cased). `/tools?domain=<name>` (`unfiled` for the root) opens the page with that
domain selected. **Domains** (`/tools/domains`) shows one card per domain with the number of tools the
viewer may see in it (the `tools/list` visibility) and opens the filtered Tools page. The landing page,
`/help/tools` and Ask SAJHA's sky group the catalog the same way (`live_tool_groups` in
`sajha/web/help_catalog.py`); the landing page's "Out of the box" strip has a chip per domain, biggest
first, each going to the filtered Tools page through sign-in. Admin > Tools shows each tool's folder (search `folder:<name>`), a
tool's configuration page shows its file, and `/api/tools/list` adds `folder` to each tool. Every console page ends
with an "About this page" panel from `sajha/web/page_help.py`, whose terms are looked up
in `GLOSSARY.md`. These pages need no login. The old `/docs` URLs redirect to
`/help/guides`. `/comparison` is rendered from `sajha/web/competitive.py`, its only copy.

**Scripts under the CSP.** The console's Content-Security-Policy runs only scripts from this
origin or carrying the response's nonce, and no inline event handlers ([Security
Model](../security/Security%20Model.md#security-headers-and-csp)). So a template writes each inline
script as `<script nonce="{{ csp_nonce() }}">`, and a handler as `data-onclick="fn(this, 'x')"`
(or `data-onchange`, `data-onsubmit`, ...), never `onclick=`; HTML built in script follows the same
rule. `static/js/csp-actions.js` runs those handlers: calls to functions the page declares
globally, with literal, `this` or `event` arguments, and `return false`. `tests/test_csp_handlers.py`
enforces this.

**Small screens.** The rules for phones and tablets are one block, "Mobile", at the end of
`style.css`: below 992px the top menu collapses behind the hamburger and its mega-menu
panels become a scrollable accordion; below 768px controls are at least 40px tall and
inputs use 16px text (so iOS does not zoom); below 576px a table with class
`sajha-stack` shows one card per row. `main.js` puts every other data table in a
horizontal-scroll box (`.sajha-xscroll`), labels `sajha-stack` cells from their column
headings, and on touch screens shows a `title` on tap. To check a change, run
`scripts/check_mobile.py` (Playwright and Chromium) against a running server, preferably
on a scratch database (`SAJHA_DB_PATH`):

```
python scripts/check_mobile.py --base http://127.0.0.1:3002 --password '<admin password>' \
    --shots /tmp/sajha-mobile --warnings
```

It opens each page in its `ROUTES` list at 375, 390 and 768px wide and fails on a
horizontally scrolling page, on elements outside the viewport, on a phone menu that
does not open, fit and close, and on a CSP violation, an inline event handler, a `data-on*`
handler that would not run or a script error. It warns about tap targets under 40px, text under 12px
and tall fixed elements. `tests/test_mobile_layout.py` checks that its routes still
render and that every page has a viewport meta; it runs the browser check only when
`SAJHA_CHECK_BASE` names a running server.

**Flows and accessibility.** `scripts/check_console.py` drives the console end to end in
Chromium: sign in, Ask SAJHA answers an example question, the LLM tool creator builds, tries,
deploys and deletes a tool, the planner editor dry-runs a planner, and the Conversations page
lists the conversation. It then scans its `PAGES` (or, with `--all`, every route of
`check_mobile.py`) for accessibility: with axe-core (`--axe <axe.min.js>` or `SAJHA_AXE_JS`) the
WCAG 2.x A and AA rules, failing on serious or critical violations; without it, a documented
subset of those rules (`RULES` in the script). Run it against a scratch server, in each theme
with `--theme`:

```
python scripts/check_console.py --base http://127.0.0.1:3087 --axe /path/to/axe.min.js --theme dark
```

`tests/test_console_checks.py` checks that its pages render and runs it only when
`SAJHA_CHECK_BASE` names a running server (the flows on `PAGES`, and the accessibility scan on
every route in the theme `SAJHA_CHECK_THEME`).

**Accessibility rules for console markup.** The `--all` scan passes with no failures in every
theme, and these rules keep it that way:

- Every input, select and textarea has a name: a `<label for>` naming its id, or an `aria-label`
  where there is no visible label (a filter, a rows-per-page select, a control in a row a script
  builds). A placeholder is not a label.
- An icon-only button or link carries `aria-label` and `title` (the same words), and its icon
  `aria-hidden="true"`. A toggle (show password, show API key) updates its name and
  `aria-pressed` when it flips.
- A clickable `div`, `span` or chip is a custom control: `role="button"` and `tabindex="0"`;
  `static/js/csp-actions.js` makes Enter and Space act on it as on a button, and on a sortable
  `<th tabindex="0">`. Focus is always visible (`:focus-visible` outlines in `static/css/style.css`).
- A region a script rewrites with a result or a status carries `role="status"` and
  `aria-live="polite"` (an error that must interrupt: `role="alert"`).
- Strings in these attributes are wrapped with `_()` (templates) or `_t()` (page scripts), as
  every visible string is. The vendor JSON editor's own controls are named by
  `sajhaLabelJsonEditor()` in `static/js/main.js`.

The browser scan sees only what a page shows when it loads; the static half of
`tests/test_console_checks.py` reads every template and page script, so it also catches rows,
dialogs and panels built later: an unnamed control, a nameless icon-only button or link, or a
click handler on an element the keyboard cannot reach fails the suite.

**Languages.** The console has a translation framework and ships in English only (no other
language is shipped, by the owner's decision; Roadmap L14). The console's own words (menus,
buttons, headings, messages and each page's "About this page" line) are gettext messages: a
template wraps each string in `{{ _('...') }}` (or `{% trans %}...{% endtrans %}` around a sentence
with markup or values) through Jinja's `jinja2.ext.i18n`, installed on the shared template engine by
`sajha/web/i18n.py`; the "what" line of each `PAGE_HELP` entry goes through gettext where
`page_help()` renders it; help-catalog card titles and summaries are shown with `tr()`; page
scripts (`sajha/web/static/js/` and the templates' inline scripts) write their strings with
`_t('...')` and `_nt(singular, plural, n)` from `static/js/i18n.js`, which `base.html` and the
landing page load. In English every one of these returns the English text, with `%(name)s` values
filled in.

What exists on disk is the message template, `sajha/web/locale/sajha.pot`, kept current with the
wrapped strings; there is no catalog under `sajha/web/locale/<lang>/`, so every request resolves
to English and `<html lang>` is `en`. There is no language picker. If a compiled catalog were
added (`sajha/web/locale/<lang>/LC_MESSAGES/sajha.mo`, read with the stdlib `gettext`; checked
for a change every few seconds, no restart needed), a request's language would be the browser's
`Accept-Language` (exact tag, then its primary subtag), then `console.default_language` (default
`en`; [Configuration Reference](../getting-started/Configuration%20Reference.md#console)), among
the languages with a compiled catalog; page scripts would get `static/i18n/<lang>.js`
(`window.SAJHA_I18N`). A string with no translation shows English. These would stay English in
any language: the glossary (terms and definitions, including the tiles of "About this page"), the
guides, tool names and descriptions, data, and API and MCP responses.

`tests/test_console_languages.py` checks that `sajha.pot` is current, that no catalog ships, that
wrapped strings render in English, that a language with no catalog falls back to English, that
there is no picker route, that a temporary fake catalog would be picked up and translate a
template, and that the templates in its `TRANSLATED_TEMPLATES` list (the shared chrome:
navigation, user menu, footer, page help, error page; sign-in, change password, dashboard, Tools,
Domains, Help, Guides and Glossary) carry no unwrapped English.

*Translating the console* (adding a language). With Babel installed (a development tool; the
server does not need it):

```
python scripts/i18n.py extract      # templates, page scripts, PAGE_HELP, help catalog, N_() -> sajha/web/locale/sajha.pot
python scripts/i18n.py init de      # a new language: sajha/web/locale/de/LC_MESSAGES/sajha.po
python scripts/i18n.py update       # merge new strings into every .po
python scripts/i18n.py compile      # .po -> .mo, and static/i18n/<lang>.js for page scripts
python scripts/i18n.py check        # translated / total per language (--strict fails on gaps)
```

Shipping a language also means updating `tests/test_console_languages.py`
(`test_english_only_ships` asserts that none ships) and this section.

Wrapping a string: put each visible string in `_()`, including `title`, `placeholder` and
`aria-label`; use `ngettext('%(num)d tool', '%(num)d tools', n)` for counts and
`_('Welcome back, %(name)s', name=...)` for values (a literal `%` in `_()` is written `%%`); never
build a sentence from fragments. In a page script, `_t('Saved %(name)s', {name: n})`; the string
must be a quoted literal so `extract` finds it. A string a route passes to a template (an error
title) is shown with `tr(...)` and marked with `N_()` in `ROUTE_MESSAGES` in `sajha/web/i18n.py`
so it is extracted. After wrapping, run `python scripts/i18n.py extract` (the test fails until
`sajha.pot` is current); a fully wrapped template can be added to `TRANSLATED_TEMPLATES`.

**The pages, by menu.** The top menu is defined once, as data, in
`sajha/web/templates/common/_nav.html`; each entry links one page. This is that menu:

| Menu | Pages (path) |
|---|---|
| **Tools** | Dashboard (`/dashboard`), All tools (`/tools`), Domains (`/tools/domains`), Python Playground (`/playground`, when enabled), Workflows (`/workflows`), Reports (`/reports/library`, the report library), Usage (`/reports`, the usage dashboard); Tool metrics (`/monitoring/tools`), Usage & cost (`/monitoring/usage`), User activity (`/monitoring/users`, administrators) |
| **AI** | Ask SAJHA (`/ask`), Conversations (`/conversations`), LLM (`/ai/settings`), Prompts (`/prompts`) |
| **SAJHA Net** | Instances (`/net/instances`), Your net access (`/net/access`); for administrators Net overview (`/admin/sajhanet/overview`), Remote tools (`/admin/sajhanet/tools`), SAJHA Net admin (`/admin/sajhanet`); Govern: Conflicts and reviews (`/admin/sajhanet/reviews`), Users across the net (`/admin/sajhanet/users`), Access and blocks (`/admin/sajhanet/blocks`), Key directory (`/admin/sajhanet/keys`), Change history (`/admin/sajhanet/changes`); Operate: Live activity (`/admin/sajhanet/activity`), Certificates (`/admin/sajhanet/certificates`), Sponsored servers (`/admin/sajhanet/sponsored`), Snapshots (`/admin/sajhanet/snapshots`), Net settings (`/admin/sajhanet/settings`) |
| **MCP Studio** | Studio home with the Python code creator (`/studio/`), Describe a tool (`/studio/describe`), REST (`/studio/rest`), Import an API (`/studio/api-import`), DB query (`/studio/dbquery`), Script (`/studio/script`); Power BI (`/studio/powerbi`), Power BI DAX (`/studio/powerbidax`), LiveLink (`/studio/livelink`), SharePoint (`/studio/sharepoint`), OLAP (`/studio/olap`); LLM tool (`/studio/llm`), Planner editor (`/studio/planners`, administrators); Composite builder (`/composite/builder`), Workflows |
| **Admin** (administrators) | Tools (`/admin/tools`), Users (`/admin/users`, with the users file at `/admin/users/file`), Prompts (`/admin/prompts`), API keys (`/admin/apikeys`, with the keys file at `/admin/apikeys/file`), Proxied MCP servers (`/admin/federation`), SAJHA Net (`/admin/sajhanet`), Connected accounts (`/admin/connections`), Server connections (`/admin/server-connections`), Data connectors (`/admin/connectors`), Plugin catalog (`/admin/plugins/catalog`); Policies (`/admin/policies`), Approvals (`/admin/approvals`), Audit (`/admin/audit`); System monitor (`/admin/system-monitor`), Async tasks (`/admin/async-tasks`), Streams (`/admin/streams`, with Topics, Subscriptions, Watches and Settings beneath it; [Streaming Tools](Streaming%20Tools.md)), Tool health (`/admin/tool-health`), Tool versions (`/admin/tool-versions`), Evals (`/admin/evals`), Planner routing (`/admin/planner-routing`), AI providers & models (`/ai/settings`) |
| **Help** (no sign-in needed) | Help (`/help`), Guides (`/help/guides`), Glossary (`/glossary`), Tool catalog (`/help/tools`), About SAJHA (`/about`), How it compares (`/comparison`) |
| the user menu | Change password (`/account/password`), Connected accounts (`/account/connections`), Server connections (`/account/server-connections`), My API keys (`/account/apikeys`), Log out |

The sign-in page (`/login`) also offers "Sign in with ..." when console single sign-on is on
(`auth.sso.enabled`; [Security Model](../security/Security%20Model.md#console-single-sign-on)).
The system-notice banner and the navbar badge appear on every page
([System Notices](System%20Notices.md)).

**Who sees which page.** The MCP Studio menu and its sub-navigation list only the creators the
caller's Studio permissions open (`studio_creators` in `render()`'s context; the
[MCP Studio User Guide](../studio/MCP%20Studio%20User%20Guide.md#permissions)); the planner editor
(`/studio/planners`) is for administrators. The Conversations page (`/conversations`, under
**AI → Ask**) shows each user only their own conversation memory; administrators also see counts
per scope. The **SAJHA Net** menu shows every signed-in user the Instances page (`/net/instances`) and
the Net access page (`/net/access`: every remote tool, its hosts in resolution order and which of them
the user may call); administrators also get the Net overview (`/admin/sajhanet/overview`: one net's
topology map with a table equivalent, members, admission, notices, conflicts, blocks and recent
forwarded calls), Remote tools (`/admin/sajhanet/tools`) and the SAJHA Net admin page, where the
admission panel (first-use keys, pins or the CA) and runtime seeds are managed, and the management pages
(conflicts and reviews, users across the net, access and blocks, key directory, change history, live
activity, certificates, sponsored servers, snapshots, net settings) plus an instance's Traffic, Users, Keys,
Blocks and History tabs ([SAJHA Net](SAJHA%20Net.md) §17.1). Every change there goes through one dialog
(`static/js/sajhanet_console.js`) that names its effect and blast radius, requires a reason and sends the
page's CSRF token; it lands in the net's change history, with Undo. The map and the
admission panel are drawn by `static/js/sajhanet.js` in plain SVG on the theme tokens. Beside
the wordmark, the navbar badge `Net · <instance name>` names the instance a user is on and links to
Instances ([SAJHA Net](SAJHA%20Net.md) §17). Administrators manage the MCP servers this instance
embeds and proxies calls to on **Proxied MCP servers** (`/admin/federation`): one row per server, from
`federation.upstreams`, `config/mcp_servers.json` or the page itself, with its vendor, internal or
external, prefix, transport, status (including "needs sign-in", which suggests `oauth_user`) and tools, then
each server's discovered items and their approval ([Federation](Federation.md)).

## 11. Clients, the CLI and stdio

`clientsdk/sajhaclient` is a separate package: a zero-dependency core (REST, MCP over
HTTP/SSE/WebSocket, A2A) and, with the `mcp` extra, `SajhaMCPClient` /
`SajhaMCPSyncClient` built on the official MCP SDK. Guide:
[Client SDK Guide](../clients/Client%20SDK%20Guide.md). The package also installs the
`sajha` command (`clientsdk/sajhaclient/cli/`; the `cli` extra brings its dependencies).

The stdio transport is in the server package: `sajha/cli/stdio.py` (started by
`python run_sajha_web.py --stdio` or `sajha serve --stdio`) builds the registries and an
`MCPHandler` without the web app and serves both protocol eras on stdin/stdout, with one
caller per process fixed at start-up (`--user`, `--api-key`, or the anonymous policy).
Guide: [Command Line](../clients/Command%20Line.md).

**SAJHA Net.** The protocol core is `sajha/net/` (names, signatures, gossip membership, the
CA, catalogs, routing, residency, plug-ins), which imports nothing else from SAJHA so it can
be used on its own; `sajha/net/integration/` wires it into the server (the `/sajhanet/v1/`
routes in `sajha/routes/sajhanet_routes.py`, proxy tools in the registry, identity, the
console views). `sajhanet_agent/` puts any MCP server into a net as a participant without
loading the server. Design and what is built: [SAJHA Net](SAJHA%20Net.md); the wire format:
[SAJHA Net Protocol](../protocol/SAJHA%20Net%20Protocol.md); the agent:
[SAJHA Net Agent](../clients/SAJHA%20Net%20Agent.md).

## 12. Tests and CI

`tests/` (pytest with FastAPI's `TestClient`): unit and integration suites, one suite
per protocol area (`test_mcp_2025_11_25.py`, `test_mcp_2026_07_28.py`,
`test_mcp_auth.py`, `test_mcp_apps.py`) and per subsystem (for example
`test_state_store.py`, `test_sandbox.py`, `test_federation.py`, `tests/ai/`; each
subsystem's guide describes its tests). `clientsdk/tests/` tests the client package and `sajhanet_agent/tests/` the SAJHA Net
agent; `tests/net/` holds the SAJHA Net suites, including in-process nets of several
instances. `pytest.ini` sets `testpaths` to those three folders, so a bare `python -m pytest` at the
repository root runs them all; the pre-v3 scripts kept in `archive/legacy_tests/` are not collected.
`.github/workflows/tests.yml` runs `tests`, `clientsdk/tests` and `sajhanet_agent/tests` on every push
and pull request to `develop` and `main`; `.github/workflows/mcp-conformance.yml` runs the
official MCP conformance suite against a live server for both protocol versions.

---

*Copyright © 2025–2030, Ashutosh Sinha. All rights reserved.*
