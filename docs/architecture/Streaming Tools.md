# SAJHA MCP Server — Streaming Tools

> **Status: built in 8.16.0 to 8.22.0.** The event log on `memory`, `redis` and `database`, cursor
> reads, the state view, window digests, conflation, SQL over a window, watches with workflow hand-off
> (and as MCP and A2A tasks), readable stream and watch resources, the `internal`, `poll`, `kafka`,
> `activemq`, `federated` and `change_feed` sources, the broker abstraction and the decoder registry
> (Avro and JSON Schema through the Schema Registry, JSON, Protobuf; section 16), the policy `stream`
> obligation, model-sized results, stream metrics, notices and lint, the recipe for proxying streaming
> vendors' MCP servers, SDK and CLI helpers, a measured rate envelope, the Stream creator, a `streams`
> planner with evals, streams across SAJHA Net (off by default; section 15), a switch for every feature
> and the Streams console pages. Each section names what is not built. Parked by the owner
> (2026-12-01): the polled market feed, Pulsar and other brokers. Keys are in the
> [Configuration Reference](../getting-started/Configuration%20Reference.md#streaming-tools), routes
> in the [API Reference](../protocol/API%20Reference.md), pages in [Architecture](Architecture.md)
> section 10. A walk-through is [Tutorial 55](../tutorials/TUTORIAL_55_streaming_tools.md).

This document owns the topic: how SAJHA offers realtime feeds (a Kafka topic or ActiveMQ destination, a
polled public data source, SAJHA's own events, a proxied server's changing resource) as
governed MCP tools, how an AI agent consumes them, how they are configured and switched off,
and the console pages that manage them. The terms are in the [Glossary](../../GLOSSARY.md):
Streaming tool, Stream source, Stream topic, Stream event log, Stream subscription, Stream
cursor, Window digest, State view, Stream watch, Source lease, Peek read, Materialized topic,
Conflation, Stop reason, Stream hint, Configuration ceiling, Broker driver, Decoder chain,
Authentication profile, Tombstone and Broker test bench.

---

## 1. The idea

**A stream is server-side state with a cursor. A tool call stays a bounded request and
response.**

An AI agent is a loop: the model asks for a tool call, the client runs it, the result goes
into the context. Between calls the model does not exist, so it cannot watch a socket, and
MCP clients in general do not put notifications into a model's context as they arrive.
SAJHA therefore does not push a feed at a model. It does five things:

1. It keeps each feed in a bounded, ordered stream event log per stream topic, in the state
   store, fed by one stream source that a single worker runs under a source lease.
2. Callers consume it with stream cursors. Calling a streaming tool opens a stream
   subscription and returns a handle, a cursor and a first result; a shared read tool returns
   the next bounded result and the next cursor; a close tool ends it. The read position
   travels in the cursor, signed, so the stateless 2026-07-28 path needs no per-consumer
   server state to resume.
3. It summarises on the server. The default answer is the state view (the latest event per
   key, filtered, with a mandatory row cap) or a window digest, not raw events, and every
   result is budgeted in bytes as well as in records.
4. It offers stream watches: a durable condition over a topic that, when it fires, records the
   fire, publishes a stream hint, completes the watch's MCP task when it was armed as one, and can
   start a workflow run.
5. It treats every push channel MCP has as a hint, never as the data path. Data always comes
   from a bounded, governed, audited tool call.

This shape works the same on both protocol eras, REST, A2A, stdio, Ask SAJHA and workflows,
because all of them end in `BaseMCPTool.execute_with_tracking`
(`sajha/tools/base_mcp_tool.py`). It survives three facts recorded in the
[MCP Protocol Guide](../protocol/MCP%20Protocol%20Guide.md): the 2026-07-28 path has no
stream resumption (a dropped stream is a cancelled request), that path has no
server-to-client requests, and REST and A2A `message/send` are buffered.

### What MCP offers, and what each is used for here

| MCP mechanism | Used as |
|---|---|
| `notifications/progress` on a streamed `tools/call` | Liveness while a read waits. Never a data channel: its fields are a number and a message |
| Tasks extension (`tasks/get`, `tasks/cancel`, `notifications/tasks`), 2026-07-28 | A stream watch that outlives the call |
| `resourceSubscriptions` on `subscriptions/listen` (2026-07-28); `resources/subscribe` and the session's `GET /mcp` stream (2025-11-25) | Stream hints: "this stream or watch has news, read it" |
| MRTR elicitation | Confirmation before a costly stream is opened or a watch is armed |
| A long call that streams until closed | Not used: it never returns a result, cannot resume and cannot be budgeted |
| A new notification method, or data in progress messages | Not used: no standard client would see it |
| WebSocket or a custom SSE endpoint as a data path for agents | Not used |

---

## 1A. Pluggability is preserved

A hard constraint of this design: SAJHA's basic nature does not change. A tool is a JSON config
that names an `implementation` class, the registry loads it with `importlib`, and plugins,
Studio, Describe and federation add tools through that same registry. Streaming adds nothing
beside it.

**How a tool is loaded today** (`sajha/tools/tools_registry.py`): `ToolsRegistry.load_all_tools`
reads every config under the tools directory; `load_tool_from_config` hands each to
`register_tool_from_dict`, which resolves the `implementation` dotted path with
`importlib.import_module`, instantiates the class with the config and calls `register_tool`.
A config whose `requires` are not installed is skipped with a reason, not failed. `rescan` and
the file monitor pick up added, changed and removed files; `enable_tool` and `disable_tool`
switch one tool; `reload_all_tools` reloads everything. Plugins come in through
`PluginManager.load_plugin` (`sajha/core/plugins.py`), which, after `validate` has checked the
checksum and the publisher signature (`sajha/core/plugin_signing.py`;
[Security Model](../security/Security%20Model.md) section 5), registers each JSON config in the
plugin's tools folder through the same `register_tool_from_dict` and each `BaseMCPTool`
subclass its Python files define through `register_tool`.

**What streaming keeps, point by point.**

- **A streaming tool is an ordinary tool.** It is one config file in a tool folder under
  `config/tools/`, with the usual keys and one declarative `stream` block (source kind and its
  settings, key field, modes, limits, TTLs). The same registry loads it by the same path. It
  hot-reloads, is enabled and disabled per tool, and is under the same tool access rules,
  policy, lint, test cases, probes and versions as any tool
  ([Tool Quality](Tool%20Quality.md)).
- **No feed is hard-coded in Python.** One generic implementation class serves every streaming
  tool; which source it uses is decided by the config. Adding a feed over an existing source
  kind is adding a config file and nothing else. The tools a broker connection generates are
  config files too, written to the connection's tool folder as the SQL connectors' are.
- **Any existing tool can become a stream source with no code change.** The poll source calls
  a tool by name through the normal execution path on an interval and turns what is new in its
  result into events, by an id path. The wrapped tool is not modified and does not know.
- **Source kinds are pluggable the same way tools are.** A source is a class derived from one
  base class, kept in a registry keyed by kind. The built-in kinds register through the same
  call a third party uses; core has no list of kinds to edit. A third party adds a kind in
  either of two ways that exist today for tools: name the class by dotted path in the tool's
  `stream.source.implementation` (resolved with `importlib`, exactly as `implementation` is),
  or ship it in a plugin, whose Python files `load_plugin` already executes and which register
  the kind when loaded. A signed plugin's source is verified before it is loaded like the rest
  of the package. A source kind whose driver is not installed is reported through `requires`
  and the skipped-tools mechanism. As built: the base class is `StreamSource`
  (`sajha/streams/sources/base.py`), the registry `register_source_kind` and `source_class`
  (`sajha/streams/sources/__init__.py`); `internal`, `poll`, `kafka` and `federated` register through it. A kind may also declare the form Studio's Stream creator shows for it (`SUMMARY`, `FORM`, `EVENT_FIELDS` on the class); one that does not still works there.
- **The shared `sajha_stream_*` tools are normal tools**: config files in the `sajha` tool
  folder (implementation `sajha.streams.tool.SharedStreamTool`, `"stream": {"shared": <role>}`),
  loaded by the registry, each one able to be disabled. The registry asks the gate
  (`sajha/streams/gate.py`) before it registers any config with a `stream` block; a refused one
  is held back with its reason (`ToolsRegistry.get_stream_held`) and re-offered by
  `refresh_stream_gate` whenever the settings change on any worker.
- **With streams off, nothing changes.** The registry, the catalog and every existing tool
  behave exactly as now; only the settings and gate modules of `sajha/streams/` are read (to
  hold the stream configs back), and no service, source or thread is loaded. A regression test
  holds this (section 14).
- **A no-code path: the Stream creator** in MCP Studio (`/studio/stream`) writes a streaming
  tool config from a form, over any registered source kind (each kind's fields are what its class
  declares in `StreamSource.FORM`; a kind without them is asked for its settings as JSON), checks
  it with `validate_block`, lint and the gate, and deploys it through Describe a tool's review and
  policy gate. It exists only while streams are on and `streams.studio.enabled` allows it
  ([its guide](../studio/MCP%20Studio%20Stream%20Tool%20Creator%20Guide.md)). Describe a tool does
  not propose streaming tools.

A streaming tool config, complete:

```json
{
  "name": "hazards_earthquakes_stream",
  "implementation": "sajha.streams.tool.StreamingTool",
  "description": "Opens a feed of new earthquakes at or above a magnitude. Returns a stream_id, a cursor and the first digest. Read more with sajha_stream_read; close with sajha_stream_close.",
  "version": "1.0.0",
  "enabled": true,
  "inputSchema": {"type": "object", "properties": {
    "min_magnitude": {"type": "number", "default": 4.5, "description": "Smallest magnitude to include."},
    "mode": {"type": "string", "enum": ["digest", "events"], "default": "digest", "description": "Summary or raw events."}}},
  "annotations": {"readOnlyHint": true, "openWorldHint": true},
  "stream": {
    "source": {"type": "poll", "tool": "hazards_earthquakes", "interval_seconds": 60,
               "items": "$.earthquakes", "id": "$.id", "time": "$.time"},
    "key": ["min_magnitude"],
    "key_field": "$.id",
    "modes": ["digest", "events"],
    "retention": {"max_events": 5000, "max_age_seconds": 86400},
    "read": {"max_events": 200, "max_bytes": 32768, "max_event_bytes": 8192, "max_wait_ms": 20000},
    "digest": {"fields": {"magnitude": ["count", "max", "mean"], "place": ["top:5"]}},
    "ttl": {"subscription_idle_seconds": 900}
  }
}
```

The shipped feeds are `config/tools/hazards/hazards_earthquakes_stream.json` (this shape, with a
state view keyed by the earthquake id) and `config/tools/sajha/sajha_events_stream.json` (the
`internal` source). The only Python a config refers to is the generic class and, through `type: poll`, the built-in poll
source. A second feed over another tool is a copy of this file with a different name, wrapped
tool and paths. A third-party source would replace `"type": "poll"` with its own kind, or add
`"implementation": "acme_feeds.sources.AcmeSource"` inside `source`.

---

## 2. What it builds on

Everything in this table existed before streaming and is reused.

| Piece | Where | What streaming reuses |
|---|---|---|
| One execution path | `BaseMCPTool.execute_with_tracking` (`sajha/tools/base_mcp_tool.py`) | Policy, validation, breaker, metrics, usage ledger and audit for every read |
| Per-call tool context | `sajha/core/mcp_tool_context.py` (`report_progress`, `is_cancelled`) | Heartbeats and cancellation for a waiting read |
| Listen streams and the change bus | `sajha/core/mcp_modern.py`, `sajha/core/change_bus.py` | Stream hints on every worker and both eras |
| Tasks | `sajha/core/mcp_tasks.py` (`RemoteTask`, `register_remote_handler`) | A watch task that follows a durable record, not a coroutine |
| Signed client-held state | `sajha/core/mcp_mrtr.py` | The model for the signed cursor |
| State store, leases, worker heartbeats | `sajha/core/state/`, `sajha/core/state/lease.py` ([Scaling and State](Scaling%20and%20State.md)) | Subscription and watch records, counters, the source lease, wake-ups between workers |
| Workflows | `sajha/workflows/service.py` (`start_run` with an idempotency key) ([Workflows](Workflows.md)) | Where a fired watch hands off |
| Policy, approvals, redaction | `sajha/policy/engine.py`, `sajha/policy/approvals.py`, `sajha/policy/redact.py` ([Policy and Audit](Policy%20and%20Audit.md)) | Governance of open and of every read |
| Audit chain and SIEM export | `sajha/audit/chain.py`, `sajha/audit/tool_calls.py`, `sajha/audit/sinks.py` | Evidence of what a caller was given |
| Data connectors | `sajha/connectors/` ([Data Connectors](Data%20Connectors.md)) | Connection records, secret references, masking and the admin page, extended with broker kinds |
| Federation subscriptions | `sajha/federation/manager.py` (`watch`, `release`) ([Federation](Federation.md)) | A proxied server's `resources/updated` as a stream source |
| System notices | `sajha/notices/` ([System Notices](System%20Notices.md)) | Saying why streams are off, a source is down or a topic lags |

Built for streaming: the ordered log of the state store (section 4), the stream service
(`sajha/streams/service.py`), the Kafka connection kind (`sajha/connectors/broker.py`) and its
source, and the watch task handler (`WatchTaskHandler` in `sajha/streams/watches.py`). Still
missing: a way for a registry tool to wait without holding a thread (a waiting read holds one;
section 5 caps them).

---

## 3. The tool contract

A streaming tool is an ordinary registry tool with one more config block, in the style of
`llm`, `execution` and `_meta.ui`; section 1A has a complete example and says how it is
loaded. There is no parallel registry. The `stream` block is declarative: `source` (the kind,
or a dotted `implementation`, and that kind's settings), `key` (the arguments that name the
topic), `key_field` (the event field the state view is keyed by), `event_schema`, `conflate`,
`modes`, `default_mode` (the mode a call without `mode` gets, when it is offered; otherwise state
for a keyed stream, else digest), `retention`, `read` limits, `digest` fields and `ttl`, plus `topic` (the base name an
administrator manages; a template over the key arguments such as `"orders/{topic}"`) and `mask`
(field paths replaced before storage). `conflate: {key, interval_ms}` keeps only the latest event per
key per interval (Glossary, Conflation): the first event for a key in an interval is stored at once,
later ones replace each other in a pending slot that is stored when the interval ends, on the
source's own thread; events without the key pass through; `sajha_stream_events_conflated_total`
counts what was dropped.

Rules:

- **Calling the streaming tool is "open".** It validates arguments, joins the topic, creates a
  subscription and returns the handle with a first result. One call gives a useful answer.
- **A few shared tools do the rest**, so the catalog does not grow with every feed:

  ```
  sajha_stream_read           next result for a subscription, from a cursor
  sajha_stream_close          end a subscription
  sajha_stream_list           the caller's open subscriptions
  sajha_stream_list_sources   the streaming tools and topics the caller may use
  sajha_stream_describe       schema, key, retention, modes the caller may use (and why not), freshness
  sajha_stream_watch          arm, list, pause or delete a watch
  sajha_stream_sql            one read-only SELECT over a subscription's window (section 9; planned)
  ```

  Descriptions state the order: list, describe, then open.
- **Bounds are mandatory.** A `stream` block without `retention` and `read.max_events` and
  `read.max_bytes` does not load (`validate_block` in `sajha/streams/tool.py`; the tool is listed
  among the tool errors with the reason), and no value may exceed the limits in configuration
  (section 10).
- **Reading never changes the source.** Every streaming tool must declare `readOnlyHint: true`
  or it does not load; a test against a real broker proves the broker is unchanged after reads.
- **No output cache.** A streaming tool with `cache_ttl` does not load.
- **Delivery is at-least-once, ordered per topic.** Events carry a sequence number, the
  source time, the ingest time, the source's id when it has one, and the data.

### Source kinds

| Kind | What it does | Notes |
|---|---|---|
| internal | SAJHA's own change events from the change bus, every worker's: tool and prompt catalog changes, resources and resource updates (`stream.source.kinds`, `uri_prefix`); stream hints themselves are never streamed | No external dependency. Workflow runs, notices and tool health as events are planned |
| poll | Calls an existing request/response tool on an interval and turns new items into events, by an id path (`tool`, `interval_seconds`, `items`, `id`, `time`, `arguments`) | Runs the tool through its normal path as the service identity `service:streams`, allowed that one tool only, so its outbound guard, credentials, breaker, rate limit and audit apply; the interval is never below `streams.sources.poll.min_interval_seconds` and respects the provider's terms ([Open Data Tools](Open%20Data%20Tools.md)). A proxied tool (another server's) is refused. Opening a poll stream needs access to the wrapped tool too |
| kafka | A broker topic, through a connection in Data Connectors: the subscription's `topic` argument (`topic_argument`), or one fixed `topic` (a tool over one topic, as the Stream creator writes); optionally `start`, decoder chains and `key_from` | The generic broker source over the Kafka driver (`sajha/streams/sources/broker.py`); sections 8 and 16 |
| activemq | An ActiveMQ topic or queue (`topic/<name>`, `queue/<name>`), through a connection in Data Connectors, as `kafka`; optionally also a `selector` | The generic broker source over the ActiveMQ driver (`sajha/streams/sources/activemq.py`): a topic through a non-durable subscription from now, a queue browsed while someone reads, never consumed; section 16.5 |
| pulsar (planned) | A Pulsar topic, the same way | Section 8 |
| change_feed | A table (or one read-only `SELECT`) of a SQL connection in Data Connectors, polled by a high-water-mark column: each poll reads the rows past the stored mark, ordered by the mark and the key, and emits each as an event keyed by the key column (`connection`, `table` or `query`, `watermark`, `key`, `columns`, `interval_seconds`, `batch`, `start`: `now` or `beginning`; `sajha/streams/sources/change_feed.py`) | Through the connection's own path: the table allowlist, the read-only statement guard, its row, byte and time caps, its masking (the watermark and key columns may not be masked), its audit and metrics. No triggers, no DDL, no writes: inserts and updates that move the mark are seen, deletes are not. The mark is the source's stored position, so a new lease holder resumes. The interval is never below `streams.sources.change_feed.min_interval_seconds`; the connection's `stream` tool switch turns it off for that connection. [Data Connectors](Data%20Connectors.md) §8A |
| federated | A proxied MCP server's resource (`uri`: `sajha-federation://...`): SAJHA subscribes at the upstream when it offers `resources.subscribe`, and on each update (and every `interval_seconds`, default 300) reads the resource and appends an event when its content changed (`sajha/streams/sources/federated.py`) | Only an approved resource is read; the upstream's shared identity is used (per-user credential modes are not offered: the topic is shared); needs `federation.enabled` |

Each kind is a class derived from the source base class and registered under its kind name;
the built-in kinds are registered by the same call a plugin's source uses (section 1A). The base
class asks little of a source: start from a stored position, emit events, report its health,
stop when told.

---

## 4. The stream event log

The state store has ordered-log operations (append with a maximum length, a maximum age and a
TTL, read after a sequence number, bounds, delete), implemented on every backend:

| `state.backend` | Log | Meaning |
|---|---|---|
| `memory` | A bounded deque per topic in the process | One worker. Streams are per process; start-up says so in the log and the Streams overview shows it |
| `redis` | A Redis stream per topic (`XADD` with an exact `MAXLEN`, entry ids `0-<seq>`, age trimmed in the same Lua script, a sequence counter kept in a hash), with a key expiry | Several workers and hosts |
| `database` | Two tables: `sajha_state_logs`, one counter row per topic (last sequence number, expiry, maximum age), and `sajha_state_log_events`, the retained events keyed by topic and sequence number | Several workers on one host (SQLite) or several hosts (PostgreSQL); waiting reads on other workers wake up one poll interval late (below) |

The operations are `log_append`, `log_append_many`, `log_read`, `log_bounds` and `log_delete` on
`StateStore` (`sajha/core/state/base.py`; `supports_log` says whether a store has them). They
answer the same on every backend, which `tests/test_stream_log.py` checks call by call: sequence
numbers start at 1 and only grow while the log exists, even after trimming; the maximum length is
exact; an append drops events older than the maximum age, and a read with a maximum age skips them
even before an append trims them; the whole log, counter included, expires `ttl` seconds after its
last append, after which the next append starts again at 1 (readers see a `log_reset` gap).

**The database log.** An append is one short transaction on the store's own connection pool. Its
first statement moves the topic's counter row (`UPDATE sajha_state_logs SET last_seq = last_seq + n`),
so two workers appending to one topic take turns there: the row lock on PostgreSQL, the database
write lock on SQLite. In the same transaction it inserts the events (a batch from
`log_append_many` is one multi-row insert, and events a batch would trim at once are never written)
and deletes what falls outside the maximum length and age. A missing or expired log is created or
reset in the same way; a lost race to create it is retried. Reads and bounds are single queries.
No connection is held between calls or while a read waits.

**The janitor.** Expired logs and idle logs whose events have aged out are not touched by any append,
so the database store's expiry sweep (at most every 30 seconds per process, run from state writes and
log appends, as for expired keys) also tends the logs: it deletes up to 100 expired logs (counter and
events) and trims up to 100 idle logs by age per pass. Each log is its own transaction that re-checks
the condition under the counter row's lock, so an append that revives a log always wins. On
`memory` and `redis` aged events of an idle log stay until the next append (reads already skip
them); on `database` the janitor may remove them first, which a reader behind them sees as a
`retention` gap, as it would after the next append.

**Wake-ups one poll interval late.** An append wakes waiting reads on its own worker at once. Other
workers learn of it through the `streams.wake` channel, which on `database` is the polled
`sajha_state_events` table: a read waiting on another worker returns up to one
`state.database.poll_interval_ms` (500 ms by default, at least 50) after the append. A waiting read
also re-checks the log at least once a second, whatever the channel does.

**Schema.** Both tables are in `db/scripts/<dialect>/schema.sql`. SQLite creates them; on PostgreSQL
the operator applies them as every schema change ([Database Setup](../getting-started/Database%20Setup.md)).

**When streams stay off.** When `streams.enabled` is true but the state store has no usable log (the
`database` backend on a database whose schema predates the log tables, for instance a separate
`state.database.url` database or one started under `db.schema_check: warn`):

- the server starts normally and everything else runs as before;
- the streaming subsystem does not start: no source runs, no streaming tool and no read, watch
  or SQL tool is registered, so a model is never offered a tool that cannot work;
- the two discovery tools stay registered and answer with `available: false` and the reason;
- the warning notice `streams.backend_unsupported` is raised for administrators with the reason
  (the missing tables and the command that applies the schema file), and links to the Streams
  overview, which shows the same reason in place of its tables;
- `/health` reports the streams state as `unavailable` with the reason.

The same "off with a reason" behaviour applies when streams are enabled on a shared backend
(`redis` or `database`) without a cursor secret (section 5).

**Everything expires.** Nothing in the streaming subsystem is kept without a time limit:

| Thing | Bounded by |
|---|---|
| Log events | maximum length, maximum age, and a topic idle TTL after which the whole log is deleted |
| State view entries | a per-key TTL and a maximum number of keys; deleted with the topic |
| Subscriptions | an idle TTL since the last read and an absolute maximum lifetime |
| Cursors | a maximum age, checked from the issue time inside the signed cursor |
| Watches | a TTL, a maximum number of fires, and a bounded fire history |
| Source leases | the lease TTL, renewed while the holder works |
| Counters, hints, wake-ups | their window or period |

A Redis restart or a lost process therefore loses retained events (on `database` they survive both), and readers are told so
with a gap (section 5), never silently.

**Rate envelope.** The target is agent-rate data: after conflation, ones to tens of events a
second per topic and hundreds of topics, not a tick plant. The measured envelope (`tools/bench/
bench_streams.py`) is in [Scaling and State](Scaling%20and%20State.md#streaming-tools) §9: thousands of
events a second per worker on `redis`, tens of thousands on `memory`, hundreds one at a time and
thousands in batches on `database`, so the design target is met with room. On `redis` a batch of events
is appended in one pipelined round trip and on `database` in one transaction (`log_append_many`).

**One source per topic.** Exactly one worker runs a topic's source, holding a renewing lease
(the state store's `lease_claim` and `lease_renew` on `stream:src:<topic>`), as the SAJHA Net
gossip agent does. Any worker serves reads. If the holder dies, the lease lapses within one TTL
(`streams.sources.lease_ttl_seconds`) and another worker resumes from the stored source position
(`stream:pos:<topic>`): a poll source from the ids it has seen, a Kafka source from its stored
offsets. A source starts on the first subscription or watch and stops
`streams.sources.linger_seconds` after the last one ends; a materialized topic's source runs with
no reader. Each worker's ticker (`sajha-streams`) renews its leases, starts sources for topics
nobody runs and reaps idle subscriptions with an audit record.

---

## 5. Lifecycle

```
open      streaming tool call   policy at open; topic joined; subscription record with a TTL
                                returns stream_id, cursor, expires_at, first result
read      sajha_stream_read     cursor verified; access and policy re-checked; optional bounded wait
                                returns cursor, result, stop_reason, lag, gap
watch     sajha_stream_watch    durable watch record; optional task; optional workflow hand-off
close     sajha_stream_close    subscription removed; totals audited
expire    reaper                idle or maximum lifetime passed: closed with reason ttl
```

- **Cursor.** Opaque and signed (HMAC, as MRTR state is): topic, sequence number (or
  per-partition offsets for a peek read), owner, issue time. The secret must be the same on
  every worker; with `redis` or `database` and no secret configured, streams stay off with the notice
  `streams.cursor_secret_missing`. A tampered, expired or foreign cursor is a tool error.
- **Start position** is a tagged union: now (the default), earliest retained, a duration back,
  a timestamp, the last N events (`start`: `now`, `earliest`, `{seconds_back}`, `{time}`,
  `{last}`); a partition offset for broker sources is planned.
- **Read modes.** `events` (raw, bounded); `digest` (window aggregates: count, first, last,
  min, max, mean, sum, change, OHLC, top-k, distinct, over tumbling windows or "since the
  cursor"); `state` (the latest event per key, with `filter`, `fields`, `order_by` and a
  mandatory `max_rows` under a hard cap). `state` is the default for keyed topics, `digest`
  for the rest. `filter` uses the policy condition grammar
  ([Policy and Audit](Policy%20and%20Audit.md#33-conditions)) in every mode.
- **Byte budgets.** A cap per event and per result. An oversized value is cut with a marker
  that states its original size; a result that reaches its byte cap stops there with a cursor
  at the first event not returned.
- **Stop reason.** Every result says why it ended: `max_events`, `max_rows`, `max_bytes`,
  `wait_elapsed`, `caught_up`, `gap`, `source_error` or `cancelled`. A partial batch is never
  returned as a plain success.
- **Resume.** There is nothing to resume at transport level in either era. The client calls
  read again with its last cursor, on any worker. If the cursor is older than retention, the
  result carries a gap (the missed range and the reason) and a cursor at the oldest retained
  event.
- **Backpressure.** A slow consumer never slows the source. The log is the buffer, retention
  is the bound, and the price of slowness is a reported gap.
- **Long-poll.** `wait_ms` holds a read until an event arrives, the wait ends or the call is
  cancelled (closing the response stream, `notifications/cancelled`, or `tasks/cancel`). The
  wait is capped, the number of waiting reads per worker is capped, and it sends progress
  heartbeats every few seconds. Past the cap a read returns at once with `retry_after_ms`. Another
  worker's append wakes a waiting read through the state store's pub/sub (`streams.wake`), and a
  waiting read also rechecks the log every second.

### The two eras

| | 2026-07-28 | 2025-11-25 | REST, stdio | A2A |
|---|---|---|---|---|
| Open, read, close, watch | `tools/call` | `tools/call` | the tool-execute endpoint, `tools/call` | `message/send` or `message/stream` |
| Read position | the cursor, in arguments | the same | the same | the same |
| Liveness while waiting | SSE answer with progress | SSE answer or the session stream | none: keep waits short | `message/stream`: progress as `working` status updates |
| Stream hint | `subscriptions/listen` with `resourceSubscriptions` | `resources/subscribe` and the session's `GET /mcp` stream, on the same worker | stdio: notification lines; REST: none | none |
| Watch as a task | yes (tasks extension) | a watch id to poll | a watch id | yes: the A2A task, with streaming events and push notifications |
| Resume | read again with the cursor | the same | the same | the same; `tasks/resubscribe` for a task |

The data path is identical everywhere. A client that uses no hint and no task is still
correct.

### Hints

New events publish a `resources/updated` for the topic's URI (`sajha://streams/topics/<topic>`)
on the change bus, at most once per `streams.hints.min_interval_ms` per topic; a fire publishes
one for the watch's (`sajha://streams/watches/<id>`).

These are MCP resources (`sajha/streams/resources.py`), never cached (`ttlMs: 0`, private), and
"not found" for anyone who may not see them: `sajha://streams/subscriptions/<stream_id>` (the
owner's subscription: tool, topic, mode, cursor position, head, lag, counts, expiry; owner or
administrator), `sajha://streams/watches/<id>` (state, condition, fires, recent fires; owner or
administrator) and `sajha://streams/topics/<topic>` (retained events, head, last event, whether a
source runs, the caller's own subscriptions; anyone who may call the topic's streaming tool; never
event data). `resources/list` lists the caller's own open subscriptions and armed watches, and
`resources/templates/list` the three templates. Data still comes only from `sajha_stream_read`. The change bus then reaches listen streams, session streams
and workflow event triggers on every worker. Hints are coalesced and may be late: no test of
correctness relies on one.

---

## 6. Watches

A watch (`sajha_stream_watch`, `sajha/streams/watches.py`) names a streaming tool and its
arguments, a condition and what to do when it fires. Conditions use the policy condition grammar:
`{on: event, match: {...}}` fires on an event whose data matches; `{on: digest, field, aggregate,
window_seconds, hold_seconds, match: {value: {...}}}` fires when an aggregate (count, min, max,
mean, sum, change, first, last, distinct) over the last window matches and keeps matching for
`hold_seconds`. Actions: `create`, `list`, `get`, `pause`, `resume`, `delete`.

- It is evaluated on the worker that holds the topic's source lease, as events arrive, so it
  survives the caller, the connection and a worker restart.
- Fire actions, idempotent per fire: record the fire in a bounded history (with the hit); publish
  a stream hint; and, when `workflow` is given and `streams.watches.workflow_handoff` is on, start
  that workflow (`WorkflowService.start_run`, trigger type `event`, trigger id the watch, an
  idempotency key per fire), whose steps then run under workflow identity and policy. A watch may
  start only a workflow its owner owns (an administrator, any).
- A watch keeps its topic alive: its source runs while the watch is armed.
- **As an MCP task.** `sajha_stream_watch` declares `execution.taskSupport: optional`. Armed by a
  2026-07-28 client that declares the tasks extension, the call answers with a task that follows
  the watch's durable record through the remote-task mechanism of `sajha/core/mcp_tasks.py`
  (`WatchTaskHandler`, kind `stream_watch`), so it is never reaped as orphaned and survives a worker
  restart with a durable task store: `working` while armed or paused, `completed` with the fire
  when it first fires (or with `fired: false` when it expires first), `cancelled` when the watch is
  deleted. `tasks/cancel` deletes the watch. Other clients get a watch id and poll `get` or listen
  for the hint.
- **As an A2A task.** Armed through `/a2a` (`message/send` or `message/stream` running
  `sajha_stream_watch`), the watch records the A2A task (`a2a_task_id`) and the task records the
  watch (`metadata["sajha.watch_id"]`), as `sajha/a2a/watches.py` describes. The task stays
  `working` while the watch is armed or paused. How fires reach the task is
  `a2a.watches.fire_mode`, read when the watch is armed and kept on its record:
  - `first` (the default): the first fire, on whichever worker evaluates it, adds an artifact
    named `watch fire` with the fire record and completes the task, as for an MCP task; the fire
    goes out as an `artifact-update` and a final `status-update` on the task's stream
    (`message/stream`, `tasks/resubscribe`) and as a push notification to the task's registered
    webhooks (signed, retried, audited). Later fires of a watch with `max_fires` above one stay on
    the watch (`get`, the hint).
  - `each`: every fire adds its own artifact (`watch-<id>-fire-<n>`) with an `artifact-update`
    event, a non-final `status-update` and a push of the Task, and the task stays `working`; the
    fire that reaches `max_fires` completes it, an expiry completes it with the number of fires
    (`watch expired`, `fires: N`), `tasks/cancel` cancels it. One task, several artifacts, one
    final status: the A2A 0.3.0 shape of a long-running task with several results.

  Either way, a watch that expired completes the task (with `fired: false` when it never fired),
  and one deleted another way cancels it, when the task is next read or an event reaches the
  expired watch; a fire whose task update was lost with its worker is added then (in `each` mode,
  once it is older than 30 s). A2A `tasks/cancel` deletes the watch. Push retries are durable
  (`a2a.push.durable_retries`): a retry is a queued record in the state store that one worker
  claims when due, so it survives the worker that queued it. The methods and the push are in the
  [API Reference](../protocol/API%20Reference.md#a2a-discovery-a2a_routespy).
- A watch is a standing side effect: the watch tool is not read-only, policy can require
  approval for a workflow hand-off, the number of fires defaults to one, a cooldown is
  required above that, and every watch has a TTL.
- Workflow hand-off has its own switch and is off by default (section 10).

---

## 7. Governance

Reads are tool calls, so the existing choke point applies. The additions:

| Concern | Rule |
|---|---|
| Access | Tool access on the streaming tool at open. Every read re-checks that the owner may still call it and that no policy now denies it; a revoked role closes the subscription at the next read |
| Approval | `require_approval` on a streaming tool is asked once, at open, and covers the subscription's lifetime within its maximum TTL. This holds by construction: reads run `sajha_stream_read`, never the streaming tool, so no grant bound to a subscription is needed. Approval rules on `sajha_stream_read` itself apply to every read |
| Obligations | A `stream` obligation on policy rules ([Policy and Audit](Policy%20and%20Audit.md) §3.2): `max_lifetime` (caps the subscription's lifetime), `max_events_per_read` (caps events and rows in every result), `min_window_seconds` (the smallest digest window a read may ask for), `modes` (the read modes allowed, for example digest and state only for the sources `ask` and `openai_api`) and `max_subscriptions` (open subscriptions per caller to the matched streaming tools). Applied at open and on every read, on top of the `streams.limits.*` and `streams.ttl.*` settings |
| Redaction and masking | Output redaction and screening run on the open result under the streaming tool's name and on every read result under `sajha_stream_read`'s. A connection's masking rules (and a tool's `stream.mask`) apply per event, by field path, before the event enters the log, so no reader ever sees the raw value |
| Rate and quota | Opens and reads are tool calls, under the existing policy rate limits and quotas; subscriptions are capped per user and per server. Metering of events per caller per day is planned |
| Audit | Open and close are always recorded, with totals and a transcript digest of the ranges served. Reads are ordinary `tool.call` records under the existing volume control. Watch create, pause, fire and delete, and every admin action in section 11, are always recorded |
| Replay store | Counts and ranges only, never payloads (`_replay_result` in `sajha/tools/base_mcp_tool.py`) |
| Logs | Event payloads are never logged |
| Circuit breaker | A failing source is reported in results (`source: {ok: false, error}`, and `stop_reason: source_error` when nothing else came); reads of retained data still work. A poll source's wrapped tool keeps its own breaker. A bad cursor is the caller's error |
| Notices | `streams.source_down:<topic>` (a source failing for a minute; cleared when it recovers), `streams.lag:<topic>` (a reader past 80% of the topic's retention behind its head; cleared when none is) and the two "off with a reason" notices of section 4 ([System Notices](System%20Notices.md)) |
| Observability | Every open and read is a tool call, so it gets the `sajha_tool_*` metrics, a span and a usage-ledger row like any tool; the `sajha_stream_*` families ([Observability](Observability.md); `sajha/streams/metrics.py`) count events, conflation, results by mode and stop reason, gaps, waits, watch fires and source errors, labelled by streaming tool, never by topic or user |
| Lint | `stream-config` reports every problem with a streaming tool config the loader refused, and `stream-held` a config the settings hold back ([Tool Quality](Tool%20Quality.md)) |
| SAJHA Net | Off by default: no stream tool in any net catalog and every stream call forwarded from another instance refused. With `sajhanet.streams.*` on, a streaming tool is offered only by an exact export rule with `streams: true`, to peers that list `streams`; both ends govern every read; the shared stream tools are never exported (section 15) |

---

## 8. Kafka and Pulsar

Broker access is a connection kind in Data Connectors, not a second configuration: the
connection record, secret references, masking rules and the admin page are the ones in
`sajha/connectors/`. The `kafka` kind is built on the broker abstraction of section 16 (its driver
`sajha/streams/brokers/kafka.py`, library `confluent-kafka`, imported only when used; its options,
authentication profiles and Kafka-compatible platforms are in section 16.5); the `activemq` kind
(ActiveMQ Classic and Artemis, topics and browsed queues) has the same tools and contract, with the
differences section 16.5 gives; `pulsar` is planned. The record's fields are in
[Data Connectors](Data%20Connectors.md) section 9.1; this guide owns the stream contract.

- **Generated tools per connection**, named like the SQL connectors' tools:
  `<id>__list_topics`, `<id>__describe_topic` (partitions with their low and high offsets, the
  message count, whether the topic's stream is enabled and materialized, its destination URI, its
  decoder chains, and the lag of SAJHA's stream per partition once one has read it) and `<id>__stream` (a
  streaming tool with `"topic": "<id>/{topic}"`, so each broker topic is its own topic to
  administer, keyed by the message key for the state view). The stream tool is held back while
  `streams.sources.<kind>.enabled` (`kafka`, `activemq`) is off.
- **Topic allowlist.** A connection exposes only the topics `allow.topics` names (nothing until
  one is named; never a broker-internal `__` topic), and a topic is served only after an
  administrator enables it (section 11).
- **Peek read** (the default): the topic's source runs only while someone reads or watches it.
  On first start it reads the last messages of each partition (up to the topic's retention, at
  most 500), then follows the head; it stops a linger time after the last reader. A
  per-read seek with no log at all is not built. The connection option `start` (`now`, `earliest`,
  `last:N`, `seconds:S`, `time:T`) replaces that first start for peek and materialized topics alike.
- **Materialized topic** (an administrator's mark): the source runs with no reader, from the
  earliest offset, and keeps the state view, so `state`, `digest`, watches and hints cover the
  topic. The topic is then read once with the connection's identity, and who may see it is
  decided by SAJHA's roles and policy, not by the broker's ACLs per reader.
- **Never mutating.** Partitions are assigned by hand (no consumer-group membership), the group
  id is throwaway, auto-commit and offset storing are off, nothing is ever committed; offsets
  live in the stream's stored position. Messages of aborted transactions are not shown
  (`read_committed`, the default; section 16.5). The broker test bench checks after every test against a
  real broker that no group of SAJHA's exists and no offset was committed (section 16.7). For Pulsar
  (planned): a non-durable reader with no acknowledgement.
- **Decoding** goes through the decoder registry (section 16.6): keys and values each through a
  decoder chain, by default `confluent, json, text, binary`. A key or value in the Schema Registry wire
  format is decoded through the connection's registry (`options.schema_registry_url`, basic auth with
  `options.schema_registry_user` and `secrets.schema_registry_password`): Avro (with `fastavro`), JSON
  Schema and Protobuf; schemas are fetched by id once per process. A missing registry or an unknown id
  give a size-marked stub `{"_encoded": "schema-registry", "schema_id", ...}` with the reason. Anything
  else becomes JSON when it is JSON, else text, else a size-marked stub. A connection or topic can name
  another chain, for example Protobuf with a fixed descriptor. `<id>__describe_topic` shows the topic's
  key and value schemas (subjects `<topic>-key` and `<topic>-value`).
- **Events** carry `key`, `value` (masked), `partition`, `offset` and `timestamp`; `headers` (masked)
  when the message has any; `"tombstone": true` for a message with no value, which removes its key
  from the state view; and `_decoded_by` when the key or value was not plain JSON or text (section 16.5).

**Proxying a vendor's own MCP server.** A team can also put a streaming vendor's MCP server behind
SAJHA as a proxied server ([Federation](Federation.md)), so its tools run under SAJHA's access
rules, policy, approvals, redaction and audit. The recipe:

- `config/mcp_servers/16_streaming_vendors.json.example`: Confluent's `mcp-confluent` (by `npx`,
  with its own `config.yaml` set to `read_only: true`), StreamNative's `snmcp` (`stdio
  --read-only`, which drops its consume tool because it can commit offsets) and Lenses'
  `lenses-mcp` (by `uv`), each disabled until configured and narrowed by `tools` globs to its read
  tools.
- `config/policies/example-streaming-vendors.yaml` (disabled): only a `SELECT` may reach Lenses'
  `execute_sql` (Lenses has no read-only mode and its SQL accepts `INSERT` and `DELETE`); any vendor
  tool without `readOnlyHint` waits for the caller's approval; message samples and SQL rows are
  redacted for emails, phone numbers and cards, rate-limited and given a daily quota per caller.
- `tests/test_streams_vendors.py` checks the template and, with the policy switched on, each of
  those rules against stand-ins with the vendors' tool names. The vendors' servers themselves are
  not started by the tests; they need their platforms.

---

## 9. SQL over a window

`sajha_stream_sql {stream_id, sql, max_rows}` (`sajha/streams/sql.py`) runs one read-only `SELECT`
over the caller's own subscription: its retained events (at most 10000) as the table `events` (`seq`,
`ingest`, `event_time`, `event_id`, one column per top-level scalar field, DOUBLE for numbers and
VARCHAR otherwise, and `data` as JSON text) and its state view as `state` (`key`, `seq`, `ingest`, the
same field columns, `data`). Each query gets a fresh in-memory DuckDB with external access off and the
configuration locked, behind the Data Connectors statement guard (`sajha/connectors/guard.py`: one
statement; no DDL, DML, `COPY`, file, network or system functions; only those two tables), with a row cap
(`streams.sql.max_rows`), the byte cap of every result and a time limit (`streams.sql.timeout_seconds`;
an overrunning query is interrupted). Aggregates, `GROUP BY` and window functions are allowed. Events
were masked before they were stored, so masked values stay masked. It is a query over a bounded snapshot,
not continuous stream processing, and its description says so. Off by default (`streams.sql.enabled`);
the same access re-check as a read applies.

---

## 10. Configuration

Every key, its default and whether it needs a restart is in the
[Configuration Reference](../getting-started/Configuration%20Reference.md#streaming-tools); the
shipped values are in `config/application.yml` under `streams:`. Keys resolve through
`sajha/core/config.py::_get` (environment `SAJHA_STREAMS_...`, then the file, then the default),
read through `sajha/streams/settings.py`, whose `SPEC` lists each key with its kind. The values
are starting points until the benchmark confirms them.

**Rules.**

- With `streams.enabled: false` nothing of the subsystem is registered or started, and the
  console pages say streams are off.
- Each feature switch removes that feature completely: a disabled source kind registers no
  tool of that kind; a disabled mode is refused with a reason and left out of
  `sajha_stream_describe`; with watches off the watch tool is not registered; with long-poll
  off, `wait_ms` is treated as zero; with hints off none is published.
- **Configuration is the ceiling.** The Settings page can switch a feature off (a `switch`
  key), lower a `max` limit or raise a `min` limit, and restore it, at runtime, on every worker.
  It can never enable a feature or loosen a limit beyond what configuration (or the
  environment) says; `streams.settings` refuses it with the reason.
- **Runtime changes** are records kept through the storage backend under `streams.records_dir`
  (`settings.json` for the overrides, `topics.json` for the topic records: enabled, retention
  and idle TTL within the ceilings, the materialize mark), announced on the state store
  (`streams.settings`, `streams.topics`) so every worker applies them at once; a settings change
  re-applies the registry gate on every worker.
- **Needs a restart:** `streams.enabled`, `streams.cursor_secret`, `streams.records_dir` and
  `streams.sources.lease_ttl_seconds`, and `state.backend`. Everything else is read live.

---

## 11. Console

"Streams" in the Admin menu's Operations column. The pages follow the existing admin pages:
routes in `sajha/routes/streams_routes.py` that depend on `require_admin`, JSON actions that
return `{success, error}` and record a configuration-change audit event, the page's CSRF token
for cookie callers, the shared sub-navigation `admin/_streams_subnav.html`, and one entry per page
in `PAGE_HELP` (`sajha/web/page_help.py`). The routes are in the
[API Reference](../protocol/API%20Reference.md) section 4.21a.

| Page | Route | Endpoint name |
|---|---|---|
| Streams overview | `/admin/streams` | `admin_streams_page` |
| Topics | `/admin/streams/topics` (`?connection=<id>` narrows to one broker connection) | `admin_streams_topics_page` |
| Subscriptions | `/admin/streams/subscriptions` | `admin_streams_subscriptions_page` |
| Watches | `/admin/streams/watches` | `admin_streams_watches_page` |
| Settings | `/admin/streams/settings` | `admin_streams_settings_page` |

| Page | Shows | Actions (each audited) |
|---|---|---|
| Streams overview | Enabled state and, when off, the reason; the backend and whether streams are per process; counts; live topics with source kind, the worker holding the source lease, retained events, time since the last event, subscribers and source health; open notices | none |
| Topics | Every topic of every streaming tool, every topic with a record, and every live one: enabled, peek or materialized, retention and idle TTL against the ceilings, size; for a broker topic whose source runs on this worker, its decoder chains and lag by partition, and the decode failures this worker counted; templated tools (a broker connection's `<id>/{topic}`) with a form to enable a topic by name | Enable or disable; change retention and TTL; set or clear the materialize mark; purge the log |
| Subscriptions | Who holds each, its origin (this server, or the instance of a SAJHA Net it was opened from, with the home's handle), its tool, topic and mode, the policy source it was opened from, age, idle time, cursor position against the head, reads, events and bytes served; and the remote handles this server's users hold at other instances (section 15) | Force-close, with a reason the owner sees at the next read (a home ends a remote stream so closed) |
| Watches | Owner (and, for a watch armed through SAJHA Net, the instance it was armed from), condition, state (armed, paused, fired, expired), fires, what it hands off to, expiry; the fire history of one | Pause, resume, delete |
| Settings | Every feature switch and limit: the configured value, where it came from (environment, file, default), the runtime override and the effective value; which keys need a restart | Switch off or lower, and restore, within the configured ceiling |
| Data connectors (existing page, `sajha/web/templates/admin/connectors.html`) | The `kafka` kind in its Kinds list with whether `confluent-kafka` is installed; for it the form asks for bootstrap servers, SASL user and password reference, allowed topics and masking by field, and shows the driver's other options (authentication profile, TLS, registry, decoding, reading) generated from its declaration (section 16.4); Browse lists topics, describe shows one | Save, test, delete as today; "Manage in Streams" opens the Topics page filtered to the connection |

A signed-in user who is not an administrator manages only their own subscriptions and
watches, through the stream tools.

---

## 12. How agents use streams

- **Token budget first.** Results default to the state view or a digest; raw events are an
  explicit choice. Every result is capped in bytes (section 5), Ask SAJHA cuts any tool result
  at its own limit (`ai.ask.max_result_chars`), and every result is self-describing: as-of time,
  window, sequence range, lag, stop reason, gap, expiry.
- **One-shot.** Most questions need one call: opening a stream returns the current state or
  a digest.
- **Subscribe, then read with a cursor.** For work that spans several turns. The cursor is
  passed back unchanged; after a reconnect, a client restart or a worker change the same read
  continues.
- **Summarise on the server.** Ask for windows and compare digests; do not scan batches.
- **Wake me when.** A model should not poll for an hour. It arms a watch and ends its turn.
  The client polls the watch (`get`) or listens for its hint; or the watch starts a workflow,
  which can call tools, ask Ask SAJHA, wait for a person and deliver its output. A 2026-07-28
  client with the tasks extension can instead follow the watch as an MCP task, and an A2A agent
  as an A2A task that streams and pushes the fire to its webhook (section 6).
- **Model-sized results.** When the caller is a model (the policy source `ask` or `openai_api`), a
  result holds at most 50 events or rows and fits Ask SAJHA's `ai.ask.max_result_chars`, and a read
  waits at most 5 s: a model's run has a time budget, and a longer wait is what a watch is for
  (`_model_defaults` in `sajha/streams/service.py`).
- **Ask SAJHA** runs inside its step, call and time limits
  ([Intelligence Layer](Intelligence%20Layer.md)), so it reads state and digests in one call
  and, for a monitoring request, proposes a watch through its existing confirmation for
  tools that are not read-only (the watch tool is not read-only). The shipped `streams` planner
  (`config/planners/streams.yaml`, [Planner Reference](Planner%20Reference.md) §13.22) is the
  worked example: a read never offers the watch tool and opens the cheapest mode that answers,
  and a request to be told later asks the caller to confirm before a watch is armed. Its eval
  set, `config/evals/streams.yaml`, runs offline on the mock model
  ([Tool Quality](Tool%20Quality.md) §5).

```
-> tools/call hazards_earthquakes_stream {"min_magnitude": 5, "mode": "events"}
<- {"stream_id": "st_M3x9", "cursor": "c1.AAA", "events": [], "stop_reason": "caught_up"}

-> tools/call sajha_stream_read {"stream_id": "st_M3x9", "cursor": "c1.AAA", "wait_ms": 15000}
<- {"cursor": "c1.AAB", "events": [{"seq": 412, "data": {"magnitude": 5.6}}],
    "stop_reason": "caught_up", "lag": 0}
```

---

## 13. Limits of this design

- Not push, except a watch's fire: reading events has the latency of the poll interval or the
  long-poll wait; a fire reaches an A2A agent's webhook (section 6).
- `memory` is one worker; on `database` a waiting read on another worker wakes up one poll
  interval late, and each append is a committed transaction (section 4).
- Retained events do not survive a Redis restart or, on `memory`, the process.
- At-least-once, with explicit gaps; no exactly-once.
- A waiting read holds a worker thread; the caps in section 10 bound it.
- No continuous stream processing, no broker administration, no produce to a topic.
- No freshness or throughput parity with a managed streaming platform is claimed.
- Across SAJHA Net (section 15): no hints, no SQL over a remote window, no re-export or bridges, no
  sponsored servers; a watch fire reaches the home within about one follow interval; the wrapped
  cursor protects integrity, not secrecy.
- A poll source never wraps another server's tool (a SAJHA Net or proxied server's tool).
- Not yet built: formats beyond Avro, JSON Schema, Protobuf, JSON and text, and the parts of ActiveMQ
  section 16.5 lists as not built (section 16). Of the Kafka-compatible platforms only Apache Kafka
  itself is verified (section 16.5).
- A session's stream hints need its `GET /mcp` stream on the worker that took the
  subscription, as for every resource subscription on that era.

---

## 14. Tests

- `tests/test_stream_log.py`: the log operations on `memory`, fakeredis, a real Redis, the
  `database` backend on SQLite and on PostgreSQL (`SAJHA_TEST_PG_URL`) (sequence numbers, reads
  after a sequence, trimming by length and age, whole-log expiry and reset, batches, delete, the same
  answers as `memory` call by call); on `database` also concurrent appenders from several threads
  getting each sequence number once with the length exact, the janitor (expired logs, idle logs
  trimmed by age, bounded passes, a revived log kept), no connection left checked out, and a database
  without the log tables keeping streams off.
- `tests/test_streams.py`, on `memory`, fakeredis and `database` (SQLite, and PostgreSQL with
  `SAJHA_TEST_PG_URL`): open, read and close; start positions;
  every mode; filters, order and row caps; byte budgets and clipped events; gaps; forged, foreign
  and expired cursors; another user's handle; revocation mid-stream; access to the wrapped tool;
  per-user limits; disabled modes and topics; long-poll waking and elapsing; one source per topic
  and takeover; a cursor resumed on another worker; the gate's states and feature switches; runtime
  overrides that only tighten; the load rules; a plugin source kind and a dotted
  `implementation`; watches (event and digest conditions, one fire, the rules); the SAJHA Net
  exclusions; no payload in the replay store; the policy `stream` obligation.
- `tests/test_streams_tasks.py`: a watch armed as an MCP task over the 2026-07-28 protocol completes
  when the watch fires; `tasks/cancel` deletes the watch.
- `tests/test_streams_vendors.py`: the vendor-server recipe (above).
- `tests/test_streams_registry.py`: with streams off every stream config is held back and nothing
  else changes, and a fresh process loading the whole catalog imports no stream service, source or
  tool module and starts no streams thread; a feed added, disabled and removed as one config
  file; switches holding tools back and admitting them again; only the discovery tools on a
  `database` store without the log tables.
- `tests/test_streams_kafka.py`, against a single-node broker (`SAJHA_TEST_KAFKA`, default
  `localhost:9092`; skipped when none answers): listing and describing within the allowlist,
  streaming with masking, the state view, new messages while reading, and no consumer group of
  SAJHA's left on the broker; with a registry at `SAJHA_TEST_SCHEMA_REGISTRY` (default
  `http://localhost:58081`), Avro and JSON Schema values decoded and masked.
- `tests/test_stream_decoders.py`, no broker: the default chain decodes as before, JSON hardening
  (charset, caps, large numbers, JSON Lines), Protobuf with a fixed descriptor and through a stand-in
  registry (the message-index prefix, a reference, the JSON mapping), the failure stub, count and
  metric, a pluggable decoder and a named chain.
- `tests/test_stream_brokers.py`, no broker: destination URIs and start positions, the Kafka driver's
  option declaration (nearest-match refusals, profiles, the client configuration each produces), the
  bounded queue for pushing brokers, the reconnecting wrapper's backoff and position, and the generic
  broker source end to end over a stand-in driver registered with `register_broker` (headers masked,
  `_decoded_by`, tombstones, a reader failing mid-batch, the stored position).
- `tests/test_streams_kafka_formats.py`, through the broker test bench (`tests/broker_bench.py`; each
  test skipped when its container is absent and ending with the broker-unchanged check): headers,
  keys through their own chain, tombstones and lag; start at a time; Protobuf through a Schema Registry
  (a reference, a well-known import, a nested message) and with a fixed descriptor for values and keys;
  `read_committed` against a Kafka that runs transactions on one node (`SAJHA_TEST_KAFKA_TX`, default
  `localhost:59092`).
- `tests/test_streams_activemq.py`: without a broker, the selector grammar, the ActiveMQ driver's
  option declaration and form, typed destinations and the allowlist, messages from STOMP and AMQP
  (an ObjectMessage stubbed), TLS that verifies the host name, the browse memory and a queue's start,
  and the subscription headers over a stand-in STOMP client; through the broker test bench against
  ActiveMQ Classic and Artemis (each skipped when absent, ending with the broker-unchanged check: queue
  depth as produced, nothing dequeued, no consumer, durable subscription or subscription queue left),
  a topic with a selector, a queue browsed and re-browsed, list and describe with and without
  management, and the connection test.
- `tests/test_streams_console.py`: every page with streams on and off, the settings and topic
  APIs, ceilings, the gate re-applied at once, administrators only.
- `tests/test_streams_change_feed.py`: the `change_feed` kind on a SQLite connection (backfill,
  masking, an insert and an update arriving, the state view, rows sharing a watermark across a
  batch boundary, `start: now`, a new lease holder resuming from the stored mark, the query form,
  the guard and the allowlist, the switches, validation and the Stream creator's checks); against
  PostgreSQL with a `timestamptz` mark when `SAJHA_TEST_CONNECTORS_POSTGRES_URL` names a server.
- `tests/test_streams_planner_evals.py`: the `streams` planner loads, and its eval set passes on
  the mock model.
- `tests/test_a2a_watch_fires.py` and `tests/test_a2a_push_durable.py`: the A2A fire modes, and
  durable push retries on every state backend available (a worker stopping after queuing a retry,
  or mid-attempt, and another delivering it; exactly one attempt per due retry; the bounds).
- `tests/net/test_net_streams_across.py`, three instances in one process (section 15): everything
  off by default; export only by an exact rule with `streams: true` and only to peers listing
  `streams`; open, read and close with a pinned home handle; forged and foreign cursors refused
  without a hop; identity isolation at the host; raw events, classified streams (refused,
  `redact`, `digest_only`), the test admin key, guest caps; the host gone, blocked or the tool
  withdrawn, and an unreachable host; a waiting read and its clamp; a watch followed by the home;
  linked audit; 2025-11-25 hops refused.

Planned: protocol-era and stdio tests of the shared tools, the adversarial cases in the
[Adversarial QA Plan](Adversarial%20QA%20Plan.md), a broker container in CI, and the benchmark.

---

<a id="15-streams-across-sajha-net-design-not-built"></a>

## 15. Streams across SAJHA Net

> **Status: built** ([Roadmap](Roadmap.md) L63), **off by default** (`sajhanet.streams.serve` and
> `sajhanet.streams.consume`). The code is `sajha/net/integration/streams.py`, with the host's
> admission in `sajha/net/routing.py` (`HostServer`, the `subscribe` and `continues` markers), the
> per-peer offer in `sajha/net/catalog.py` (`CatalogBook.offer`) and the net binding in
> `sajha/streams/service.py` (`bind_net`). The wire is
> [protocol §15.11](../protocol/SAJHA%20Net%20Protocol.md#1511-streams-across-a-net); the keys are in
> the [Configuration Reference](../getting-started/Configuration%20Reference.md#sajha-net). Not built
> (below): hints, SQL over a remote window, re-export and bridges, sponsored servers, host-held tasks
> for watches, and an encrypted cursor.

**The idea.** A stream stays where its data is. The host keeps the event log, the
subscription, the source lease and the cursor secret, as for a local caller. The home keeps
only a small record saying "this handle of this user is a subscription on that host" and
forwards every read to that one host as an ordinary signed call
([what happens on a call](SAJHA%20Net.md#9-what-happens-on-a-call)).

### Is this SSE bridging?

No for the data; yes, in one narrow place, for liveness.

SAJHA Net today relays the events of **one forwarded call in flight**: a host that lists
`streaming` answers with a signed event stream, and the home verifies each event against the
stream's event chain before relaying it (`sajha/net/routing.py`;
[protocol §15.10](../protocol/SAJHA%20Net%20Protocol.md#1510-streaming-a-forwarded-call)).
That stream carries progress and log notifications only (anything else ends it as
`event_invalid`), is bounded by `sajhanet.streaming.*` and the hop's deadline, always ends
with the call's one signed result, and does not resume.

| What | Carried as a relayed event stream between instances? |
|---|---|
| Stream data (events, state rows, digests) | Never. Each read is a bounded, separately signed forwarded call returning one signed result and the host's cursor |
| Liveness of a waiting read | Yes, on that call's own signed event stream: heartbeats and progress numbers, then the result |
| Stream hints | No. A hint has no call to ride on, and a new event kind would be refused by existing homes. A waiting read is the wake-up across a net |
| Watch fires | No. The home asks the host periodically with a signed call |

Data is not relayed as a stream because a hop's stream cannot resume (a drop would lose
events), its limits and deadline suit a call and not a feed, identity, blocks, export rules,
policy and residency are applied when a request arrives (so a revocation would wait for a
reconnect), events of a tool with result data classes are already reduced to numbers
([residency](SAJHA%20Net.md#12-data-sovereignty-and-residency)), and budgets and audit attach
to a call that ends. A long-lived relayed stream would need all of that rebuilt inside the
stream, plus resume by cursor, so it would be a second data path with the first one's
machinery on top. It is not proposed.

### How it works

- **Export is explicit.** A streaming tool crosses only while `sajhanet.streams.serve` is on, when
  an export rule names it by its exact name and carries `streams: true`, and only to peers that
  list the feature flag `streams` ([feature flags](../protocol/SAJHA%20Net%20Protocol.md#62-feature-flags);
  a home lists it while `sajhanet.streams.consume` is on). A pattern (`*`, `quakes_*`) never
  exports one, and neither does a rule without `streams`. The host writes a **stream offer** into
  the tool's catalog metadata for that peer: the modes offered, whether watches may be armed, the
  classified-stream policy and the longest wait (`NetStreams.offer`). The shared `sajha_stream_*`
  tools are never exported: each instance uses its own, and a host serves them to a peer only for
  a subscription (or watch) that peer opened. Turning `consume` off at a home drops every remote
  streaming tool from its registry.
- **The handle is issued by the home and pinned to one host.** Calling the proxy of a remote
  streaming tool forwards the open with `_meta["io.sajha/net"].subscribe = {handle}`, the home's
  new handle (`sn_...`); the host that answered is pinned. The home's own `sajha_stream_read`,
  `sajha_stream_close`, `sajha_stream_list` and `sajha_stream_watch` recognise a remote handle (or a
  remote watch, `wn_...`); read and close go to the pinned host by the streaming tool's qualified
  route, which never falls back ([names and resolution](SAJHA%20Net.md#82-names-and-resolution)),
  as a call of the shared tool with `_meta["io.sajha/net"].continues = {subscription, handle}`;
  list answers from the home's records with no hop. Resolution, preferences and the
  [waterfall fallback](SAJHA%20Net.md#91-waterfall-fallback) apply to opening by plain name
  only. A live stream is never moved to another host: when its host is unreachable the read
  fails retryably and the handle stays valid; when its host has left, been blocked, or the
  tool is withdrawn or quarantined ([one name, one contract](SAJHA%20Net.md#87-one-name-one-contract)),
  the read answers `ended: true` with `end_reason` (`host_left`, `blocked`, `tool_withdrawn`,
  `quarantined`, `closed_at_host`, `expired_at_host`, `ttl`), `stop_reason: ended` and a
  `suggested_start` (`{time: <as-of of the last read>}`) for opening again, and the handle is gone.
- **The cursor is the host's, wrapped by the home.** The host signs and verifies it under its
  own secret, which never leaves it. The home wraps it in its own signed envelope (`n1.<body>.<mac>`,
  HMAC under a key derived from `streams.cursor_secret`) bound to the home user and the home
  handle, so a forged or foreign cursor, or the host's bare cursor, is refused without a hop.
  The wrapping protects integrity, not secrecy.
- **The host owns the subscription under a net binding**: the net, the sending instance and
  the user the host resolved, as a host-held task is owned
  ([protocol §15.6](../protocol/SAJHA%20Net%20Protocol.md#156-progress-cancellation-input-and-tasks);
  `sajha/net/integration/tasks.py`): its owner is `<net>/<sending instance>/<user>`. It is not
  mixed with the same account's local subscriptions, and another instance or user naming it gets
  the answer for a subscription that does not exist (`stream_unknown`); a call naming it with
  another home handle, or through a shared tool that does not fit, is `stream_misaddressed`, and
  one an administrator force-closed there is `stream_closed`. Identity is resolved again on every read
  ([identity resolvers](SAJHA%20Net.md#102-user-identity-identity-resolvers),
  [users across instances](SAJHA%20Net.md#113-users-across-instances)). Where a setting makes
  many home users one identity at the host (the test admin key, a per-member key, remote
  administrators), isolation between them is the home's, through its handle and wrapped
  cursor.
- **Both ends govern every read.** The home re-checks access and policy on the streaming tool's
  proxy, the forwarded call applies import rules, outbound blocks and residency, and the result
  goes through residency on arrival. The host runs its whole processing order
  ([protocol §15.4](../protocol/SAJHA%20Net%20Protocol.md#154-host-processing-order)) with blocks,
  export rules and quarantine applied to the streaming tool the subscription belongs to, then
  (step 10) the stream rule again, its own access and policy, and the stream service under a **net
  binding** (`sajha.streams.service.bind_net`): the owner, the modes offered, redaction, the
  shorter lifetimes and the longest wait. Residency uses the streaming tool's data classes (its
  result classes and the marks of `stream.event_schema`), is decided before a subscription is
  created, and by default refuses a classified stream (it is not even offered); a rule's
  `classified: redact` redacts the classified fields of every event before filters, digests and
  projection read it (a whole-event class cannot be redacted field by field and is refused), and
  `classified: digest_only` offers window digests only. The home stores no events of a remote
  stream and never caches its results.
- **Raw events** (`events` mode) are offered only when the rule has `raw_events: true`; by default
  a remote caller gets the state view and window digests. `sajhanet.streams.modes` is a further
  ceiling.
- **Who may open.** A stream is owned by a resolved user: a service call (no user) is refused, and
  so is a call under the test admin key unless `sajhanet.streams.allow_test_admin_key` (a
  development switch). A host caps open subscriptions per sending instance and per user, lower for
  guest users (`map_roles`); a home caps its users' remote streams too. Lifetimes are shorter than
  local ones (`sajhanet.streams.ttl.*`). A broker topic is opened for a peer only while it is
  materialized at the host (no peek reads for peers).
- **Audit on both sides is linked** by each call's trace id
  ([observability and audit](SAJHA%20Net.md#16-observability-and-audit)), by the pair of
  handles recorded at both ends (the home's handle in the host's subscription record, the host's
  subscription in the home's), and by the transcript digest the host returns with every read and
  at close: `net.stream` records on both sides (`side`, `action`, `home_handle`, `subscription`,
  `transcript`, `trace_id`), beside the ordinary `net.call` and `net.host_call` records and the
  stream service's own `stream.open` and `stream.close` (which carry the net binding).
- **Waiting reads** use the existing signed event stream of a forwarded call (heartbeats and
  progress, then the result). The home clamps the wait to `sajhanet.streams.max_wait_ms` and to
  the hop's deadline less two seconds, the host to its own `max_wait_ms`; the home caps its waiting
  remote reads (`limits.max_waiting_reads`) and the host caps them per sending instance
  (`limits.max_waiting_reads_per_instance`), answering at once over the cap.
- **Watches** (`sajhanet.streams.watches.enabled`) are armed and evaluated at the host, under the
  net binding, never by guests and never on a classified stream. The home keeps a record of each
  (`wn_...`) and follows them with one signed `sajha_stream_watch {action: list}` call per host and
  owner every `sajhanet.streams.watches.follow_interval_seconds` (one worker, on the net's agent
  loop); a new fire is recorded at the home, announced on the watch's resource and handed off to a
  workflow at the home as the home user (`streams.watches.workflow_handoff`). A watch armed through
  the net that asks the host to start a workflow is refused unless
  `sajhanet.streams.watches.host_handoff`.
- **Not built:** re-export and bridges
  ([hops and re-export](SAJHA%20Net.md#14-hops-the-call-chain-budget-re-export-and-bridges)),
  hints across a net, SQL over a remote window (refused for a remote handle), sponsored servers,
  a host-held task for watches, and an encrypted cursor. Each read is one hop under the existing
  hop and call-chain budget.

### Protocol and configuration

The additions are additive ([protocol §15.11](../protocol/SAJHA%20Net%20Protocol.md#1511-streams-across-a-net)):
the feature flag `streams`; a stream offer in a streaming tool's catalog metadata
(`_meta["io.sajha/net"].stream`); the `subscribe` marker on an open and the `continues` marker on
a forwarded call of a shared tool, naming the subscription or watch it continues; the refusal
reasons `stream_unknown`, `stream_closed` and `stream_misaddressed` (-32602). An instance that
does not list the flag never receives streaming tools in a catalog, so older peers are
unaffected. It is defined for 2026-07-28 hops only, as streaming, input requests and tasks are: a
home never sends a stream call on a 2025-11-25 hop, and a host refuses one
(`unsupported_version`).

It is off by default under `sajhanet.streams.*` (every key is in the
[Configuration Reference](../getting-started/Configuration%20Reference.md#sajha-net)): separate
switches for serving and consuming, the modes offered, the default policy for classified streams,
limits per sending instance, per user and per guest, waiting-read caps and the longest wait,
shorter lifetimes than local ones, switches for watches and host-side hand-off, the follow
interval, and the test-admin-key switch. The per-rule options are `streams`, `raw_events` and
`classified` on an entry of `sajhanet.nets[].export`.

**Console.** No new page: Streams > Subscriptions has an origin column (this server, or the
instance a subscription was opened from, with the home's handle) and lists the remote handles this
server's users hold at other instances; Streams > Watches marks a watch armed through the net; a
SAJHA Net instance page shows a stream badge, the modes offered, watches and the classified policy
on a remote streaming tool.

### Owner decisions (2026-11-30)

The open questions of this design were settled by the owner:

1. **Raw events** cross a net only when the host opts in on the export rule; by default a remote
   caller gets the state view and window digests.
2. **Classified streams** are refused across a net by default; `redact` and `digest_only` are
   explicit opt-ins on the rule.
3. **The test admin key:** a host refuses stream opens arriving under it, with one switch (off in
   production) that allows it for development.
4. **Host-side workflow hand-off** for watches armed from another instance is a host option, off
   by default; hand-off on the home side covers the need.
5. **Guest users** (`map_roles`) may hold subscriptions at a host, with a lower per-user cap, but
   may not arm watches there.
6. **Broker topics** are offered to peers only when materialized; no peek reads for peers.
7. **The export guard** shipped in 8.16.0 (below).
8. **Watch fires** reaching the home within about one follow interval (around fifteen seconds) is
   acceptable for the first build; the interval is configurable, and a host-held task for
   watches is a later step.
9. **The wrapped cursor** protects integrity only; encrypting it is for a net that spans
   organisations, later.

Each decision is built as stated above.

### With everything off

With `sajhanet.streams.serve` and `.consume` off (the default), the 8.16.0 guard holds: streaming
tools and the shared stream tools are left out of every net catalog (`_is_stream_tool` in
`sajha/net/integration/catalogs.py`), a stream call forwarded from another instance is refused
(`StreamService.refuse_net`, which lets a call through only under the net binding), and a poll
source refuses another server's tool as its target (with streams across a net on too).

---

<a id="16-brokers-and-message-formats-the-plan-not-built"></a>

## 16. Brokers and message formats

> **Status: built, with named gaps** ([Roadmap](Roadmap.md) L65 to L67). Built: the decoder registry,
> the broker abstraction with Kafka moved onto it unchanged, option declarations with authentication and
> TLS profiles, JSON hardened, Protobuf (through the Schema Registry and with a fixed descriptor, for
> values and keys), Kafka completed (headers, tombstones, `read_committed`, start at a time, lag),
> **ActiveMQ** Classic and Artemis (topics, queue browsing, selectors; section 16.5) and the container
> test bench for Kafka, ActiveMQ Classic and Artemis. Still a plan: Redpanda and Apicurio in the test
> bench, a check of each Kafka-compatible platform other than Apache Kafka itself, and the ActiveMQ
> parts section 16.5 lists as not built. Owner decisions (2026-11-30): **Kafka and ActiveMQ are the brokers for now**,
> and **JSON and Protobuf the formats for now** (Avro and JSON Schema were already built); subscribing
> to brokers has its own abstraction, drawing on the DishtaYantra project's publisher and subscriber
> layer (section 16.3). Other brokers wait (section 16.9).

### 16.1 What is built

| Part | Where | What it is |
|---|---|---|
| Decoder registry | `sajha/streams/decoders/__init__.py` | `Decoder`, `register_decoder(name, cls)`, `Chain`, `DecodeContext`, the failure stub, count and metric |
| Built-in decoders | `sajha/streams/decoders/builtin.py`, `protobuf.py` | `confluent` (Avro, JSON Schema, Protobuf through the registry), `json`, `protobuf` (a fixed descriptor), `text`, `binary` |
| Schema Registry client | `sajha/streams/decoders/registry.py` | moved unchanged from the Kafka module; Protobuf schemas fetched as serialized descriptors |
| Broker abstraction | `sajha/streams/brokers/base.py`, `__init__.py` | `BrokerDriver`, `register_broker(kind, cls)`, `Option`, `Profile`, `Capabilities`, `Destination`, `Start`, `Subscription`, `RawMessage`, `BrokerReader`, `QueueReader`, `Reconnecting` |
| Shared decoding options | `sajha/streams/brokers/decoding.py` | the options every broker kind has for its decoder chains, and which chains apply to one destination |
| Kafka driver | `sajha/streams/brokers/kafka.py` | the only module that imports `confluent-kafka`: options, profiles, `KafkaReader` |
| ActiveMQ driver | `sajha/streams/brokers/activemq.py` | the only module that imports `stomp.py` and `python-qpid-proton`: options, profiles, the STOMP topic and browse readers, the AMQP browse reader, read-only management |
| JMS selectors | `sajha/streams/brokers/jms_selector.py` | the selector grammar: a checked subset of SQL-92, rebuilt in canonical form before it goes to the broker |
| Generic source | `sajha/streams/sources/broker.py` | `BrokerSource(StreamSource)`, registered per broker kind; `KafkaSource` (`sajha/streams/sources/kafka.py`) and `ActiveMQSource` (`sajha/streams/sources/activemq.py`) are it with their kinds' forms |
| Connector calls | `sajha/connectors/broker.py` | what the connector tools and the admin page call (list, describe with lag, test), and field masking |
| Test bench | `tests/broker_bench.py` | one fixture over broker kinds, skipped when absent, with a "broker unchanged" check |

### 16.2 Principles

These carry over from Kafka and bind every broker kind:

1. **Reading never changes the broker.** No acknowledgement, no committed offset, no durable
   subscription created, no queue drained. A broker kind uses its broker's non-destructive read or
   does not offer that kind of destination. A per-kind test proves the broker is unchanged afterwards.
2. **Every broker is a Data Connectors kind and a source kind**, with the same contract as Kafka:
   `<id>__list_topics`, `<id>__describe_topic`, `<id>__stream`, a destination allowlist, field
   masking before storage, peek and materialized topics, `streams.sources.<kind>.enabled`, and
   registration through `register_source_kind` (section 1A), so a broker is a plug-in, not a fork.
3. **Decoding is separate from brokers.** A decoder registry turns bytes plus headers into a value;
   every broker kind uses the same chain, and a connection or topic names its chain.
4. **Everything is visible.** Each event says how it was decoded when it was not plain JSON or text, a
   value that fails to decode becomes a size-marked stub with the reason, and decode failures are
   counted and raised as a notice.
5. **SAJHA observes; it does not process.** DishtaYantra consumes and acknowledges, because it runs
   pipelines with exactly-once delivery. SAJHA only reads for agents. So SAJHA takes DishtaYantra's
   structure but none of its acknowledgement, commit or exactly-once machinery.

### 16.3 What we take from DishtaYantra

DishtaYantra (`core/pubsub/`) runs many publisher and subscriber kinds behind one model. These ideas
carry over, adapted to the principles above:

| DishtaYantra | What it does there | In SAJHA |
|---|---|---|
| `pubsubfactory.create_subscriber` with URI schemes (`kafka://`, `activemq://queue/<name>`, `activemq://topic/<name>`) | One factory resolves a source by scheme | A subscription names its destination as a URI of the same shape (`kafka://orders`, `activemq://topic/prices`, `activemq://queue/trades`), resolved by the broker registry |
| `connector_schema` derives each transport's option keys from the code; unknown options are refused with "did you mean" | Configuration that cannot silently mean something else | Each driver declares its options once; the connection form, validation and lint are generated from that declaration, and an unknown option is refused with the nearest match |
| `DataSubscriber`: lifecycle (`start`, `suspend`, `resume`, `stop`), a bounded internal queue, `mark_failed` and `failure_reason`, `details()` | One subscriber contract for every transport | `BrokerReader` (section 16.4): the same lifecycle, failure state and diagnostics, without the acknowledgement methods |
| `supports_replay`, `checkpoint_position`, `seek_to` | Replay after a restart | Capabilities a driver declares; the source stores its position in the state store so a new lease holder resumes (already true for Kafka) |
| `resilient_*` wrappers around an inner subscriber (retry, reconnect, backoff) | Resilience kept out of each transport | One `Reconnecting` wrapper around any reader: backoff, the source's health, the `streams.source` notice |
| `kafka_base`: abstract consumer contracts over two Kafka libraries | Library choice behind an interface | The driver interface is the only place a broker library is imported |
| `smart_deserialize`: non-JSON wrapped with `_raw_data`, `_original_format` | Downstream always gets a dictionary | The decoder chain's last step; SAJHA's events are already JSON values, so it only marks the format |
| `Discriminator` (regex rules on attributes), `DiscriminatorGate` with counters | An admission gate per subscriber | A filter pushed down to the broker where it can be (ActiveMQ selectors), else applied after decoding, with counters of what was kept and dropped |
| `tls.py`, shared TLS keys checked per connector; `failure_alert` (one loud message naming the endpoint and the likely fix) | TLS settings and connection failures that cannot be missed | Shared TLS and authentication profiles (section 16.6), and a connection test whose failure names the endpoint and the likely fix |
| `backpressure.CreditController` | Bounded flow between producer and consumer | The reader's poll batch and the event log's caps already bound memory; a driver whose broker pushes (STOMP) gets a bounded hand-off queue and the broker's prefetch |

### 16.4 The subscription abstraction

As built, in `sajha/streams/brokers/` (driver, reader, envelope, registry) with the decoders beside
it in `sajha/streams/decoders/`:

- **`BrokerDriver`**, one per broker kind, registered with `register_broker(kind, cls)`, pluggable as
  source kinds are: registering a driver also makes the kind a Data Connectors kind of the `stream`
  family and registers a source kind of the same name over it, unless one exists (Kafka's and
  ActiveMQ's have their own forms). It declares `OPTIONS` (each an `Option`: name, type, default, secret
  or not, help, choices, form group), `PROFILES` (authentication and TLS profiles: what each sets, which
  options and secrets it needs), `CAPABILITIES` and `SHARED_FIELDS` (which of its options the form's
  shared servers, user and password fields fill), and provides `test(conn)`,
  `list_destinations(conn, pattern)`, `describe_destination(conn, dest)` and
  `open(conn, subscription) -> BrokerReader`; a driver with several destination types overrides
  `destination(value)` and `allowlist_name(dest)` (the name the allowlist and per-topic options match:
  `queue/trades` on ActiveMQ), and one with `server_side_filter` provides `check_selector(selector)`.
  The driver module is the only place the broker's library is imported, and only when a connection is
  used.
- **Option declarations do the work of a schema.** `BrokerDriver.validate` checks a connection record
  when it is saved or loaded: an unknown option is refused with the nearest match ("did you mean
  `client_id`?"), a credential given as an option is pointed to `secrets`, types and choices are
  checked, and a profile's needs are required. The same declaration is the connection form on the Data
  Connectors page (`/api/connectors/kinds` returns it per broker kind) and the lint rule
  `broker-connection` ([Tool Quality](Tool%20Quality.md) section 3).
- **`Subscription`**: the `Destination` (a URI, `kafka://orders`, `activemq://topic/prices`,
  `activemq://queue/trades`; a bare name is a topic of the connection's kind); the `Start` (`now`,
  `earliest`, `last:N`, `seconds:S`, `time:T` with T in epoch seconds or ISO 8601), used when there is no
  stored position; the stored position, which wins; an optional broker-side `selector`; partitions where
  they exist; whether the topic is materialized; per-subscription options.
- **`BrokerReader`**: `poll(max_messages, timeout) -> [RawMessage]`, `position()`, `seek(position)`,
  `close()`, `health()`, with the lifecycle of DishtaYantra's subscriber (`open`, `suspend`, `resume`,
  `close`; states new, open, suspended, failed, closed), `mark_failed` and `failure_reason`, and no
  acknowledgement method. A reader that fails part-way through a poll raises `ReaderError` carrying
  what it read before the failure, so it is still emitted. Readers are pull-based. A broker that pushes
  (STOMP listeners) is adapted with **`QueueReader`**: the listener thread calls `offer`, `poll` drains a
  bounded queue, and when the queue is full the oldest message is dropped and counted (`take_dropped`
  gives the count for a gap), since SAJHA never holds back an acknowledgement to apply back-pressure.
- **`Reconnecting`** wraps every reader the source opens: after a failure it closes the reader and
  reopens it after a backoff (1 s, doubling to 60 s), from the failed reader's last position, so
  nothing the broker still has is skipped or repeated. Its health (attempts, reconnects, the next retry)
  is the source's, and a source failing for a minute raises `streams.source_down:<topic>` as before.
- **`RawMessage`**, the envelope every broker produces: destination, partition and offset (or a
  message id), broker timestamp, key bytes, value bytes, headers, content type, redelivered flag, size.
- **Capabilities** a driver declares (`Capabilities`: `replay`, `start_at_time`, `resume`,
  `server_side_filter`, `keys`, `headers`, `lag`, `depth`, `browse`, `partitions`, `push`, `tombstones`,
  `destination_types`), which decide what SAJHA offers on it. As built:

| Capability | Kafka | ActiveMQ Classic | ActiveMQ Artemis |
|---|---|---|---|
| Replay from a past position (`earliest`, `last:N`) | yes (offsets) | queues: the first browse applies it to what is waiting; topics: no, unless the topic is retroactive (`retroactive_topics`) | queues: as Classic; topics: no |
| Start at a time | yes (`offsets_for_times`) | queues: the first browse keeps messages at or after T (filtered after reading); topics: no | as Classic |
| Resume after a restart from a stored position | yes | queues: no (re-browses, skipping the ids it has emitted); topics: from now, and the health says what was missed | as Classic |
| Server-side filter | no | JMS selectors (a checked subset of SQL-92 on headers and properties) | JMS selectors |
| Keys | yes | from a header or a field (`key_from`); else the message id | as Classic |
| Headers | yes | yes (STOMP headers, JMS properties) | yes (STOMP headers; AMQP application properties when browsing) |
| Lag or depth | yes (end offsets) | queue depth through Jolokia (optional), or a browse count | queue depth through the management API (Jolokia, optional), or a browse count |
| Non-destructive read of a queue | not applicable | browse subscription (`browser: true`) | AMQP 1.0 receiver in "copy" distribution mode |

- **`BrokerSource(StreamSource)`** (`sajha/streams/sources/broker.py`): one generic source that drives
  any reader: it resolves the connection and the destination (checked against the allowlist), decodes
  the value and the key through their chains, takes the event key from the message key or, with
  `stream.source.key_from`, from a header (`header:<name>`) or a field (`field:<path>`), masks the value
  and the headers, marks tombstones, emits, stores the reader's position, and reports health (the
  reader's state, lag, the decoder chains and decode failures). `KafkaSource` is `BrokerSource` with the
  Kafka driver and Kafka's form; its behaviour is unchanged (Kafka's existing tests pass as they were).
- **Data Connectors**: the `kafka` and `activemq` kinds; the connection form shows the driver's
  options, grouped, beside the fields every broker kind shares (servers, user, password reference,
  allowed topics, masking), which the driver's `SHARED_FIELDS` map to its own options.

**How ActiveMQ uses it.** A STOMP subscription is a `QueueReader` its listener offers into (the broker's
prefetch bounds what arrives); a queue is a destination type read only by browsing, and the Artemis
browse is a pull-based reader of its own; a JMS selector is `Subscription.selector`, taken only from the
tool's configuration (`stream.source.selector`), checked when the tool loads (`BrokerSource.validate`
asks the driver's `check_selector`; a kind without `server_side_filter` refuses one) and pushed to the
broker, so the source does no filtering of its own; a start it cannot honour is `now`, said in the
reader's health; message ids take the place of offsets (`RawMessage.message_id`, and events carry
`message_id` instead of `partition` and `offset`); without a key of the broker's (`keys` off) and no
`key_from`, an event's key is its message id. A topic reader's `position()` is not a position to resume
from: it records when it last saw a message, so the next subscription (after a restart, a reconnect or a
lease move) reports in its health what it cannot have seen.

### 16.5 The brokers for now: Kafka and ActiveMQ

**Kafka (completed; built):**

- Runs through the abstraction with no change in behaviour: `KafkaSource` is the generic source over
  the Kafka driver, and Kafka's tests from before the abstraction pass unchanged.
- **Headers** on every event that has them (`headers`, an object; a header that is not UTF-8 is a
  size-marked stub, a repeated name a list), masked by the connection's rules as values are (a rule's
  glob names a header). Off with the connection option `headers: false` or `streams.brokers.headers`.
- **Keys** through their own chain (`key_decoders`, per topic `topic_key_decoders`), so a Protobuf or
  Avro key decodes as a value does.
- **Tombstones**: a message with no value is an event with `"tombstone": true` and `"value": null`, and it
  removes its key from the state view, so a compacted topic reads as a table. Off with the connection
  option `tombstones: false` or `streams.brokers.tombstones` (the event then stays in the state view).
- **`read_committed`** (default `true`, which is also the client library's default): messages of aborted
  transactions are not shown; `false` shows them (`isolation.level=read_uncommitted`).
- **Start at a time**: the connection option `start` (or `stream.source.start` in a tool over one topic)
  takes `now`, `earliest`, `last:N`, `seconds:S` or `time:T`; `time:T` and `seconds:S` go through
  `offsets_for_times` per partition (a partition with nothing at or after T starts at its head). Without
  it, a peek topic starts at the last messages and a materialized topic at the earliest, as before.
- **Lag**: `<id>__describe_topic` gives each partition's `stream_offset` (the next offset SAJHA's stream
  of the topic will read, from its stored position) and `lag` (the high offset minus it), and the total;
  the Topics page shows the lag by partition of a topic whose source runs on that worker. A topic no
  stream has read has no lag. Describe also names the topic's `destination` URI and its decoder chains.
- **Kafka-compatible platforms** through the authentication and TLS profiles (`options.auth_profile`;
  each secret is a reference: `env:`, `file:` or `db:`):

| Profile | Sets | Needs | For |
|---|---|---|---|
| `plaintext` | `PLAINTEXT` | none | a local or private network |
| `tls` | `SSL` | (optional) `ssl_ca_location` | TLS, no client authentication |
| `mtls` | `SSL` | `ssl_certificate_location`, `secrets.ssl_key_pem` (and `secrets.ssl_key_password` when the key is encrypted) | mutual TLS |
| `sasl_plain` | `SASL_SSL`, `PLAIN` | `sasl_username`, `secrets.sasl_password` | Confluent Cloud (API key and secret), Azure Event Hubs' Kafka endpoint (user `$ConnectionString`, the connection string as the password, port 9093), WarpStream |
| `sasl_scram_256`, `sasl_scram_512` | `SASL_SSL`, `SCRAM-SHA-256` or `-512` | `sasl_username`, `secrets.sasl_password` | Redpanda, Amazon MSK with SCRAM |
| `oauthbearer` | `SASL_SSL`, `OAUTHBEARER` (OpenID Connect client credentials) | `oauth_token_endpoint_url`, `oauth_client_id`, `secrets.oauth_client_secret`; optional `oauth_scope`, `oauth_extensions` (Confluent Cloud: `logicalCluster`, `identityPoolId`) | an identity provider's tokens |
| `msk_iam` | `SASL_SSL`, `OAUTHBEARER` signed by `aws-msk-iam-sasl-signer-python` (imported only for this profile) | `aws_region`; AWS credentials from the environment as for any AWS SDK | Amazon MSK with IAM |

  `ssl_endpoint_identification: none` turns off the host-name check of the broker certificate (on by
  default). **Verified** against real brokers: Apache Kafka (Confluent's cp-kafka 7.6.0 image, and the
  Apache image 3.9.1 for transactions) with `plaintext`. The other profiles are checked only for the
  client configuration they produce (`tests/test_stream_brokers.py`); Redpanda, Amazon MSK, Confluent
  Cloud, Event Hubs and WarpStream are documented, not verified.

**ActiveMQ (built): Classic and Artemis**, the `activemq` kind (driver `sajha/streams/brokers/activemq.py`,
source kind `activemq`, `streams.sources.activemq.enabled`). Topics and Classic queues are read over STOMP
with `stomp.py`, as DishtaYantra does; Artemis queues are browsed over AMQP 1.0 with `python-qpid-proton`.
Both libraries are optional (`requirements.txt` lists them commented out) and imported only when a
connection is used. Which broker a connection talks to is `options.flavor` (`auto`, the default, reads it
from the STOMP `CONNECTED` frame's `server` header).

- **Destinations** are typed: `topic/<name>` or `queue/<name>` (also the URI `activemq://queue/<name>`; a
  bare name is a topic). `allow.topics` matches the typed name, so `queue/orders.*` allows browsing those
  queues and no topic of that name. The tools' `topic` argument takes the same form.
- **Topics:** a non-durable STOMP subscription SAJHA owns, `ack: auto` on that subscription only, from
  the moment it subscribes; it ends when the source stops. On Artemis the destination is the address
  name with `subscription-type: MULTICAST` (its default STOMP acceptor has no `/topic/` prefix); on
  Classic it is `/topic/<name>` with `activemq.prefetchSize` (`options.prefetch`). Retroactive consumers
  are an opt-in per topic (`options.retroactive_topics`, globs; Classic only, header
  `activemq.retroactive: true`): the broker then replays what its subscription recovery policy keeps.
  Any other start (`earliest`, `last:N`, `time:T`) is treated as now, and the reader's health says so.
  A wildcard topic (`prices.>`, `prices.*`; Artemis `prices.#`) is allowed only when the allowlist
  admits the wildcard name itself, and each message it brings is checked against the allowlist by its
  real destination (the event carries that `destination`); one outside it is dropped and counted
  (`filtered_by_allowlist`).
- **Queues:** browsed, never consumed. Classic: a STOMP subscription with `browser: true`, which ends
  with the broker's `browser: end` frame. Artemis: an AMQP 1.0 receiver in "copy" distribution mode,
  which Artemis serves as a browser, read until idle and closed without settling anything (each browse
  is a short connection of its own, and every use of Qpid Proton runs under one lock, because the
  library is not thread-safe). A queue stream is peek only (a materialized queue topic is refused); it
  browses when it opens and again, while someone reads, at most every `browse_interval_seconds`
  (default 5), emitting message ids it has not emitted. The memory of ids is bounded
  (`seen_ids_max`, default 50000) and, after a complete browse, holds only the ids still waiting. One
  browse reads at most `browse_max_messages` (default 1000). The first browse applies the start: `now`
  emits nothing of what is waiting, `earliest` all of it, `last:N` the last N, `time:T` those at or after
  T. A message consumed by someone else between two browses is never seen. A queue name with a wildcard
  is refused. On Artemis, a message sent without an id (a STOMP producer) is identified by a hash of its
  time, properties and body.
- **Selectors:** `stream.source.selector`, a JMS selector in a tool's configuration (an administrator's or
  a tool author's, typed in the Stream creator or a config file), never a tool argument, so a model
  never writes one. It is checked when the tool loads against a small grammar
  (`sajha/streams/brokers/jms_selector.py`): header and property names compared with literals (`=`,
  `<>`, `<`, `>`, `<=`, `>=`), `IN` with text values, `LIKE` with `ESCAPE`, `BETWEEN` two numbers,
  `IS [NOT] NULL`, `AND`, `OR`, `NOT` and parentheses; no arithmetic or functions; at most 1000
  characters, 50 comparisons and 10 levels of nesting. The selector is rebuilt from what parsed and that
  canonical text is pushed to the broker (STOMP `selector`, or an AMQP selector filter), so filtering
  happens there; the source filters nothing itself. A kind without `server_side_filter` (Kafka) refuses
  a selector.
- **Message types:** a TextMessage (no `content-length`) and a BytesMessage go through the decoder chain
  as on Kafka (JSON, Protobuf, text; section 16.6). An ObjectMessage (a body in Java serialization, or the
  AMQP JMS type annotation saying so) is never deserialized: it becomes the stub
  `{"_encoded": "java-serialized", "bytes", "note"}`. An AMQP map or list body (a MapMessage browsed on
  Artemis) becomes JSON; a MapMessage read over STOMP is not decoded (it arrives as bytes). STOMP
  headers and JMS properties (AMQP application properties when browsing) are the event's `headers`,
  without the frame's own (`subscription`, `ack`, `content-length`, `message-id`, `destination`,
  `browser`, `timestamp`, `redelivered`, `content-type`).
- **Listing and describing:** with `management_url` (Jolokia: `http://host:8161/api/jolokia` on Classic,
  `http://host:8161/console/jolokia` on Artemis), `management_user` and `secrets.management_password`,
  listing shows every destination the allowlist lets through, with queue depth and consumer, enqueue
  and dequeue counts (an Artemis topic: its consumers and subscriptions), and describing shows one;
  internal destinations (`ActiveMQ.Advisory.*`, `activemq.*`, `$sys.*`) never are. Management is used
  read-only: `read` and `search` requests only, never `exec` or `write`, so a read-only user is enough
  (the requests carry an `Origin` header of the management URL, which Jolokia's CORS policy asks for).
  Without management, listing shows the destinations the allowlist names literally (a wildcard topic
  marked as one), and describing a queue browses it and counts what is waiting (up to
  `browse_max_messages`); a topic then has nothing to describe.
- **Connections:** `servers` is a failover list, tried in order; STOMP heart-beats both ways
  (`heartbeat_ms`, default 10000), and a silent broker is treated as gone, so the reader reconnects
  through the `Reconnecting` wrapper. TLS (`auth_profile: tls` or `mtls`, or `tls: true`) uses
  `ssl.PROTOCOL_TLS_CLIENT`, which verifies the certificate and the host name, and after connecting the
  driver checks that the wrapped socket really did (a stomp.py that wrapped without verification is
  refused); `tls_verify: false` turns both off, and the connection test says so. `tls_ca_file`,
  `tls_cert_file` and `tls_key_file` are paths on the server; the user's password, the key's password
  and the management password are secret references. Artemis queue browsing connects to
  `amqp_servers` (default: the STOMP hosts on port 5672), with the same TLS settings.
- **Positions:** neither kind of destination has a position to resume from (`resume` is off). A topic
  reader records when it last saw a message, so the next subscription (after a restart, a reconnect or
  a lease move) reports in its health the gap it cannot have seen (`gap: {reason: resubscribed,
  since}`); a full hand-off queue drops the oldest messages and counts them (`gap_dropped`). A queue
  re-browses what is waiting and skips the ids it has emitted.
- **Console:** the Data Connectors form shows the driver's options grouped (connection, auth, TLS,
  management, decoding, reading); the Topics page shows a stream's selector and, for a browsed queue,
  its depth at the last browse; the Stream creator offers `activemq` connections, their destinations and
  a selector field.

**Verified** against real brokers through the broker test bench (`tests/test_streams_activemq.py`):
ActiveMQ Classic 6.1.7 (`apache/activemq-classic:6.1.7`) and ActiveMQ Artemis 2.42.0
(`apache/activemq-artemis:2.42.0`), with `stomp.py` 9.0.0 and `python-qpid-proton` 0.41.1: topics with a
selector at the broker, masking and headers; queues browsed and re-browsed with only new messages
emitted, a TextMessage, a BytesMessage, an ObjectMessage stub and (Artemis) a map; a Protobuf
BytesMessage with a fixed descriptor; list and describe with management and without it; the connection
test; and after each test the broker unchanged (queue depth as produced, nothing dequeued or
acknowledged, no consumer, durable subscription or subscription queue left). Checked only without a
broker (`tests/test_streams_activemq.py`, a stand-in STOMP client): TLS and the host-name check,
failover lists, the retroactive header, wildcard filtering and reconnecting after a lost connection.
**Not verified:** ActiveMQ Classic 5.x, TLS against a real broker, and retroactive consumers on a broker
with a recovery policy. **Not built:** MapMessage over STOMP, retroactive consumers on Artemis, and
materialized queue topics (by decision, section 16.10).

### 16.6 Message formats

Owner decision (2026-11-30): **JSON and Protobuf for now.** Avro and JSON Schema through the
Confluent Schema Registry were already built and are unchanged. Every other format waits.

All formats go through one decoder registry (`register_decoder(name, cls)`, pluggable; a decoder is a
`Decoder` subclass whose `decode(raw, ctx)` returns a value, or `PASS` to hand the message on, and may
declare `validate(options, part)`), so a later format is one more decoder. A **decoder chain** is a list
of decoder names, given as a list, a comma list, or the name of a chain configured under
`streams.decoders.chains.<name>`; each decoder gets the bytes, the headers and the content type and
either claims the message or passes it on. The default chain is `confluent, json, text, binary`
(`streams.decoders.chains.default` replaces it) and decodes as Kafka always has.

**Which chain applies** to a destination, most specific first: the stream source's own settings (a tool
over one topic: `value_decoders`, `key_decoders`, `json_lines`, `protobuf_message_type`,
`protobuf_key_message_type`), the connection's per-topic options (`topic_value_decoders`,
`topic_key_decoders`, `topic_message_types`: objects of topic glob to chain or message type;
`json_lines_topics`: topic globs), the connection's `value_decoders` and `key_decoders`, the default.
A chain naming an unknown decoder, or a `protobuf` decoder whose descriptor file or message type does
not load, is refused when the connection is saved.

| Decoder | Recognises | Does | Package |
|---|---|---|---|
| `confluent` | magic byte 0 and a four-byte schema id | Avro (`fastavro`) and JSON Schema as before; Protobuf through the registry (below); without a registry or with an unknown id, the stub `{"_encoded": "schema-registry", "schema_id", "bytes", "note" or "error"}` | `fastavro` for Avro, `protobuf` |
| `json` | text that starts like JSON, in the charset of the content type (UTF-8 when none) | integers beyond 2^53 and numbers too large for a float kept as text (`streams.decoders.json.big_numbers_as_text`); a depth cap (`streams.decoders.max_depth`); NaN and Infinity are not JSON and stay text; with `json_lines` (per topic) a value is one record per line, returned as a list | none |
| `protobuf` | a topic named for it: a descriptor set file (`protobuf_descriptor_file`, made by `protoc --descriptor_set_out`) and a message type (`protobuf_message_type` for values, `protobuf_key_message_type` for keys, `topic_message_types` per topic) | parses the bytes as that message; passes a message whose content type is JSON or text; the file is loaded once (and again when it changes) and checked when the connection is saved | `protobuf` |
| `text` | UTF-8 (or the content type's charset) | the text, unchanged | none |
| `binary` | anything | a size-marked stub with a short base64 preview: the end of a chain | none |

**Protobuf through the Confluent Schema Registry.** After the schema id, the message-index prefix is
read (zig-zag varints; a single 0 means the first message), so any top-level or nested message of the
schema decodes. The schema is fetched as a serialized `FileDescriptorProto`
(`/schemas/ids/<id>?format=serialized`), each reference by its subject version and id the same way,
and well-known imports (`google/protobuf/*.proto`) are taken from the `protobuf` package; all go into a
descriptor pool of the schema's own, and the message class is built at run time
(`message_factory.GetMessageClass`), with no compiler, cached by registry URL, schema id and message
index. `<id>__describe_topic` lists a Protobuf subject's top-level messages. Verified against Confluent
Schema Registry 7.6.0 with a reference and a `Timestamp` import.

**For every format:**

- **Caps.** A key or value larger than `streams.decoders.max_bytes` is not given to a decoder (it becomes
  a stub with the reason); a decode slower than `streams.decoders.max_ms` becomes a stub. The time cap is
  checked when the decoder returns (a decoder is not interrupted, and time spent fetching a schema from
  the registry is not counted), so the size cap is what bounds the work.
- **Failures** become a size-marked stub with the reason (`{"_encoded": "<decoder>", "bytes", "error"}`),
  are counted in `sajha_stream_decode_failures_total{topic, decoder}` and per topic on the worker
  (`describe_topic` and the Topics page show them), and raise the notice
  `streams.decode_failures:<topic>` at most every five minutes ([System Notices](System%20Notices.md)).
- **`_decoded_by`**: an event whose key or value was not decoded as plain JSON or text says how, for
  example `"_decoded_by": {"value": "confluent-protobuf"}` (also `confluent-avro`, `confluent-json`,
  `protobuf-fixed`, `json-lines`, `binary`).
- **Protobuf output** follows the standard JSON mapping with the schema's field names: 64-bit integers
  as text, enums by name, and fields without presence included at their defaults, so the state view has
  stable columns. `streams.decoders.protobuf.enabled: false` turns Protobuf decoding off (registry
  Protobuf values then stay stubs that say so).
- On ActiveMQ, a BytesMessage goes through the same chain, so Protobuf or JSON in its body decodes as
  on Kafka (per-topic options match the typed name, `queue/<name>`); a TextMessage is JSON or text. An
  ObjectMessage is never deserialized, and a MapMessage is JSON only when browsed over AMQP (section
  16.5).

**Later formats** (one decoder each, no change to the abstraction): CloudEvents, Apicurio, fixed-schema
Avro, XML (`defusedxml`), CSV, MessagePack, CBOR, compression headers outside Kafka (Kafka's
compression is handled by its client already), AWS Glue and Azure registries.

### 16.7 Shared work the batch needs

1. **Decoder registry**, with the decoding moved into it unchanged. *Built.*
2. **Broker abstraction** (section 16.4), with Kafka moved onto it unchanged. *Built.*
3. **Option declarations** per driver, generating the connection form, validation and the lint rule;
   unknown options are refused with the nearest match. *Built.* The `streams.*` keys are in the
   Configuration Reference; a connection's options are its driver's declaration (served by
   `/api/connectors/kinds`), described in section 16.5 and [Data Connectors](Data%20Connectors.md)
   section 9.1.
4. **Authentication and TLS profiles** in the connection record, as secret references only: SASL/PLAIN,
   SASL/SCRAM, OAUTHBEARER, MSK IAM, mTLS (*built* for Kafka); STOMP user and password, TLS and mutual
   TLS (*built* for ActiveMQ).
5. **Container test bench** (`tests/broker_bench.py`): one fixture, `broker_bench`, over the kinds a test
   names; a test is skipped when its container is absent; a "broker unchanged afterwards" check per kind.
   *Built* for Kafka (no consumer group of SAJHA's and no committed offset on the bench's topics), a
   Kafka that runs transactions on one node, a Schema Registry, ActiveMQ Classic (`activemq`) and Artemis
   (`activemq-artemis`): queue depth as produced, nothing dequeued, no consumer, durable subscription or
   subscription queue left. Plan: Redpanda, Apicurio.
6. **Console:** the connection form per kind (*built*); on the Topics page, the decoder chains, decode
   failures, lag, the selector and a browsed queue's depth (*built*).
7. **Docs:** this guide as built, Data Connectors, the Configuration Reference, Tutorial 55 (a Protobuf
   topic and an ActiveMQ queue), glossary terms (broker driver, decoder chain, authentication profile,
   broker test bench, JMS selector, browse subscription). *Built.*

### 16.8 Order of work, in one batch

1. The decoder registry and the broker abstraction, with Kafka moved over unchanged. *Built.*
2. Option declarations, profiles and the test bench. *Built* (the bench for Kafka, a Schema Registry,
   ActiveMQ Classic and Artemis).
3. The formats: JSON hardened (caps, charset, JSON Lines); Protobuf through the registry and with a
   fixed descriptor, for values and keys. *Built.*
4. ActiveMQ Classic topics and queue browse (JSON and Protobuf bodies), then Artemis, then selectors.
   *Built*, with the gaps section 16.5 names.
5. Kafka completed: Kafka-compatible platforms, headers, tombstones, `read_committed`, starting at a
   time. *Built*, with the platforms other than Apache Kafka documented but not verified.

The batch ends as the streaming wave's releases have: the full suite, a drill against real
containers (Kafka, Redpanda, ActiveMQ Classic, Artemis), the guide's as-built pass, the tutorial
step, and a release.

### 16.9 Not in this batch

The formats listed as later in section 16.6. Pulsar, RabbitMQ, NATS JetStream, external Redis
Streams, Kinesis, MQTT, Azure Event Hubs (native AMQP), Google Pub/Sub, IBM MQ, TIBCO EMS and
inbound webhooks. Each is a later `BrokerDriver`, with
its own non-destructive read (Pulsar a non-durable reader, RabbitMQ stream offsets, NATS an
ephemeral ordered consumer). DishtaYantra already has subscribers for most of them, which are a
reference for each driver.

### 16.10 Owner decisions

The owner accepted these recommendations (2026-11-30):

1. **Artemis is in batch A, after Classic.** Artemis topics use STOMP, as Classic does, so they
   come almost free. Artemis queue browsing needs AMQP 1.0 (`python-qpid-proton`) and is the last
   ActiveMQ step, so a problem with it does not hold up the rest.
2. **Queues are peek only.** A queue stream browses what is waiting when it opens, and on each read
   re-browses and emits messages it has not seen, while someone is reading. No materialized queue
   topics: re-browsing a whole queue on a timer with no reader costs the broker work and needs an
   unbounded memory of message ids. Topics can be peek or materialized, as on Kafka.
3. **Jolokia (Classic) and the management API (Artemis) are optional per connection**, with
   read-only credentials as secret references. With them, listing and describing show every
   destination, its depth and its consumer and enqueue counts; without them, listing shows only
   allowlisted destinations, and describing shows what a subscription sees.
4. **Retroactive topic consumers are opt-in per topic** (off by default), for brokers whose
   subscription recovery policy keeps recent messages. With them, `last:N` and `earliest` work on
   an ActiveMQ topic within what the broker keeps. Without them, a topic stream starts from now and
   says so.

---

Copyright © 2025–2030, Ashutosh Sinha. All rights reserved.
