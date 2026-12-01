# SAJHA MCP Server — Streaming Tools

> **Status: built in 8.16.0 to 8.20.0.** The event log on `memory` and `redis`, cursor reads,
> the state view, window digests, conflation, SQL over a window, watches with workflow hand-off
> (and as MCP tasks), readable stream and watch resources, the `internal`, `poll`, `kafka` and
> `federated` sources with Schema Registry decoding, Kafka as a Data Connectors kind, the policy
> `stream` obligation, model-sized results, stream metrics, notices and lint, the recipe for
> proxying streaming vendors' MCP servers, SDK and CLI helpers, a measured rate envelope, a switch
> for every feature and the Streams console pages are built. Still to build, in the streaming wave
> of the [Implementation Plan](Implementation%20Plan.md#7d-wave-17-streaming-tools): more brokers
> (Pulsar among them) and message formats (Protobuf among them), planned as one batch in section 16. Each
> section says which parts are planned. Streams across SAJHA Net are a separate design
> (section 15). Keys are in the
> [Configuration Reference](../getting-started/Configuration%20Reference.md#streaming-tools), routes
> in the [API Reference](../protocol/API%20Reference.md), pages in [Architecture](Architecture.md)
> section 10. A walk-through is [Tutorial 55](../tutorials/TUTORIAL_55_streaming_tools.md).

This document owns the topic: how SAJHA offers realtime feeds (a Kafka or Pulsar topic, a
polled public data source, SAJHA's own events, a proxied server's changing resource) as
governed MCP tools, how an AI agent consumes them, how they are configured and switched off,
and the console pages that manage them. The terms are in the [Glossary](../../GLOSSARY.md):
Streaming tool, Stream source, Stream topic, Stream event log, Stream subscription, Stream
cursor, Window digest, State view, Stream watch, Source lease, Peek read, Materialized topic,
Conflation, Stop reason, Stream hint and Configuration ceiling.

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
server-to-client requests, and REST and A2A are buffered.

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
  (`sajha/streams/sources/__init__.py`); `internal`, `poll` and `kafka` register through it.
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
- **A no-code path is a stretch goal**: a Studio creator or a Describe draft that writes a
  streaming tool config for a poll source or an enabled broker topic. It is placed in the last
  build phase of the wave and may slip; nothing else depends on it.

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
`modes`, `retention`, `read` limits, `digest` fields and `ttl`, plus `topic` (the base name an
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
| kafka | A broker topic, through a connection in Data Connectors | Section 8 |
| pulsar (planned) | A Pulsar topic, the same way | Section 8 |
| federated | A proxied MCP server's resource (`uri`: `sajha-federation://...`): SAJHA subscribes at the upstream when it offers `resources.subscribe`, and on each update (and every `interval_seconds`, default 300) reads the resource and appends an event when its content changed (`sajha/streams/sources/federated.py`) | Only an approved resource is read; the upstream's shared identity is used (per-user credential modes are not offered: the topic is shared); needs `federation.enabled` |

Each kind is a class derived from the source base class and registered under its kind name;
the built-in kinds are registered by the same call a plugin's source uses (section 1A). The base
class asks little of a source: start from a stored position, emit events, report its health,
stop when told.

---

## 4. The stream event log

The state store gains ordered-log operations (append with a maximum length and a TTL, read
after a sequence number, bounds, delete), implemented on two backends:

| `state.backend` | Log | Meaning |
|---|---|---|
| `memory` | A bounded deque per topic in the process | One worker. Streams are per process; start-up says so in the log and the Streams overview shows it |
| `redis` | A Redis stream per topic (`XADD` with an exact `MAXLEN`, entry ids `0-<seq>`, age trimmed in the same Lua script, a sequence counter kept in a hash), with a key expiry | Several workers and hosts |
| `database` | **Not supported.** | The streaming subsystem stays off (below) |

The operations are `log_append`, `log_read`, `log_bounds` and `log_delete` on `StateStore`
(`sajha/core/state/base.py`; `supports_log` says whether a backend has them).

**Why no database log.** By the owner's decision this build adds no table, no schema file
change and no operator step. A database-backed log is a later item on the
[Roadmap](Roadmap.md).

**Streams on the `database` backend.** When `streams.enabled` is true and `state.backend` is
`database`:

- the server starts normally and everything else runs as before;
- the streaming subsystem does not start: no source runs, no streaming tool and no read, watch
  or SQL tool is registered, so a model is never offered a tool that cannot work;
- the two discovery tools stay registered and answer with `available: false` and the reason;
- the warning notice `streams.backend_unsupported` is raised for administrators, naming the
  key to change (`state.backend: redis`, or `memory` on one worker), and links to the Streams
  overview, which shows the same reason in place of its tables;
- `/health` reports the streams state as `unavailable` with the reason.

The same "off with a reason" behaviour applies when streams are enabled on `redis` without a
cursor secret (section 5).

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

A Redis restart or a lost process therefore loses retained events, and readers are told so
with a gap (section 5), never silently.

**Rate envelope.** The target is agent-rate data: after conflation, ones to tens of events a
second per topic and hundreds of topics, not a tick plant. The measured envelope (`tools/bench/
bench_streams.py`) is in [Scaling and State](Scaling%20and%20State.md#streaming-tools) §9: thousands of
events a second per worker on `redis`, tens of thousands on `memory`, so the design target is met with
room. On `redis` a batch of events is appended in one pipelined round trip (`log_append_many`).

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
  every worker; with `redis` and no secret configured, streams stay off with the notice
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

| | 2026-07-28 | 2025-11-25 | REST, A2A, stdio |
|---|---|---|---|
| Open, read, close, watch | `tools/call` | `tools/call` | the tool-execute endpoint, `tasks/send`, `tools/call` |
| Read position | the cursor, in arguments | the same | the same |
| Liveness while waiting | SSE answer with progress | SSE answer or the session stream | none: keep waits short |
| Stream hint | `subscriptions/listen` with `resourceSubscriptions` | `resources/subscribe` and the session's `GET /mcp` stream, on the same worker | stdio: notification lines; REST, A2A: none |
| Watch as a task | yes (tasks extension) | a watch id to poll | a watch id |
| Resume | read again with the cursor | the same | the same |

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
| SAJHA Net | Streaming and shared stream tools are never offered into a net, and a stream call forwarded from another instance is refused (section 15) |

---

## 8. Kafka and Pulsar

Broker access is a connection kind in Data Connectors, not a second configuration: the
connection record, secret references, masking rules and the admin page are the ones in
`sajha/connectors/`. The `kafka` kind is built (`sajha/connectors/broker.py`, driver
`confluent-kafka`, imported only when used); `pulsar` is planned. The record's fields are in
[Data Connectors](Data%20Connectors.md) section 9.1; this guide owns the stream contract.

- **Generated tools per connection**, named like the SQL connectors' tools:
  `<id>__list_topics`, `<id>__describe_topic` (partitions with their low and high offsets, the
  message count, whether the topic's stream is enabled and materialized) and `<id>__stream` (a
  streaming tool with `"topic": "<id>/{topic}"`, so each broker topic is its own topic to
  administer, keyed by the message key for the state view). The stream tool is held back while
  `streams.sources.kafka.enabled` is off.
- **Topic allowlist.** A connection exposes only the topics `allow.topics` names (nothing until
  one is named; never a broker-internal `__` topic), and a topic is served only after an
  administrator enables it (section 11).
- **Peek read** (the default): the topic's source runs only while someone reads or watches it.
  On first start it reads the last messages of each partition (up to the topic's retention, at
  most 500), then follows the head; it stops a linger time after the last reader. A
  per-read seek with no log at all is not built.
- **Materialized topic** (an administrator's mark): the source runs with no reader, from the
  earliest offset, and keeps the state view, so `state`, `digest`, watches and hints cover the
  topic. The topic is then read once with the connection's identity, and who may see it is
  decided by SAJHA's roles and policy, not by the broker's ACLs per reader.
- **Never mutating.** Partitions are assigned by hand (no consumer-group membership), the group
  id is throwaway, auto-commit and offset storing are off, nothing is ever committed; offsets
  live in the stream's stored position. A test against a real broker checks that no group of
  SAJHA's exists afterwards. For Pulsar (planned): a non-durable reader with no acknowledgement.
- **Decoding.** A key or value in the Schema Registry wire format is decoded through the
  connection's registry (`options.schema_registry_url`, basic auth with
  `options.schema_registry_user` and `secrets.schema_registry_password`): Avro (with `fastavro`)
  and JSON Schema; schemas are fetched by id once per process. Protobuf, a missing registry or an
  unknown id give a size-marked stub `{"_encoded": "schema-registry", "schema_id", ...}` with the
  reason. Anything else becomes JSON when it is JSON, else text, else a size-marked stub.
  `<id>__describe_topic` shows the topic's key and value schemas (subjects `<topic>-key` and
  `<topic>-value`).
- **Events** carry `key`, `value` (masked), `partition`, `offset` and `timestamp`.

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
| Topics | Every topic of every streaming tool, every topic with a record, and every live one: enabled, peek or materialized, retention and idle TTL against the ceilings, size; templated tools (a broker connection's `<id>/{topic}`) with a form to enable a topic by name | Enable or disable; change retention and TTL; set or clear the materialize mark; purge the log |
| Subscriptions | Who holds each, its tool, topic and mode, the policy source it was opened from, age, idle time, cursor position against the head, reads, events and bytes served | Force-close, with a reason the owner sees at the next read |
| Watches | Owner, condition, state (armed, paused, fired, expired), fires, what it hands off to, expiry; the fire history of one | Pause, resume, delete |
| Settings | Every feature switch and limit: the configured value, where it came from (environment, file, default), the runtime override and the effective value; which keys need a restart | Switch off or lower, and restore, within the configured ceiling |
| Data connectors (existing page, `sajha/web/templates/admin/connectors.html`) | The `kafka` kind in its Kinds list with whether `confluent-kafka` is installed; for it the form asks for bootstrap servers, SASL user and password reference, allowed topics and masking by field; Browse lists topics, describe shows one | Save, test, delete as today; "Manage in Streams" opens the Topics page filtered to the connection |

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
  client with the tasks extension can instead follow the watch as an MCP task (section 6).
- **Model-sized results.** When the caller is a model (the policy source `ask` or `openai_api`), a
  result holds at most 50 events or rows and fits Ask SAJHA's `ai.ask.max_result_chars`, and a read
  waits at most 5 s: a model's run has a time budget, and a longer wait is what a watch is for
  (`_model_defaults` in `sajha/streams/service.py`).
- **Ask SAJHA** runs inside its step, call and time limits
  ([Intelligence Layer](Intelligence%20Layer.md)), so it reads state and digests in one call
  and, for a monitoring request, proposes a watch through its existing confirmation for
  tools that are not read-only (the watch tool is not read-only). Ask SAJHA defaults tuned for
  streams are planned.

```
-> tools/call hazards_earthquakes_stream {"min_magnitude": 5, "mode": "events"}
<- {"stream_id": "st_M3x9", "cursor": "c1.AAA", "events": [], "stop_reason": "caught_up"}

-> tools/call sajha_stream_read {"stream_id": "st_M3x9", "cursor": "c1.AAA", "wait_ms": 15000}
<- {"cursor": "c1.AAB", "events": [{"seq": 412, "data": {"magnitude": 5.6}}],
    "stop_reason": "caught_up", "lag": 0}
```

---

## 13. Limits of this design

- Not push. Latency is the poll interval or the long-poll wait.
- No event log on the `database` state backend (section 4); `memory` is one worker.
- Retained events do not survive a Redis restart or, on `memory`, the process.
- At-least-once, with explicit gaps; no exactly-once.
- A waiting read holds a worker thread; the caps in section 10 bound it.
- No continuous stream processing, no broker administration, no produce to a topic.
- No freshness or throughput parity with a managed streaming platform is claimed.
- Streaming tools are not exported over SAJHA Net: they are left out of every net catalog and a
  stream call forwarded from another instance is refused. The design for streams across a net is
  [section 15](#15-streams-across-sajha-net-design-not-built).
- A poll source never wraps another server's tool (a SAJHA Net or proxied server's tool).
- Not yet built: brokers beyond Kafka and formats beyond Avro, JSON Schema, JSON and text (section 16).
- A session's stream hints need its `GET /mcp` stream on the worker that took the
  subscription, as for every resource subscription on that era.

---

## 14. Tests

- `tests/test_stream_log.py`: the log operations on `memory`, fakeredis and a real Redis
  (sequence numbers, reads after a sequence, trimming by length and age, whole-log expiry, delete),
  and no log on `database`.
- `tests/test_streams.py`, on `memory` and fakeredis: open, read and close; start positions;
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
  file; switches holding tools back and admitting them again; only the discovery tools on
  `database`.
- `tests/test_streams_kafka.py`, against a single-node broker (`SAJHA_TEST_KAFKA`, default
  `localhost:9092`; skipped when none answers): listing and describing within the allowlist,
  streaming with masking, the state view, new messages while reading, and no consumer group of
  SAJHA's left on the broker; with a registry at `SAJHA_TEST_SCHEMA_REGISTRY` (default
  `http://localhost:58081`), Avro and JSON Schema values decoded and masked.
- `tests/test_streams_console.py`: every page with streams on and off, the settings and topic
  APIs, ceilings, the gate re-applied at once, administrators only.

Planned: protocol-era and stdio tests of the shared tools, the adversarial cases in the
[Adversarial QA Plan](Adversarial%20QA%20Plan.md), a broker container in CI, and the benchmark.

---

## 15. Streams across SAJHA Net (design, not built)

> **Status: design, not built** ([Roadmap](Roadmap.md) L63). No key, flag, record or refusal
> named in this section exists. It describes how a streaming tool hosted on one instance of a
> net would be used from another, on top of SAJHA Net as built ([SAJHA Net](SAJHA%20Net.md),
> [SAJHA Net Protocol](../protocol/SAJHA%20Net%20Protocol.md)).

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

- **Export is explicit.** A streaming tool crosses only when an export rule names it and
  carries `streams: true`, to peers that list a new feature flag, `streams`
  ([feature flags](../protocol/SAJHA%20Net%20Protocol.md#62-feature-flags)). A wildcard rule
  never exports one. The shared `sajha_stream_*` tools are never exported: each instance uses
  its own, and a host serves them to a peer only for a subscription that peer opened.
- **The handle is issued by the home and pinned to one host.** The home's own read, close
  and list tools recognise a remote handle; read and close go to the pinned host by the
  qualified route, which never falls back
  ([names and resolution](SAJHA%20Net.md#82-names-and-resolution)); list answers from the
  home's records with no hop. Resolution, preferences and the
  [waterfall fallback](SAJHA%20Net.md#91-waterfall-fallback) apply to opening by plain name
  only. A live stream is never moved to another host: when its host is unreachable the read
  fails retryably and the handle stays valid; when its host has left, been blocked, or the
  tool is withdrawn or quarantined ([one name, one contract](SAJHA%20Net.md#87-one-name-one-contract)),
  the stream ends with the reason and a suggested start position for opening again.
- **The cursor is the host's, wrapped by the home.** The host signs and verifies it under its
  own secret, which never leaves it. The home wraps it in its own signed envelope bound to
  the home user and the home handle, so a forged or foreign cursor is refused without a hop.
  The wrapping protects integrity, not secrecy.
- **The host owns the subscription under a net binding**: the net, the sending instance and
  the user the host resolved, as a host-held task is owned
  ([protocol §15.6](../protocol/SAJHA%20Net%20Protocol.md#156-progress-cancellation-input-and-tasks);
  `sajha/net/integration/tasks.py`). It is not mixed with the same account's local
  subscriptions, and another instance or user naming it gets the answer for a subscription
  that does not exist. Identity is resolved again on every read
  ([identity resolvers](SAJHA%20Net.md#102-user-identity-identity-resolvers),
  [users across instances](SAJHA%20Net.md#113-users-across-instances)). Where a setting makes
  many home users one identity at the host (the test admin key, a per-member key, remote
  administrators), isolation between them is the home's, through its handle and wrapped
  cursor.
- **Both ends govern every read.** The home re-checks access, policy, import rules and
  blocks, and applies residency on arrival. The host runs its whole processing order
  ([protocol §15.4](../protocol/SAJHA%20Net%20Protocol.md#154-host-processing-order)) with the
  export rule of the streaming tool the subscription belongs to. Residency uses the streaming
  tool's data classes, is decided before a subscription is created, and by default refuses a
  classified stream; redaction (digests computed after it) and digest-only are options. The
  home stores no events of a remote stream and never caches its results.
- **Audit on both sides is linked** by each call's trace id
  ([observability and audit](SAJHA%20Net.md#16-observability-and-audit)), by the pair of
  handles recorded at both ends, and by the transcript digest the host returns with every
  read and at close.
- **Waiting reads** use the existing signed event stream of a forwarded call. The wait is
  clamped below the hop's deadline, and both sides cap waiting reads, the host per sending
  instance.
- **Watches** are armed and evaluated at the host, under the net binding. The home follows
  them with a periodic signed call per host and owner, and runs any workflow hand-off on the
  home side as the home user. Hand-off at the host for a watch armed through the net is off
  by default.
- **Not in the first build:** re-export and bridges
  ([hops and re-export](SAJHA%20Net.md#14-hops-the-call-chain-budget-re-export-and-bridges)),
  hints across a net, SQL over a remote window, sponsored servers. Each read is one hop
  under the existing hop and call-chain budget.

### Protocol and configuration

The additions are additive: the feature flag; a stream offer in a streaming tool's catalog
metadata; a marker on a forwarded call of a shared tool that names the subscription it
continues; refusal reasons for an unknown, closed or wrongly addressed subscription. An
instance that does not list the flag never receives streaming tools in a catalog, so older
peers are unaffected. It is defined for 2026-07-28 hops only, as streaming, input requests
and tasks are.

It is off by default under a planned `sajhanet.streams.*` group, with separate switches for
serving and consuming, the modes offered to peers (raw events not offered by default), the
policy for classified streams, limits per sending instance and per user, shorter lifetimes
than local ones, and switches for watches and host-side hand-off. The Streams and SAJHA Net
console pages gain an origin column, remote handles and a stream badge; no new page.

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

Order: the remaining single-server phases of the streaming wave come first, then this design.

### Until it is built

Since 8.16.0, streaming tools and the shared stream tools are left out of every net catalog
(`_is_stream_tool` in `sajha/net/integration/catalogs.py`), a stream call forwarded from another
instance is refused (`StreamService.refuse_net`), and a poll source refuses another server's tool
as its target. No stream result is therefore a remote result to cache.

---

## 16. Brokers and message formats: the plan (not built)

> **Status: plan, not built** ([Roadmap](Roadmap.md) L65 to L67). The owner decided (2026-11-30) to
> build brokers and formats together in one batch rather than one at a time. Pulsar and Protobuf,
> earlier separate items, are part of it. Package names below were checked to exist; each one's
> licence and maintenance are checked when it is adopted.

### 16.1 What exists

One broker kind, `kafka` (section 8), and one decoder: Confluent Schema Registry wire format (Avro,
JSON Schema), else JSON, else text, else a size-marked stub (`sajha/connectors/broker.py::decode`).
Decoding lives inside the Kafka module; there is no decoder registry yet.

### 16.2 Principles that carry over

- **Every broker is a source kind and a Data Connectors kind**, behind the same contract as Kafka:
  `<id>__list_topics`, `<id>__describe_topic`, `<id>__stream`, an allowlist, masking by field, peek and
  materialized topics, the `streams.sources.<kind>.enabled` switch, pluggable through
  `register_source_kind` (section 1A).
- **Reading never changes the broker.** Each kind uses its broker's non-destructive read, or is not
  offered: no acknowledgement, no committed offset, no durable subscription, no queue drained.
- **Decoding is separate from brokers.** A decoder registry (`register_decoder(name, cls)`, pluggable
  like source kinds) turns bytes plus headers into a value; a connection names its decoder chain, and
  every broker kind uses the same chain. Masking runs after decoding, before storage.
- **Every result says how a value was decoded** when it was not plain JSON (`_decoded_by`), and a value
  that fails is a size-marked stub with the reason, counted in `sajha_stream_decode_errors_total`.

### 16.3 Brokers

| Broker | Non-destructive read SAJHA would use | Python package | Local test image | Priority |
|---|---|---|---|---|
| Kafka-compatible: Redpanda, Amazon MSK, Confluent Cloud, Azure Event Hubs (Kafka endpoint), WarpStream | the `kafka` kind as built; per-platform auth profiles: SASL/SCRAM, SASL/OAUTHBEARER, MSK IAM | `confluent-kafka`; `aws-msk-iam-sasl-signer-python` for MSK IAM | Redpanda (to pull) | P1: verify and document, add auth profiles |
| Apache Pulsar | a non-durable `Reader` from a message id: no subscription cursor, no acknowledgement; Pulsar's own schemas decoded by the client | `pulsar-client` | `apachepulsar/pulsar:4.0.4` (pulled) | P1 |
| RabbitMQ streams (`x-queue-type: stream`) | stream offsets (`x-stream-offset`), which reading does not consume | `rstream` (stream protocol) or `pika` (AMQP 0.9.1 with offsets) | `rabbitmq:4.1-management-alpine` | P2 |
| RabbitMQ classic and quorum queues | a "tap": an exclusive, auto-delete queue bound to the exchange that feeds the queue, so the real queue is untouched; it sees messages from the moment it is bound | `pika` / `aio-pika` | same | P2 |
| NATS JetStream | an ephemeral ordered consumer (no durable name, no acknowledgement) | `nats-py` | `nats:2.10-alpine` | P2 |
| Redis Streams (an external Redis) | `XRANGE` / `XREAD` without a consumer group | `redis` (already used) | `redis:8.2` | P2 (cheap) |
| Amazon Kinesis Data Streams | `GetShardIterator` + `GetRecords` (no lease table, no checkpoint) | `boto3` | LocalStack (to pull) | P2 |
| Inbound webhooks (a new `webhook` kind) | SAJHA receives signed POSTs and appends them to a topic; the same signing as workflow webhooks | none | none | P2 |
| ActiveMQ Classic, Artemis | topics: a non-durable subscription; queues: browse only (Artemis over AMQP 1.0 with the "copy" distribution mode), never consume | `stomp.py`; `python-qpid-proton` for AMQP 1.0 | `apache/activemq-classic`, `apache/activemq-artemis` | P3 |
| MQTT (IoT) | a clean-session, non-persistent subscription; retained messages give the current value per topic | `paho-mqtt` | Mosquitto (to pull) | P3 |
| Azure Event Hubs (native AMQP) | a reader with checkpointing off (or the Kafka endpoint, P1) | `azure-eventhub` | none (cloud) | P3 |
| Google Cloud Pub/Sub | pull acknowledges, so only an administrator-provided subscription dedicated to SAJHA, read and acknowledged there (it changes that subscription only); `seek` for replay | `google-cloud-pubsub` | the Pub/Sub emulator | P3 |
| Database change data capture | through Debezium into Kafka (works today); a native PostgreSQL replication slot is not offered (it holds WAL on the database) | none | none | covered |

### 16.4 Message formats

| Format or registry | Where the schema comes from | Package | Priority |
|---|---|---|---|
| JSON, text, size-marked binary stub | none | none | built |
| Confluent Schema Registry: Avro, JSON Schema | registry by id | `fastavro` | built (8.17.0) |
| Confluent Schema Registry: Protobuf | registry by id, as a serialized descriptor (`?format=serialized`), turned into a message class at run time; the message-index prefix of the wire format read first; imports resolved | `protobuf` (installed) | P1 |
| Message headers (Kafka, AMQP, Pulsar properties) | the message | none | P1: exposed as `headers`, decoded as text, masked like fields |
| CloudEvents, structured (JSON) and binary mode (`ce_` headers) | the envelope | `cloudevents` or a small parser | P1: unwrapped to `data` plus the `ce_` attributes |
| Pulsar's built-in schemas (Avro, JSON, primitives) | the topic | `pulsar-client` | P1, with Pulsar |
| Apicurio Registry (its Confluent-compatible API) | registry | as Confluent | P2: verify |
| Avro or Protobuf with a fixed schema from configuration (no registry) | the connection record | `fastavro`, `protobuf` | P2 |
| AWS Glue Schema Registry (its own wire header) | registry | `boto3` | P3 |
| Azure Schema Registry (Avro, a content type with the schema id) | registry | `azure-schemaregistry` (to check) | P3 |
| MessagePack, CBOR | none | `msgpack`, `cbor2` | P3 |
| CSV lines, XML | the connection record (columns); XML parsed safely | `defusedxml` | P3 |
| Compression (gzip, snappy, lz4, zstd) | the client library | `confluent-kafka` handles it; others per client | P1: verify per broker |
| Client-side field encryption | key management | none | not planned: values stay ciphertext, marked |

### 16.5 Shared work the batch needs first

1. **The decoder registry** (a planned `decoders` package under `sajha/streams`), moving today's decoding out of the Kafka module
   unchanged, with the per-connection chain, `_decoded_by`, and the decode-error metric and notice.
2. **A broker base class** for connections, taking what the Kafka kind repeats (allowlist, topic listing
   and description, peek and materialized starts, the stored position) so each new kind is small.
3. **Auth profiles** in the connection record (SASL/SCRAM, OAUTHBEARER, mTLS, cloud identities) as
   secret references only.
4. **A test bench of broker containers** (Kafka, Redpanda, Pulsar, RabbitMQ, NATS, ActiveMQ, Mosquitto,
   LocalStack, Redis, a Schema Registry) behind one fixture, each test skipped when its container is
   absent, and a "the broker is unchanged afterwards" check per kind, as the Kafka test has.
5. **Console:** the Data Connectors form per kind; decode errors and the decoder chain on the Topics page.

### 16.6 Proposed order, in one batch

- **Batch A (P1):** sections 16.5.1 to 16.5.4; Protobuf, headers, CloudEvents; Kafka-compatible
  platforms verified with auth profiles; Pulsar with its schemas; compression verified.
- **Batch B (P2):** RabbitMQ streams and the classic-queue tap, NATS JetStream, external Redis
  Streams, Kinesis, the inbound webhook kind; fixed-schema Avro and Protobuf; Apicurio.
- **Batch C (P3):** ActiveMQ and Artemis, MQTT, Event Hubs native, Google Pub/Sub, Glue and Azure
  registries, MessagePack, CBOR, CSV, XML.

Each batch ends as the streaming wave's releases have: the full suite, a drill against real
containers, the guide's as-built pass, a tutorial step per new kind, and a release.

### 16.7 Decisions for the owner

1. Which brokers your estate actually runs, to reorder batches B and C (RabbitMQ and ActiveMQ already
   run locally here).
2. Whether the RabbitMQ classic-queue "tap" (an extra bound queue at the broker) is acceptable, given
   that it is a change at the broker, even though it never touches the real queue.
3. Whether Google Pub/Sub's dedicated-subscription model (SAJHA acknowledges on a subscription made
   for it) is acceptable, or Pub/Sub stays out.
4. Whether the inbound webhook kind belongs in this batch or with SAJHA Net streams (L63).

---

Copyright © 2025–2030, Ashutosh Sinha. All rights reserved.
