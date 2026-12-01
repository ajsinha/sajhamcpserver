# SAJHA MCP Server — working notes for Claude

SAJHA is a dual-era MCP server (stateless 2026-07-28 and session-based 2025-11-25 on
one `/mcp` endpoint) built on FastAPI. The version is `app.version` in
`config/application.yml`; that value is the only authority. Every other version
string in the repository is a copy that can rot.

This file is mostly about documentation, because that is where this repository has
drifted most: three glossaries that disagreed, a changelog with the same release
pasted four times, and docs that kept claiming "MCP 2025-11-25 (latest)", a tool count
and a screen count long after all three changed.

---

## Documentation rules

### 1. Derive, never restate

If the code knows it, the docs do not copy it. No hand-written tool counts, screen
counts, endpoint counts, test counts, method lists or version numbers. Say where the
live answer is instead: "the live catalog (`tools/list`, or the Tools page)", "every
route is in `sajha/routes/`", "`app.version`". A number in a doc is a promise to update
it forever; nobody keeps that promise.

- No per-file version headers ("Version 5.3.0", "Last updated ...") on any document.
- Conformance results are the exception: they are evidence of a specific run, stated
  with the suite version, and they live only in the two compliance reports (and the
  CHANGELOG entry that shipped them).

### 2. One owner per topic

Every topic has exactly one owning document; everything else links to it. The map of
owners is [`docs/getting-started/How SAJHA Fits Together.md`](docs/getting-started/How%20SAJHA%20Fits%20Together.md).
Before writing about a topic, find its owner and edit that. If two documents explain
the same thing, merge them and leave a link.

| Topic | Owner |
|---|---|
| Not built yet and what comes next (roadmap) | `docs/architecture/Roadmap.md` |
| Database schema (SQLite and PostgreSQL schema files, manual setup) | `docs/getting-started/Database Setup.md` |
| System notices (banner, status panel, badge, sources and ids, notices API) | `docs/architecture/System Notices.md` |
| Policy engine, approvals, tamper-evident audit, SIEM export | `docs/architecture/Policy and Audit.md` |
| Web console (pages, navigation, page help, small screens, console languages) | `docs/architecture/Architecture.md` §10 |
| Describe a tool (generated tools, review and deploy gate) | `docs/architecture/Tool Generation.md` |
| Data connectors (governed read access to databases and vector stores) | `docs/architecture/Data Connectors.md` |
| Tool testing, lint, probes, evals, tool versions and canary | `docs/architecture/Tool Quality.md` |
| Adversarial testing (attack surfaces, what to try, priorities, coverage) | `docs/architecture/Adversarial QA Plan.md` |
| Workflows (DAGs, schedules, triggers, runs) | `docs/architecture/Workflows.md` |
| Streaming tools (realtime feeds as tools: sources, event log, cursors, digests, state view, watches, `streams.*`, the Streams pages; design, not built) | `docs/architecture/Streaming Tools.md` |
| Open data sources as tools (verified terms, placement, priorities) | `docs/architecture/Open Data Tools.md` |
| Business intelligence (metrics layer, analysis, charts, dashboards, data quality) | `docs/architecture/Business Intelligence.md` |
| Reports (definitions, formats, narration, delivery) | `docs/architecture/Reports.md` |
| Quantitative planners (workspace, operation library, numbers validator, quant planners) | `docs/architecture/Quantitative Planners.md` |
| Federation (other MCP servers' tools) | `docs/architecture/Federation.md` |
| Per-user sign-in for proxied servers (credential modes, `token_user`, `oauth_user`, Server connections; design and what is built) | `docs/architecture/Per-User Sign-In for Proxied Servers.md` (configuring it: `Federation.md`) |
| GitHub, Atlassian, Google integrations (proxied per user) | `docs/architecture/GitHub Integration.md`, `Atlassian Integration.md`, `Google Integration.md` |
| SAJHA Net (as built), its wire protocol, the agent | `docs/architecture/SAJHA Net.md`, `docs/protocol/SAJHA Net Protocol.md`, `docs/clients/SAJHA Net Agent.md` |
| LLM tools; planner files | `docs/architecture/LLM Tools.md`; `docs/architecture/Planner Reference.md` |
| Several workers, the state store, database pools, benchmarks | `docs/architecture/Scaling and State.md` |
| Tool folders (`config/tools/<folder>/`) and tool domains (`/tools/domains`) | `docs/architecture/Architecture.md` §5 "Tool config files and folders" and §10 |
| qlrisk risk tools | `docs/tools/qlrisk/QLRisk Tool Reference Guide.md` |
| Outbound fetch guard (`tools.outbound.*`) | `docs/security/Security Model.md` ("Other features that need care") |
| Build order (waves, each wave's status) | `docs/architecture/Implementation Plan.md` |
| Sandboxed code tools | `docs/architecture/Sandbox.md` |
| Metrics, tracing, usage and cost, alerts | `docs/architecture/Observability.md` |
| Intelligence layer (LLM providers, models, Ask SAJHA) | `docs/architecture/Intelligence Layer.md` |
| Extending the intelligence layer | `docs/architecture/Extending the Intelligence Layer.md` |
| Connected accounts (per-user OAuth, token vault, provider packs §11) | `docs/architecture/Connected Accounts.md` |
| OpenAPI / GraphQL import | `docs/architecture/API Import.md` |
| Command line and stdio for desktop clients | `docs/clients/Command Line.md` |
| Kubernetes and Helm | `docs/getting-started/Kubernetes Deployment.md` |
| Python playground | `docs/getting-started/Python Playground.md` |
| Protocol behaviour (eras, transports, streaming, MRTR, tasks) | `docs/protocol/MCP Protocol Guide.md` |
| Protocol evidence (requirements, conformance results, limits) | `docs/protocol/MCP 2026-07-28 Compliance.md`, `docs/protocol/MCP 2025-11-25 Compliance.md` |
| OAuth on `/mcp` | `docs/protocol/OAuth Guide.md` |
| MCP Apps, `x-mcp-header` | `docs/protocol/MCP Apps and Headers Guide.md` |
| HTTP endpoints | `docs/protocol/API Reference.md` |
| Configuration keys | `docs/getting-started/Configuration Reference.md` |
| Storage backends | `docs/getting-started/Storage Guide.md` |
| Plugins (publisher signatures, trusted keys, the plugin catalog) | `docs/security/Security Model.md` §5 "Plugins" |
| Security | `docs/security/Security Model.md` |
| Internal structure | `docs/architecture/Architecture.md` |
| Composition theory | `docs/architecture/Composition Framework.md` |
| Definitions | `GLOSSARY.md` |
| Release history | `CHANGELOG.md` |

### 3. Where things go

```
README.md            first contact: what, why, quick start, links. Short.
CHANGELOG.md         newest first; one section per version; the unreleased section on top ("## Unreleased …")
GLOSSARY.md          the only glossary
CLAUDE.md            this file
docs/README.md       the index and reading order
docs/getting-started/  map, quick start, configuration, storage, database setup, Kubernetes, playground
docs/protocol/       MCP guide, compliance reports, API, OAuth, Apps/headers
docs/architecture/   architecture and one design/as-built guide per subsystem (composition, intelligence,
                     federation, sandbox, scaling, observability, accounts, API import, policy and
                     audit, workflows, streaming tools, tool quality, tool generation, data
                     connectors, roadmap)
docs/studio/         MCP Studio guide + one guide per creator
docs/tools/<category>/  one "<Provider> Tool Reference Guide.md" per provider; prompts/
docs/tutorials/      TUTORIAL_NN_<slug>.md, numbered in reading order
docs/clients/        Client SDK Guide, Command Line, Python MCP Clients
docs/security/       Security Model
docs/archive/        point-in-time reports, not maintained
docs/publications/   the slide deck (built by tools/deck/)
docs/requirements/   original requirements (binary, unchanged)
deployment/          deployment recipes (each with its README)
clientsdk/README.md  short pointer + install + quick start; the guide is in docs/clients/
```

- **Guide file names are unique across `docs/`** (excluding `README.md` files). The
  in-app help addresses a guide by file name alone, so a guide can move between
  folders without breaking links into it. Check before adding one:
  `find docs -name '*.md' ! -name README.md -printf '%f\n' | sort | uniq -d` must print
  nothing.
- File names use spaces and title case (`Storage Guide.md`), except tutorials
  (`TUTORIAL_NN_slug.md`). In markdown links, encode spaces as `%20`.
- Relative links must resolve from the file's own folder. After moving a file, grep
  for its old name.
- Move files with `git mv` so history follows them.

### 4. The glossary is the single source of definitions

`GLOSSARY.md` holds every definition. Format (a loader parses it, so keep it exact):

```
## N. Section title
| Term | Meaning |
|---|---|
| **Term** | One-line meaning, no pipe characters. |
| **Abbrev** (*Expansion*) | ... |
```

Sections are `## N. Title`; each term is one row starting `| **`. Templates and guides must not
carry their own definitions: `sajha/web/glossary.py` parses this file for `/glossary`,
and each page's "About this page" panel names terms in `sajha/web/page_help.py`
(`PAGE_HELP`) whose definitions come only from here (`tests/test_glossary_single_source.py`
enforces both). Add a term here first, then name it.

### 5. The in-app help follows the docs, not the other way round

`sajha/web/help_catalog.py` is the single registry of help topics: every help page,
guide and live browser is a card there, and `/help`, `/help/c/{cid}` and the help
footer are rendered from it. `sajha/web/guides.py` finds guides by unique file name
under `docs/` (excluding `archive/` and READMEs) and renders them at
`/help/guides/{name}`; adding a folder means adding it to its `FOLDERS` map. Help
pages hold no facts the guides lack. `tests/test_help_catalog.py` and
`tests/test_documentation_rot.py` keep the catalog, links and cited paths honest.

### 6. Archive, don't delete, point-in-time documents

Audits, assessments, handover notes and roadmaps that have been overtaken go to
`docs/archive/` with a one-line "Archived; not maintained" note and an entry in
`docs/archive/README.md` naming what supersedes them. Live docs never cite the archive
for facts.

### 7. Verify before you write

Every factual claim (route, config key, default, file path, method name, tool name,
parameter) is checked against the code before it goes into a doc. When the docs and
the code disagree, read the code, but do not assume the doc is the wrong one: report
the disagreement.

---

## Code facts that are cheap to get wrong

- Configuration: `sajha/core/config.py::_get` resolves `SAJHA_<DOTTED_KEY>` env →
  YAML (with `${ENV:default}`) → code default, but not every subsystem reads through
  `_get` (storage and `${...}` in tool configs use `PropertiesConfigurator`; `ai.*`
  resolves `SAJHA_AI_<SECTION>_<FIELD>` env → vendor variable → YAML → database →
  default). The Configuration Reference records which keys behave how.
- No database migrations. `db/scripts/<dialect>/schema.sql` (+ `seed.sql`) is the schema.
  SAJHA never runs DDL on PostgreSQL (an operator runs the files with psql); only SQLite
  creates tables itself. Change a model and both schema files together;
  `tests/test_db_schema.py` enforces it. App code uses SQLAlchemy, not hand-written SQL.
- LLMs (the LLM package boundary): everything LLM lives in `sajha/ai/llm/` (one module per
  provider under `providers/`, each implementing the abstract `LLMProvider` / `LLMModel` of
  `base.py`). Other code uses only `sajha.ai.llm` (plus `canonical`, `errors`, `settings`,
  `secrets`): `llm_factory().model(alias).chat_completions_create(...)` /
  `.embeddings_create(...)` with the canonical OpenAI-style types. It never imports a vendor SDK
  or a private module, constructs a provider or model, or uses the old `ChatRequest`/`Message`
  types. Extension code uses `sajha.ai.llm.spi`. `tests/test_llm_boundary.py` enforces this.
- Secrets never go in `config/application.yml`; it is tracked. Use environment
  variables. The OAuth signing key lives in `data/oauth/` (git-ignored).
- Shared protocol state (MCP sessions, tasks, listen events, OAuth codes and refresh
  tokens, rate-limit, budget and policy quota counters, approvals, workflow cron and probe
  claims, tool-version rollbacks, Describe drafts) goes through the state store
  (`sajha/core/state/`, `state.backend: memory|redis|database`). `memory` is per
  process and fine for one worker; several workers need `redis` or `database`. Caches,
  circuit breakers and metrics stay per process on purpose (see
  `docs/architecture/Scaling and State.md`).

## Git

- Commit or push only when asked. Never rewrite published history.
- When other agents may be working, stage explicit paths, never `git add -A`.

---

Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
