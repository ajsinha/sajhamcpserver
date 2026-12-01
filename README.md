<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/sajha-banner-dark.svg">
    <img src="docs/assets/sajha-banner-light.svg" alt="SAJHA MCP Server" width="480">
  </picture>
</p>

# SAJHA MCP Server

**SAJHA** (साझा, "shared") is a [Model Context Protocol](https://modelcontextprotocol.io)
server: one governed catalog of tools that every MCP client and agent shares, on one
`/mcp` endpoint, under one set of credentials, roles, policy, sandboxing and audit. The
catalog holds the built-in tools (market data, central banks, public statistics, filings,
search, analytics, financial calculators, and risk analytics when qlrisk is installed), the
tools you build in the browser, tools a model runs, realtime feeds offered as tools, and the
tools of other MCP servers SAJHA proxies. A client, an agent or SAJHA's own intelligence
layer composes them on demand into whatever the question needs. Several SAJHA servers can
form a **SAJHA Net** and share their tools while each keeps its own data, rules, models and
memory. Python and FastAPI.

**Copyright © 2025–2030, Ashutosh Sinha** · ajsinha@gmail.com · [GitHub](https://github.com/ajsinha/sajhamcpserver)

The home page draws the catalog as a night sky, one star per loaded tool, clustered by
tool domain. Ask SAJHA a question (`/ask`) and the same sky lights the tools it
shortlists and draws a link to each one it calls: tools are not wired into pipelines ahead
of time, each question draws its own path across them.

## Quick start

```bash
git clone https://github.com/ajsinha/sajhamcpserver.git
cd sajhamcpserver
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python run_sajha_web.py
```

Open **http://localhost:3002**, sign in as `admin` / `admin123` (the seeded account) and
change the password when the banner asks. The shipped settings suit a development machine
or a trusted intranet (the test admin switch is on, credentials are stored as given); the
[Quick Start](docs/getting-started/Quick%20Start.md) says what to change first, and walks
through a first MCP call, a first question to Ask SAJHA and the Python client.

MCP clients connect to `http://localhost:3002/mcp`; desktop clients such as Claude Desktop
and Claude Code can run `python run_sajha_web.py --stdio` instead
([Command Line](docs/clients/Command%20Line.md)).

## What it does

The live tool list is whatever the server has loaded: ask `tools/list`, or open the Tools
page.

- **Speaks MCP, both eras.** Stateless 2026-07-28 and session-based 2025-11-25 (with the
  older versions) on one `/mcp` endpoint, chosen per request, over Streamable HTTP, SSE,
  WebSocket and stdio; A2A and REST beside it. The official conformance suite runs against a
  live server for both eras in CI.
  → [MCP Protocol Guide](docs/protocol/MCP%20Protocol%20Guide.md)
- **Governs every call.** OAuth 2.1 on `/mcp`, users, roles and API keys scoped to tools,
  console single sign-on, policy rules on every call (deny, approval, argument constraints,
  quotas, PII redaction, injection screening), a hash-chained, signed audit with SIEM export,
  and a sandbox for user code.
  → [Security Model](docs/security/Security%20Model.md) ·
  [Policy and Audit](docs/architecture/Policy%20and%20Audit.md) ·
  [OAuth Guide](docs/protocol/OAuth%20Guide.md) · [Sandbox](docs/architecture/Sandbox.md)
- **Builds tools.** MCP Studio turns a Python function, REST call, SQL query, script or
  enterprise source into a tool in the running server; Import an API turns an OpenAPI or
  GraphQL description into tools; Describe a tool has a model propose one that is checked and
  tested before an administrator approves it; LLM tools let a model do a tool's work;
  composite tools and workflows chain them.
  → [MCP Studio User Guide](docs/studio/MCP%20Studio%20User%20Guide.md) ·
  [API Import](docs/architecture/API%20Import.md) ·
  [Tool Generation](docs/architecture/Tool%20Generation.md) ·
  [LLM Tools](docs/architecture/LLM%20Tools.md) ·
  [Composition Framework](docs/architecture/Composition%20Framework.md) ·
  [Workflows](docs/architecture/Workflows.md)
- **Proxies other MCP servers.** Paste a Claude Desktop or Cursor `mcpServers` file and
  their tools join the catalog under the same governance, with each user signed in to the
  vendor as themselves where the server needs it.
  → [Federation](docs/architecture/Federation.md) ·
  [Per-User Sign-In for Proxied Servers](docs/architecture/Per-User%20Sign-In%20for%20Proxied%20Servers.md)
- **Reaches data and accounts.** Data connectors put databases, warehouses and vector stores
  behind read-only tools with a statement guard, limits and masking; connected accounts let
  each user link GitHub, Slack, Google, Microsoft 365 and others so tools act as that user;
  public open data sources, a metrics layer and reports are tools too.
  → [Data Connectors](docs/architecture/Data%20Connectors.md) ·
  [Connected Accounts](docs/architecture/Connected%20Accounts.md) ·
  [Open Data Tools](docs/architecture/Open%20Data%20Tools.md) ·
  [Business Intelligence](docs/architecture/Business%20Intelligence.md) ·
  [Reports](docs/architecture/Reports.md)
- **Streams.** Realtime feeds (Kafka topics, polled sources, SAJHA's own events) become
  governed tools an agent reads with a cursor, as digests or a latest-state view, with
  watches that start a workflow or complete an MCP task.
  → [Streaming Tools](docs/architecture/Streaming%20Tools.md)
- **Answers questions.** The intelligence layer puts LLM providers behind one OpenAI-style
  interface with aliases, budgets and policy (an offline mock model by default, so it works
  with no keys). **Ask SAJHA** shows the tools it uses as it uses them, with planners you
  configure as files (including quantitative planners whose figures are computed and
  checked), conversation memory and document search. The Python Playground, the `sajha`
  command line and the Python client SDK work with the same permissions.
  → [Intelligence Layer](docs/architecture/Intelligence%20Layer.md) ·
  [Quantitative Planners](docs/architecture/Quantitative%20Planners.md) ·
  [Python Playground](docs/getting-started/Python%20Playground.md) ·
  [Client SDK Guide](docs/clients/Client%20SDK%20Guide.md)
- **Shares tools between servers.** SAJHA Net joins SAJHA servers (and, through the SAJHA
  Net agent, any MCP server) into named nets with signed requests, the caller's identity on
  every call, residency rules and linked audit. It is off unless `sajhanet.enabled`.
  → [SAJHA Net](docs/architecture/SAJHA%20Net.md) ·
  [SAJHA Net Protocol](docs/protocol/SAJHA%20Net%20Protocol.md) ·
  [SAJHA Net Agent](docs/clients/SAJHA%20Net%20Agent.md)
- **Keeps tools honest.** Test cases replay recorded HTTP offline, a linter checks schemas,
  health probes watch live services, evals score Ask SAJHA, and tool versions roll out by
  canary with automatic rollback.
  → [Tool Quality](docs/architecture/Tool%20Quality.md)
- **Runs in production.** Several workers or hosts over a shared state store, Prometheus and
  OpenTelemetry, a usage and cost dashboard, local or cloud storage, SQLite or PostgreSQL, a
  Helm chart, and recipes for AWS, Hetzner and bare metal.
  → [Scaling and State](docs/architecture/Scaling%20and%20State.md) ·
  [Observability](docs/architecture/Observability.md) ·
  [Database Setup](docs/getting-started/Database%20Setup.md) ·
  [Kubernetes Deployment](docs/getting-started/Kubernetes%20Deployment.md) ·
  [deployment recipes](deployment/README.md)

How SAJHA compares with other MCP frameworks, gateways and hosted platforms, including where
they are stronger, is on the server's **How it compares** page (`/comparison`).

## Documentation

Start with [How SAJHA Fits Together](docs/getting-started/How%20SAJHA%20Fits%20Together.md),
the map that names the one document owning each topic, then the
[documentation index](docs/README.md) and its reading order. Definitions are in the
[GLOSSARY](GLOSSARY.md), release history in the [CHANGELOG](CHANGELOG.md). The same guides
are served inside the app under **Help**.

The current version is `app.version` in `config/application.yml`.

## License

Copyright © 2025–2030, Ashutosh Sinha. All rights reserved.
