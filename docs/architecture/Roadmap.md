# SAJHA Roadmap

This document owns one topic: **what is not built yet, and what should come next**. It
has two kinds of item. *Unfinished work* is a gap that the code or a guide already
records: a feature that is half built, a limit a guide lists, a release step
not taken. *Enhancements* are recommendations for making SAJHA the MCP server teams choose,
grounded in where the comparison (`/comparison`, data in `sajha/web/competitive.py`) says
others are stronger.

Each item is one line here. The detail of a feature's limits stays in the guide that owns
the feature, and every row links to it. When the two disagree, the owning guide is right
and this roadmap is the one to fix.

---

## 1. How to read this

The order in which these items are built is the
[Implementation Plan](Implementation%20Plan.md): waves, each a release, with each wave's status.

**Horizons.** *Now* is what the next release needs before it is cut. *Next* is the work that
closes the gaps an operator meets first (access control, the intelligence layer, evidence of
performance). *Later* is larger work that changes what kind of product SAJHA is (gateway
scale, container isolation, SaaS breadth, hosting, streaming between servers).

**IDs.** `N` (now), `X` (next) and `L` (later), so a "Depends on" cell can name an item.

**Size.**

| Size | Meaning |
|---|---|
| S | One module and its tests, plus an edit to the owning guide |
| M | A subsystem: code, tests, a guide section, usually a tutorial |
| L | Cross-cutting or a new subsystem: needs a design written down first |

**Decision** marks an item whose direction is the owner's call, not an engineering
judgement. They are collected in [section 5](#5-decisions-needed).

---

## 2. Now

Every wave of the [Implementation Plan](Implementation%20Plan.md) up to 16 is done or dropped: waves 1 to 14
and 16 shipped (the last in 8.15.0, open data P2 and P3), and wave 15 (business intelligence
finished) was dropped by the owner; the CHANGELOG has each release. Nothing is needed before the next
release is cut. What is still open is below: L1, L6, L7, L11 to L14, and GDACS
(L36, waiting for legal) in [section 4.3](#43-wave-8-placed). One wave is in progress:
wave 17, streaming tools (L61 in [section 3.2](#32-enhancements)), built in 8.16.0 to 8.21.0; L62 and
L63 are its follow-ups (L64, A2A push and streaming, shipped in 8.21.0), and L65 to L67 its broker batch. GDELT's TV tool is not a row: its
upstream API has held no data since October 2024 ([Open Data Tools](Open%20Data%20Tools.md)). The
rest of BI and reports was descoped (see [section 5](#5-decisions-needed)).

---

## 3. Next

### 3.1 Unfinished work

None open.

### 3.2 Enhancements

| ID | Item | Why it matters | Current state | Proposed approach | Size | Depends on |
|---|---|---|---|---|---|---|
| L61 | Streaming tools | Agents ask about live data (a Kafka or Pulsar topic, a polled feed, SAJHA's own events), and a model can only read what a bounded tool call returns | Built in 8.16.0 to 8.20.0: the event log on `memory` and `redis`, cursor reads, state view, digests, conflation, watches (also as MCP tasks), readable stream and watch resources, stream metrics, notices and lint, the `poll`, `internal`, `kafka` and `federated` sources with Schema Registry decoding, SQL over a window, SDK and CLI helpers, model-sized results, a measured envelope, the policy `stream` obligation, the vendor-server recipe, a switch for every feature and the Streams pages ([Streaming Tools](Streaming%20Tools.md)). Open: the broker abstraction, ActiveMQ and message formats as one batch (L65 to L67; Protobuf there, Pulsar later), a connector change feed, an Ask SAJHA planner example and evals | Wave 17 of the [Implementation Plan](Implementation%20Plan.md#7d-wave-17-streaming-tools): a bounded event log per topic on the `memory` and `redis` state backends, cursor reads, digests and a state view, watches, Kafka and Pulsar as connection kinds, a switch for every feature, and the Streams console pages | L | none |

---

## 4. Later

### 4.1 Unfinished work

| ID | Item | Why it matters | Current state | Proposed approach | Size | Depends on |
|---|---|---|---|---|---|---|
| L1 | Storage, finished | A few read-mostly folders still need a local or shared disk on a cloud backend | The SQL-select and advanced OLAP data folders, `config/mcp_servers.json`, the MCP Apps folder, the tool-quality folders, shipped workflows and the OLAP datasets file use direct file IO; the storage emulator tests exist but CI does not run them; no `fsspec` backend ([Storage Guide](../getting-started/Storage%20Guide.md#planned-not-yet-built)) | The Storage Guide's planned list, in its order; the emulator job in CI | M | none |
| L6 | Sandbox depth: WASM | A pure-Python tool could run with no system calls at all | The egress proxy and the warm container pool are built; there is no WASM backend, and no WASI Python runtime is among the dependencies ([Sandbox](Sandbox.md#9-limits-and-future-work)) | A WASM backend (wasmtime with a WASI Python build) for pure-Python tools | M | none |
| L7 | Provider tool gaps | Each limits a common task | SharePoint's app-only grant takes a client secret only ([SharePoint Tool Reference Guide](../tools/enterprise/SharePoint%20Tool%20Reference%20Guide.md#known-issues)); the other provider guides' limitations are the upstream APIs' own | Certificate credentials (a signed client assertion) for SharePoint's app-only grant | S | none |

### 4.2 Enhancements

| ID | Item | Why it matters | Current state | Proposed approach | Size | Depends on |
|---|---|---|---|---|---|---|
| L11 | SaaS breadth through packs | Composio, Zapier and Smithery reach thousands of apps with per-user sign-in (`/comparison`, "integrations") | Provider packs install a provider and its reviewed tools from the admin API or `python -m sajha.packs`; there is no console page ([Connected Accounts §11](Connected%20Accounts.md#11-provider-packs)) | A console page over the same plan, review and install API; more packs for the services users ask for, each with a spec whose licence allows bundling | M | none |
| L12 | SAJHA in the official MCP Registry | Clients and teams look for servers in the official registry | Signed plugins and the plugin catalog are built ([Security Model](../security/Security%20Model.md#plugins)); SAJHA itself is not listed in the official MCP Registry (https://registry.modelcontextprotocol.io, a preview since September 2025) | Publish a `server.json` for SAJHA's container image and its stdio entry (`sajha serve --stdio`) and register it | S | none |
| L13 | One-click deployment templates (no hosted service, by decision) | Every hosted competitor in `/comparison` is chosen partly because nobody has to run it | No hosted service; the Helm chart and recipes for AWS, Hetzner and bare metal exist ([Kubernetes Deployment](../getting-started/Kubernetes%20Deployment.md), `deployment/README.md`) | First, one-click templates (Azure and Google Cloud recipes, a published Helm repository, a marketplace image); a hosted service is a business decision, and would need tenant isolation, which SAJHA does not have (see [section 6](#6-not-planned)) | L | none |
| L14 | Console in other languages | Regulated and global users ask for it | Built: the translation framework, English only ([Architecture](Architecture.md) §10, "Languages"): gettext through Jinja, `_t()` in page scripts, `sajha.pot` kept current, `scripts/i18n.py`, language resolution among compiled catalogs. By the owner's decision no translation ships and there is no language picker | The translations themselves, if the owner decides to ship one: a catalog per language (`scripts/i18n.py init`), a way for a user to choose it, and wrapping the templates not yet in `TRANSLATED_TEMPLATES`; the glossary and guides stay English | M | none |
| L63 | Streaming tools across SAJHA Net | A home instance's agents want a feed that another instance in the net hosts (its broker, its region, its data) | Not built, by decision: the first build does not export streaming tools over SAJHA Net, because a stream's log, subscription and cursor secret live on the instance that hosts it ([Streaming Tools](Streaming%20Tools.md#13-limits-of-this-design)) | The design is written and its open questions settled by the owner ([Streaming Tools](Streaming%20Tools.md#15-streams-across-sajha-net-design-not-built) §15); built after the remaining single-server phases of wave 17: open forwarded to the host like any exported tool; a handle issued by the home and pinned to the host, so read and close go back to it; the host's signed cursor wrapped in the home's signed envelope; policy and audit at both ends; a host that has left ends the stream with a reason | L | L61 |
| L64 | Push to A2A agents when a watch fires | A2A agents could only read streams with cursors | Built in 8.21.0: A2A 0.3.0 push notifications (`tasks/pushNotificationConfig/*`, signed, retried, audited, off by default) and A2A streaming (`message/stream`, `tasks/resubscribe`); a watch run through `/a2a` completes its task on the first fire, which streams and pushes ([API Reference](../protocol/API%20Reference.md), A2A; [Streaming Tools](Streaming%20Tools.md)) | Remaining: a push retry waiting on a worker that stops is lost (a durable retry queue would fix it); later fires of a watch after the first do not reach the A2A task | S | L61 |
| L65 | Stream brokers: Kafka completed, ActiveMQ added | Teams want governed streams over the brokers they run; for now (owner, 2026-11-30) Kafka and ActiveMQ | Kafka is a broker kind without Kafka-compatible authentication profiles, headers, tombstones or start-at-time; ActiveMQ is not a kind | Kafka completed and ActiveMQ Classic and Artemis added (topics by non-durable subscription, queues by browse only, JMS selectors at the broker), [Streaming Tools](Streaming%20Tools.md#16-brokers-and-message-formats-the-plan-not-built) §16.5; other brokers later (§16.9) | L | L67 |
| L66 | Stream message formats | Topics carry Protobuf, which arrives today as a stub, and JSON that needs caps and JSON Lines | Confluent Schema Registry Avro and JSON Schema, JSON and text are decoded; Protobuf is not | For now (owner, 2026-11-30) JSON and Protobuf only, through a pluggable decoder registry: Protobuf through the registry and with a fixed descriptor, for values and keys ([Streaming Tools](Streaming%20Tools.md#16-brokers-and-message-formats-the-plan-not-built) §16.6); other formats later, one decoder each | M | L67 |
| L67 | A broker subscription abstraction | Each broker and format should be a small plug-in, not a copy of the Kafka code | The Kafka source calls its library directly; decoding sits inside the Kafka module | Broker driver, reader, message envelope and capabilities, after the DishtaYantra publisher and subscriber layer; option declarations generating forms and validation; authentication and TLS profiles; a container test bench ([Streaming Tools](Streaming%20Tools.md#16-brokers-and-message-formats-the-plan-not-built) §16.3, §16.4, §16.7) | M | L61 |
| L62 | A stream event log on the `database` state backend | Deployments without Redis (SQLite on one host, PostgreSQL on several) cannot use streaming tools | Not built, by decision: the first build keeps the log on `memory` and `redis` only, so it adds no table and no operator step; with `state.backend: database` the streaming subsystem stays off and says why ([Streaming Tools](Streaming%20Tools.md#4-the-stream-event-log)) | A log table in both schema files with a janitor for length and age, applied by the operator on PostgreSQL as every schema change is; wake-ups arrive one poll interval late | M | L61 |

### 4.3 Wave 8 (placed)

The owner approved these items on 2026-10-11 (L51–L59, quantitative planners, the same day: "add to
the roadmap and build at the first opportunity") and placed them in wave 8 of the
[Implementation Plan](Implementation%20Plan.md#7b-wave-8-tool-health-open-data-business-intelligence-and-reports):

| Phase | Items | Release |
|---|---|---|
| 8.1 | L21–L25 (shipped; rows removed) | 8.8.0 |
| 8.2 | L51–L60 (quantitative planners; built, rows removed; L60 in 8.14.0) | 8.9.0 |
| 8.3 | L26–L39 (P1 L26–L31 and Wikidata shipped, rows removed; P2 L32–L35, and P3 L37–L39 and L36 but GDACS, shipped in 8.15.0, rows removed) | 8.10.0, 8.15.0 |
| 8.4 | L40–L44 (L40, L42 shipped; L41 in part; the rest descoped; rows removed) | 8.11.0 |
| 8.5 | L45–L50 (L45 to L47 and the library page shipped; the rest descoped; rows removed) | 8.11.0 |

| ID | Item | Why it matters | Current state | Proposed approach | Size | Depends on |
|---|---|---|---|---|---|---|
| L36 | GDACS disaster alerts (`hazards`) (wave 8) | Disaster alerts beside the earthquake and fire tools | Not built: GDACS's terms grant no licence; USGS earthquakes and NASA FIRMS fires shipped in 8.15.0 ([Hazards guide](../tools/public-data/Hazards%20Tool%20Reference%20Guide.md)) | `hazards_disaster_alerts` with GDACS's disclaimer in every result, once legal approves (**Decision**) | S | legal approval |

---

## 5. Decisions needed

None open.

Recorded decisions:

- **Streaming tools (2026-11-30):** the design in [Streaming Tools](Streaming%20Tools.md) is approved
  and placed as wave 17 (L61). The event log is on the `memory` and `redis` state backends only, with
  no table, no schema change and no operator step (a database log is L62, later); everything the
  subsystem keeps has a TTL; every feature has a configuration switch and the master switch is off by
  default; the console gets pages to manage it; Kafka and Pulsar are connection kinds in Data
  Connectors; one approval may cover a subscription's lifetime; results default to the state view or a
  digest; a watch may start a workflow, with confirmation and one fire by default; market data is
  polled from the existing provider tools only; there is no produce to a topic; the wave may ship as
  two releases, the first after phase 17.2.

- **Wave 8 (2026-10-11):** schema defaults are applied by default, with `tools.apply_schema_defaults`
  as a one-release off switch (L21); the UN sanctions list and GDACS stay off until legal approves;
  sanctions screening results are blocked from Ask SAJHA by a policy rule; BIS ships with its
  citation; no paid data options; P2 and P3 open data sources may slip to a later release
  ([Open Data Tools §6](Open%20Data%20Tools.md#6-decisions)); the `/reports` usage page's menu entry
  becomes "Usage" in the reports phase ([Reports §9](Reports.md#9-console-and-studio)); Playwright,
  openpyxl and python-pptx are acceptable as optional `requires`; quantitative planners are added
  and built at the first opportunity (L51–L59).
- **Release 7.0.0** cut on the owner's decision (formerly N1).
- **TypeScript client**: dropped by the owner (2026-10-11); the client SDK stays Python only, and any standard MCP client works against `/mcp`.
- **BI and reporting products** descoped by the owner (2026-10-11): an MCP server gives models governed tools, it is not a BI or reporting product. The shipped metric tools (`bi_*`), `bi_load_tool_result`, `bi_chart` and the report tools stay; dashboards, the BI page, the dataset catalogue and data-quality suites, cohort, anomaly and forecast tools (formerly L41 in part, L43, L44), report delivery, the Studio Report creator, more flagships and PNG charts in PPTX and DOCX (formerly L46, L48 to L50) are not planned. A workflow can run `report_run` on a schedule.
- **Deployment:** one-click templates only; no hosted service (L13).
- **No tenants** (formerly X1, see section 6) and **no open-source licence**.

---

## 6. Not planned

Limits that are deliberate, so they are not roadmap items. Each owner says why.

- **No tenants**: decided (formerly X1). The tenant records, which were stored but never
  enforced, were removed; roles, API-key tool access and policy rules (which also meter
  quotas) separate teams ([Security Model](../security/Security%20Model.md#tool-access)).
  Usage and cost are therefore not reported per tenant.
- **No open-source licence**: decided. SAJHA is proprietary ("All rights reserved", as `/comparison` records); evaluations that require an OSI licence are out of scope.

- **No stream resumability on the 2026-07-28 path**: by design of that protocol version
  ([MCP 2026-07-28 Compliance](../protocol/MCP%202026-07-28%20Compliance.md#8-known-limits)).
- **No writes or stored procedures through data connectors**
  ([Data Connectors](Data%20Connectors.md#14-limits-of-this-design)).
- **No DDL on PostgreSQL from SAJHA**; an operator runs the schema files
  ([Database Setup](../getting-started/Database%20Setup.md)); the start-up check and `python -m sajha.db upgrade-sql` only print SQL.
- **SQLite on several hosts** ([Scaling and State](Scaling%20and%20State.md#7-failure-behaviour-and-limits)).
- **Template creators run in-process** ([Sandbox](Sandbox.md#9-limits-and-future-work)).
- **Syslog over UDP** for SIEM export ([Policy and Audit](Policy%20and%20Audit.md#11-limits)).
- **Killing a running thread-pool call**: Python cannot; calls are abandoned and tools may
  poll for cancellation ([Workflows](Workflows.md#9-limits)).

---

## 7. Keeping this document current

- **When an item ships**, delete its row, describe it in the CHANGELOG's Unreleased
  section, and remove it from the owning guide's limits section. A shipped feature is
  described by its guide, not here.
- **When a new gap is found**, add it to the owning guide's limits section first, then
  one row here that links to it.
- **No numbers from the code** (tool counts, test counts, versions); name where the live
  answer is ([CLAUDE.md](../../CLAUDE.md)).

---

Copyright © 2025–2030, Ashutosh Sinha. All rights reserved.
