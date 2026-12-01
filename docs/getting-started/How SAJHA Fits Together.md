# How SAJHA Fits Together

This is the map of SAJHA. It says what each part is for, how the parts connect, and
**which single document owns the details of each one**. It does not repeat those
details: each section ends with an **Authority** line pointing to the document that
does. If this map and an authority ever disagree, the authority is right and this map
is the one to fix.

---

## 1. What SAJHA is

SAJHA (साझा, "shared") is a [Model Context Protocol](https://modelcontextprotocol.io)
server: one governed catalog of tools that every MCP client and agent shares, composed
on demand. The catalog holds the built-in data and utility tools (market data, central
banks, public statistics, filings, search, analytics, calculators), the tools built in
MCP Studio or composed from others, LLM tools whose work a model does, streaming tools
that offer realtime feeds, and the tools of other MCP servers SAJHA proxies, plus reusable
prompts. Any MCP client (an AI assistant,
an agent framework, a script, a desktop app over stdio) can discover and call them, and
SAJHA's own intelligence layer can answer a question with them. Several SAJHA servers
can form a **SAJHA Net** and share tools while each keeps its own data, rules, models
and memory; a server with no peers is a net of one. Around that core sit what running it
for real needs: a web console, users, roles, API keys, OAuth and single sign-on, a
sandbox for user code, caching and circuit breakers, observability, shared state for
several workers, and pluggable storage.

**Authority:** [README](../../README.md) (first contact); [Architecture](../architecture/Architecture.md).

---

## 2. The process at a glance

```
  MCP clients              programs / agents            people (browser)
       │                          │                            │
  /mcp (both eras)          /api/* REST, /a2a,           console, /ask, /playground,
  /mcp/sse, /mcp/ws         /api/ai/ask, /v1/* (OpenAI-  /help, /glossary, /comparison
  stdio (desktop clients)   compatible, opt-in)          (session cookie or SSO;
                            (JWT or API key)              help is public)
       │                          │                            │
       └──── Origin check · authorization (API key · JWT · OAuth 2.1) ────┘
                                  │            other SAJHA servers ──► /sajhanet/v1/*
                                  │                                    (signed requests)
                                  │
     MCPHandler (+ 2026-07-28 envelope) · REST routes · page routes · intelligence layer
                                  │                                   (LLM gateway)
   ToolsRegistry ◄─ tool configs              PromptsRegistry ◄─ prompt configs
   composite tools · Studio tools · LLM tools · plugins · proxied (federated) tools ·
   SAJHA Net remote tools · versions
                                  │
   cache → circuit breaker → tool → provider API | sandbox | upstream MCP server
                                  │
   storage backend (local | S3 | Azure | GCS)        database (SQLite | PostgreSQL)
   state store (memory | Redis | database)           change bus → listeners
   metrics · traces · usage ledger · alerts
```

One process by default. Cross-request state (sessions, tasks, OAuth codes, rate limits)
lives in the state store: process memory by default, Redis or the database for several
workers ([Scaling and State](../architecture/Scaling%20and%20State.md)).

**Authority:** [Architecture](../architecture/Architecture.md).

---

## 3. Speaking MCP

| Concern | What it is | Authority |
|---|---|---|
| Protocol versions and eras | Stateless 2026-07-28 and session-based 2025-11-25 (and older) on one `/mcp` endpoint, chosen per request | [MCP Protocol Guide](../protocol/MCP%20Protocol%20Guide.md) |
| Evidence of compliance | Requirement tables, conformance-suite results, known limits | [MCP 2026-07-28 Compliance](../protocol/MCP%202026-07-28%20Compliance.md), [MCP 2025-11-25 Compliance](../protocol/MCP%202025-11-25%20Compliance.md) |
| Streaming, `subscriptions/listen`, MRTR, tasks | The 2026-07-28 features | MCP Protocol Guide §2 |
| OAuth 2.1 on `/mcp` | Modes off / optional / required; built-in authorization server or an external IdP | [OAuth Guide](../protocol/OAuth%20Guide.md) |
| MCP Apps and `x-mcp-header` | Interactive tool views; arguments mirrored into headers | [MCP Apps and Headers Guide](../protocol/MCP%20Apps%20and%20Headers%20Guide.md) |
| MCP over stdio | `run_sajha_web.py --stdio` / `sajha serve --stdio` for desktop clients; one caller per process | [Command Line](../clients/Command%20Line.md) |
| Every HTTP endpoint | Every route the server registers, grouped by route module (`tests/test_documentation_rot.py` fails when one is missing) | [API Reference](../protocol/API%20Reference.md) |
| A2A | The agent card and the A2A task lifecycle on `POST /a2a` | [API Reference](../protocol/API%20Reference.md); the A2A client in the [Client SDK Guide](../clients/Client%20SDK%20Guide.md) |
| SAJHA Net on the wire | The `io.sajha/net` extension: `/sajhanet/v1/` endpoints, signed requests, gossip, the key directory, call forwarding, errors, the conformance ids | [SAJHA Net Protocol](../protocol/SAJHA%20Net%20Protocol.md) |

---

## 4. Tools and prompts

| Concern | What it is | Authority |
|---|---|---|
| The catalog | Whatever the server has loaded: ask `tools/list`, or open the Tools page. Not listed in any document. | the running server |
| A provider's tools | Parameters, examples and API keys, one guide per provider | the guides under [`docs/tools/`](../README.md#tools) |
| Tool folders and domains | `config/tools/<folder>/` (one level, one place per name), `python -m sajha.tools folders` and `move`, optional dependencies (`requires`), domain descriptions (`domain.txt`); the Tools page grouped by domain and the Domains page (`/tools/domains`) | [Architecture](../architecture/Architecture.md#tool-config-files-and-folders) (the folders) and its §10 (domains); the command in [Command Line](../clients/Command%20Line.md#6-tool-folders) |
| Risk analytics (qlrisk) | The qlrisk library's pricing, sensitivities, VaR, stress, FRTB, SA-CCR, XVA and SIMM functions as native tools, loaded when qlrisk is installed | [QLRisk Tool Reference Guide](../tools/qlrisk/QLRisk%20Tool%20Reference%20Guide.md); [Tutorial 41](../tutorials/TUTORIAL_41_qlrisk_risk_tools.md) |
| Prompts | Prompt configs, arguments, the prompt pages | [Prompts Management Guide](../tools/prompts/Prompts%20Management%20Guide.md) |
| Writing a tool by hand | A tool config in `config/tools/` and its `BaseMCPTool` class | [Tutorial 2](../tutorials/TUTORIAL_02_create_a_custom_tool.md); internals in [Architecture](../architecture/Architecture.md) |
| Building tools in the browser | MCP Studio and its creators; deploy into the running server | [MCP Studio User Guide](../studio/MCP%20Studio%20User%20Guide.md) |
| Tools from a description | Describe a tool: a sentence to a proposed, checked and tested tool (Python in the sandbox, REST, DB query, composite, or an API import), deployed only after the requester (an admin or a developer with Studio access) approves the reviewed version and the policy engine agrees; `studio.describe.*`, the `toolsmith` alias | [Tool Generation](../architecture/Tool%20Generation.md) |
| Tools from an API description | API Import: an OpenAPI 3.x / Swagger 2.0 spec or a GraphQL schema to reviewed tools on one generic executor; re-import diff; `api_import.*` | [API Import](../architecture/API%20Import.md) |
| Enterprise data as tools | Data connectors: a database, warehouse, vector store or search cluster to `<id>__list_tables`, `__describe_table`, `__query` and curated-view tools; the statement guard, read-only sessions, row/byte/time limits, masking; the Data Connectors page; `connectors.*` | [Data Connectors](../architecture/Data%20Connectors.md); per kind, the [Data Connectors Reference Guide](../tools/enterprise/Data%20Connectors%20Reference%20Guide.md) |
| Quantitative planners | Planners for questions whose answer is a computed number: quantities with units, as-of and source, the operation library, the numbers validator and the `numbers_check` setting; `calc_graph`, `scenario`, `data_analyst`, `code_act`, `optimize` and the rest | [Quantitative Planners](../architecture/Quantitative%20Planners.md) |
| Public data sources | Which open data sources became tools, on what terms (licence, key, limits), in which tool folder; the sources dropped and why (each source's parameters are in its provider guide) | [Open Data Tools](../architecture/Open%20Data%20Tools.md) |
| Business intelligence | The metrics layer (`bi_*` tools), analysis (compare, top N, crosstab, explain a change), charts, blending tool results with internal data; dashboards, the dataset catalogue and data quality were descoped by the owner | [Business Intelligence](../architecture/Business%20Intelligence.md) |
| Reports | Report definitions published as `report_<name>` tools, formats, history and compare, narration with a numbers check; delivery and the Studio Report creator were descoped by the owner (a workflow can run `report_run` on a schedule) | [Reports](../architecture/Reports.md) |
| Chaining tools | Composite tools, `StepResult`, `ParamLens`, `EntropyGuard` | [Composition Framework](../architecture/Composition%20Framework.md) |
| Workflows | DAGs of tool, composite and Ask SAJHA steps with branches, loops, waits and approvals; cron, webhook, file and event triggers; durable runs, resume, re-run; the Workflows page; `workflows.*` | [Workflows](../architecture/Workflows.md) |
| Streaming tools | Realtime feeds as governed tools: a bounded event log per topic, cursor reads, window digests and a state view, watches that complete an MCP task or start a workflow, the `internal`, `poll` and `kafka` sources (Kafka also a Data Connectors kind), the policy `stream` obligation, `streams.*` (a switch for every feature) and the Streams pages; what is still planned | [Streaming Tools](../architecture/Streaming%20Tools.md) |
| Plugins | Packages of tool configs and classes with a `plugin.json` manifest; publisher signatures, trusted keys and `plugins.allow_unsigned`; the plugin catalog (`/admin/plugins/catalog`) with review and approve | [Tutorial 4](../tutorials/TUTORIAL_04_create_a_plugin.md); signatures and the catalog in the [Security Model](../security/Security%20Model.md) |
| Caching and circuit breakers | Per-tool `cache_ttl`, the cache statistics, per-provider breakers | [Tutorial 6](../tutorials/TUTORIAL_06_configure_tool_caching.md) |
| Background execution | Async tool runs delivered to a webhook, Kafka or a file (not the MCP tasks extension) | [Tutorial 7](../tutorials/TUTORIAL_07_submit_async_tool_execution.md); keys in the [Configuration Reference](Configuration%20Reference.md) |
| Per-user sign-in for proxied servers | Proxied MCP servers acting as each user with their own vendor account: credential modes (`token_user` personal tokens, `oauth_user` sign-in), the Server connections pages, the design and what is built; configuring both modes is in [Federation](../architecture/Federation.md#per-user-credentials-token_user) | [Per-User Sign-In for Proxied Servers](../architecture/Per-User%20Sign-In%20for%20Proxied%20Servers.md) |
| GitHub and Atlassian | GitHub's and Atlassian's MCP servers proxied per user, with templates in `config/mcp_servers/` | [GitHub Integration](../architecture/GitHub%20Integration.md), [Atlassian Integration](../architecture/Atlassian%20Integration.md) |
| Google and public MCP servers | Proxying Google Workspace MCP servers per user (configurable, not verified against Google's live servers) and which other hosted MCP servers are worth the same | [Google Integration](../architecture/Google%20Integration.md) |
| Adversarial testing | Attacks on every surface (MCP, transports, credentials, authorization, SAJHA Net, proxied servers, tool folders, the intelligence layer, Studio, the console, outbound requests, resilience, the test suite), with priorities and coverage | [Adversarial QA Plan](../architecture/Adversarial%20QA%20Plan.md) |
| Tool quality and versions | Test cases with HTTP cassettes (`python -m sajha.quality test`, JUnit), the schema linter, health probes, evals for Ask SAJHA, tool versions with canary routing, pins, automatic rollback and sunset dates; schema defaults applied before a call, the live tool check, generated guide tables; the Tool Health, Evals and Tool Versions pages; `quality.*` | [Tool Quality](../architecture/Tool%20Quality.md) |
| Python in the browser | The Python Playground: a Pyodide notebook; `import sajha` calls tools with the user's session; vendored or CDN assets; its own CSP and COOP/COEP | [Python Playground](Python%20Playground.md) |
| Asking SAJHA questions with an LLM | LLM providers and models behind one package (`sajha.ai.llm`, OpenAI-style interface), aliases, policy and budgets, the mock provider, `/api/ai/ask`, the Ask SAJHA page, semantic tool search, planners, conversation memory and the Conversations page, document search (RAG, `sajha_search_docs`, documents from connected accounts, optional OCR), the OpenAI-compatible endpoint | [Intelligence Layer](../architecture/Intelligence%20Layer.md) |
| Tools a model runs | LLM tools: the `llm` block, modes, memory, resource safety, MCP sampling, the Studio LLM tool creator, how planners are chosen (including learning from results and the Planner routing page); `ai.llm_tools.*` | [LLM Tools](../architecture/LLM%20Tools.md) |
| Planner files | `config/planners/`: keys, stages, transitions, the `when` language, validation messages, the shipped strategies; the planner editor | [Planner Reference](../architecture/Planner%20Reference.md) |
| Extending the intelligence layer | Writing a provider, a model or a planner; the provider contract suite | [Extending the Intelligence Layer](../architecture/Extending%20the%20Intelligence%20Layer.md) |
| Proxying other MCP servers | Federation: upstreams from `federation.upstreams` or the mcpServers file (`config/mcp_servers.json`), namespaced tools, internal and external servers, approval, chains of proxies, the Proxied MCP servers page, `federation.*` | [Federation](../architecture/Federation.md) |
| Sharing tools between SAJHA servers | SAJHA Net: named nets, membership, the CA and admission, remote tools and fallback, the caller's identity on every call, residency, re-export, sponsored and external servers, the SAJHA Net pages, `sajhanet.*` | [SAJHA Net](../architecture/SAJHA%20Net.md) |
| Acting as the user at other services | Connected accounts: providers, the OAuth flow with PKCE, the token vault, tool binding (`auth.connected_account`), "connect your account" on MCP, REST and Ask, federation token passthrough, provider packs (§11), `accounts.*` | [Connected Accounts](../architecture/Connected%20Accounts.md) |

---

## 5. Running it

| Concern | What it is | Authority |
|---|---|---|
| First run | Install, sign in, first call | [Quick Start](Quick%20Start.md) |
| Configuration | `config/application.yml`, `${ENV:default}`, `SAJHA_*` overrides, every key | [Configuration Reference](Configuration%20Reference.md) |
| Storage | Where configs, prompts, Studio output and docs live; local, S3, Azure, GCS; hot reload | [Storage Guide](Storage%20Guide.md) |
| Database | SQLite or PostgreSQL (`db.*`) for users, keys, audit, composites and usage; one schema file per database, the manual PostgreSQL step, upgrades | [Database Setup](Database%20Setup.md) |
| Security | Credentials, the administrators' credential files and plain or hashed storage, console single sign-on, users, roles, API keys, tool access and access to prompts and data resources, OAuth, Origin, cross-site and host checks, headers and CSP, TLS, rate limits, the fixes and the known limitations, deployment checklist | [Security Model](../security/Security%20Model.md) |
| Tools fetching URLs | The outbound fetch guard on the web crawler tools and Studio REST tools: metadata, link-local and loopback refused, private ranges optional, exempt hosts, an outbound proxy; `tools.outbound.*` | [Security Model](../security/Security%20Model.md#other-features-that-need-care) |
| Running user code | The sandbox for Studio Python and script tools and the shell: threat model, backends, guarantees, tool `sandbox` policy, the egress proxy for network allowlists, the warm container pool, contained stdio upstreams | [Sandbox](../architecture/Sandbox.md) |
| Deployment | AWS CDK, Hetzner, bare metal, a three-instance SAJHA Net demo | [`deployment/README.md`](../../deployment/README.md) |
| Kubernetes | The container image, the Helm chart (`charts/sajha`), Kustomize manifests, secrets every pod shares, several replicas, streaming ingress | [Kubernetes Deployment](Kubernetes%20Deployment.md) |
| Several workers and hosts | The state store (`state.backend`: memory, Redis, database), what is shared between workers and what stays per process, durable tasks, secrets every host must share, database pool sizing and status, SQLite or PostgreSQL, the load harness and measured performance | [Scaling and State](../architecture/Scaling%20and%20State.md) |
| Watching it run | Prometheus `/metrics`, OpenTelemetry traces and metrics, the usage ledger and the Usage & cost page, alert rules, `observability.*` | [Observability](../architecture/Observability.md) |
| What needs attention now | System notices from every subsystem: the console banner, the dashboard System status panel, the navbar badge, acknowledgement, the sources and their ids, `notices.*` | [System Notices](../architecture/System%20Notices.md) |
| Governing tool calls; audit | Policy rules on every call (`config/policies/`, `policy.*`): deny, approval, argument constraints, rate limits, quotas, PII redaction, injection screening; the hash-chained, signed audit, `python -m sajha.audit verify`, SIEM export (`audit.*`); signed, chained snapshots of users, keys and tools (`snapshots.*`, `python -m sajha.snapshots`) | [Policy and Audit](../architecture/Policy%20and%20Audit.md) |
| The web console | Pages, navigation, themes, the "About this page" panels, phones and tablets (`scripts/check_mobile.py`), the translation framework (English only) | [Architecture §10](../architecture/Architecture.md) |
| Calling SAJHA from Python | `SajhaMCPClient` on the official SDK; REST and A2A clients | [Client SDK Guide](../clients/Client%20SDK%20Guide.md) |
| Python MCP clients | The official MCP Python SDK (1.x, 2.x), FastMCP and sajhaclient connected to SAJHA, side by side, with runnable examples | [Python MCP Clients](../clients/Python%20MCP%20Clients.md) |
| Command line and desktop clients | The `sajha` CLI; MCP over stdio for Claude Desktop, Claude Code, IDEs | [Command Line](../clients/Command%20Line.md) |
| Other MCP servers in a SAJHA Net | The SAJHA Net agent in front of any MCP server, the reference library, sponsoring a server instead, and the conformance suite runner | [SAJHA Net Agent](../clients/SAJHA%20Net%20Agent.md) |

---

## 6. Where the documentation lives, and which kind wins

Each kind of document has one job. When two documents cover the same thing, the one
whose job it is holds the content, and the other links to it.

| Kind | Job | Location |
|---|---|---|
| **Guides** | How to use a feature: configuration, behaviour, operations. **The authority for usage.** | `docs/<topic>/`, indexed in [`docs/README.md`](../README.md) |
| **Compliance reports** | What the protocol implementation does, requirement by requirement, with test evidence | `docs/protocol/MCP * Compliance.md` |
| **Architecture** | How the server is built inside | `docs/architecture/` |
| **Tutorials** | Learning by doing, in order | `docs/tutorials/TUTORIAL_*.md` |
| **In-app help** | The help catalog, these guides rendered at `/help/guides/<name>`, the glossary at `/glossary`, and an "About this page" panel on every console page, each linking to the owning guide | `sajha/web/help_catalog.py`, `sajha/web/guides.py`, `sajha/web/page_help.py` |
| **Comparison** | How SAJHA compares with other MCP products: one verdict, note, source and date per cell | `/comparison`, rendered from `sajha/web/competitive.py` (the only copy) |
| **Glossary** | One definition per term | [`GLOSSARY.md`](../../GLOSSARY.md) |
| **Release log** | What changed, version by version | [`CHANGELOG.md`](../../CHANGELOG.md) |
| **Implementation Plan** | The order in which things are built: waves, each a release, with each wave's status | [Implementation Plan](../architecture/Implementation%20Plan.md) |
| **Roadmap** | What is not built yet and what should come next; one line per item, linking to the guide that records the limit | [Roadmap](../architecture/Roadmap.md) |
| **Version** | The one version number | `app.version` in `config/application.yml` |
| **Archive** | Point-in-time reports, not maintained | `docs/archive/` |
| **README** | First contact: what it is, install, first run | repository root |

The conventions behind this table are in [`CLAUDE.md`](../../CLAUDE.md).

---

*Copyright © 2025–2030, Ashutosh Sinha. All rights reserved.*
