# MCP Studio Stream Tool Creator Guide

The Stream creator writes a **streaming tool**: a realtime feed that a caller opens like any tool
and reads with a cursor. There is no code and no JSON to edit: the page writes one config file in
`config/tools/` whose `implementation` is `sajha.streams.tool.StreamingTool` and which carries a
`stream` block. What each key of that block means, how a stream is opened, read, kept and governed
is owned by [Streaming Tools](../architecture/Streaming%20Tools.md) (section 3 for the block and the
source kinds, section 4 for retention); this guide covers only the form.

Where Studio lives, deploying, permissions and ownership are covered once in the
[MCP Studio User Guide](MCP%20Studio%20User%20Guide.md). The page is `/studio/stream`
(**MCP Studio → Streaming tool**) and needs the `studio:stream` permission (or `studio:*`).

**The creator exists only while streams are on.** With `streams.enabled` false, or
`streams.studio.enabled` off, the menu item, the Studio home card and the sub-navigation chip are
not shown and every route of the creator answers 404 (`creator_off` in `sajha/auth/__init__.py`).
`streams.studio.enabled` is a switch under the configuration ceiling: an administrator may turn it
off on the Streams settings page and back on, never on when configuration has it off
([Configuration Reference](../getting-started/Configuration%20Reference.md#streaming-tools)). When
streams are on but cannot run here (the `database` state backend, or `redis` without a cursor
secret) the page says why at the top, and a deploy is refused because the registry would hold the
tool back.

---

## Form reference

### 1. Where the events come from

The **Source kind** list is the source registry (`sajha.streams.sources.kinds`), not a list in the
creator: every kind registered with `register_source_kind`, the built-in ones and a plugin's, is
offered. A kind switched off (`streams.sources.<kind>.enabled`) is shown greyed with the reason.
The fields below it are the ones the kind's class declares (`StreamSource.FORM`, in
`sajha/streams/sources/`); a kind that declares none is still offered and asks for its
`stream.source` settings as a JSON object, so a new kind appears here without a change to the
creator. The built-in kinds ask for:

| Kind | Fields |
|---|---|
| `poll` | **Tool to poll** (this server's own tools you may call: not a streaming tool, not a proxied server's), its **Fixed arguments** (a field per argument of its input schema), **Interval** (never below `streams.sources.poll.min_interval_seconds`; a lower value is warned about, and raised at run time), **Where the list is** and **An item's id** and **time** (offered from the tool's output schema when it has one: the lists in it, then the fields of the chosen list's items). **Key arguments**: arguments of the polled tool a caller may set when opening the stream, each value its own topic (`stream.key`; copied into the new tool's input schema). |
| `kafka` | **Connection** (an enabled kafka connection of [Data Connectors](../architecture/Data%20Connectors.md); a non-admin needs access to its `<id>__stream` tool) and **Broker topic** (from the broker's topic list filtered by the allowlist, or the names the allowlist spells out when the broker does not answer). The tool reads that one topic (`stream.source.topic`); it is not the connection's `<id>__stream` and has its own topic, named after the tool. |
| `activemq` | As `kafka`, with an enabled activemq connection and a **Destination** (`topic/<name>` or `queue/<name>`, from management or the allowlist), and an optional **Selector**: a JMS selector the broker applies (headers and properties compared with literals; the grammar is in [Streaming Tools](../architecture/Streaming%20Tools.md) §16.5), checked as the form changes. A queue is browsed, never consumed. |
| `change_feed` | **Connection** (an enabled SQL connection of [Data Connectors](../architecture/Data%20Connectors.md) whose `stream` switch is on; a non-admin needs access to its `<id>__describe_table` tool), **Table** (from the connection's allowlist), **High-water-mark column** (a column that only grows: an id or an updated-at timestamp), **Key column** (the row's identity; set **Key field** to `$.<key column>` for the state view), **Interval** (never below `streams.sources.change_feed.min_interval_seconds`) and **Start** (`now` or `beginning`). The check refuses a table outside the allowlist and a watermark or key column the table lacks or masks. How it reads: [Data Connectors](../architecture/Data%20Connectors.md) §8A. |
| `internal` | **Event kinds** (none ticked: all) and **URI prefix**. |
| `federated` | **Proxied resource** (an approved resource of a proxied MCP server) and how often to also read it. |

### 2. The tool

**Name** (lowercase letters, digits and underscores; free in the root and every tool folder) and
**Description**. The sentence that tells a caller how to read and close a stream is added to the
description for you. The **Folder** field at the top files the config (Unfiled: the root).

### 3. How callers read it

**Key field** (the event field the state view is keyed by; suggested from the poll tool's item
fields or the kind's event fields, for example `$.key` for Kafka), **Modes** (`state` needs a key
field) and **Default mode** (`stream.default_mode`; automatic: state when keyed, else digest). A
mode switched off on this server (`streams.modes.*`) is warned about.

### 4. What is kept

**Events kept** and **Oldest event kept** (`stream.retention`), each within the configured ceilings
`streams.retention.max_events_limit` and `streams.retention.max_age_limit_seconds`, checked by the
same code the Topics page uses (`sajha.streams.topics.check`); **Conflation interval** (empty or 0:
off; on, the latest event per key field is kept per interval, `stream.conflate`). Read limits
(`stream.read`) are set to the server's limits (`streams.limits.*`, `streams.long_poll.max_wait_ms`).

### 5. Digest fields

Optional rows of a field path and its aggregates (`count`, `first`, `last`, `min`, `max`, `mean`,
`sum`, `change`, `ohlc`, `distinct`, `top:K`): `stream.digest.fields`. With none, the digest picks
fields itself.

### 6. Its topic

A new topic serves nothing until it is enabled, unless `streams.topics.default_enabled` is on.
An administrator may tick **Enable its topic when it is deployed** and **Materialized** (the source
runs with no reader; offered while `streams.topics.allow_materialize` is on); otherwise the topic is
a peek read and an administrator enables it on **Streams → Topics**. A non-admin who sends either
is refused.

### 7. Check and the generated config

Every change rebuilds the config (`POST /admin/studio/stream/build`) and shows it on the right,
with the policy decision for the deploy. The check is the code the loader and lint run, not a copy:

- `validate_block` (`sajha/streams/tool.py`): what makes the loader refuse a streaming tool, and
  lint's `stream-config` rule, including each source kind's own `validate`;
- `lint_tool` (`sajha/quality/lint.py`): the schema linter's rules for any tool;
- `gate.refusal` (`sajha/streams/gate.py`): whether the registry would hold the tool back now
  (lint's `stream-held`), for example while its source kind is switched off;
- `topics.check` (`sajha/streams/topics.py`): the retention ceilings.

Each message is shown under the field whose config path it names (`stream.source.items` under
**Where the list is**, `stream.retention` under the retention fields, and so on); one that names
no field is shown above the config. The creator adds only checks of what the pickers chose: the
tool exists and you may call it, the connection and topic are allowed, the resource is approved,
the name is free.

### 8. Review and deploy

**Deploy** (`POST /admin/studio/stream/deploy`) goes through Describe a tool's gate
([Tool Generation](../architecture/Tool%20Generation.md) §6): you tick that you reviewed the config
(`approve: true`); the request names the hash of the config you reviewed and is refused (409) if
the config built from the form is no longer that one; a config with errors is refused; and the
[policy engine](../architecture/Policy%20and%20Audit.md) must allow the pseudo tool call
`studio.deploy` with `{"tool": <name>, "kind": "stream"}`: `deny` refuses, `require_approval` asks
an administrator other than you on the Approvals page, and deploying again consumes the grant. So an
operator who wants every streaming tool a developer makes approved writes one `studio.deploy` rule
for `kind: stream`.

Then the config is written through the storage layer into the chosen folder and loaded; if it does
not load it is removed and the error returned. It records `metadata.created_by` and
`metadata.studio_creator: stream`, the deploy is audited (`studio.stream.deploy`), and Studio's
ordinary delete (`POST /admin/studio/delete`) removes it. A deployed tool is not edited in the
creator; delete it and make it again, or edit its file.

---

## Related documentation

- [Streaming Tools](../architecture/Streaming%20Tools.md): the tool contract, source kinds, the log, modes, governance
- [Tutorial 55](../tutorials/TUTORIAL_55_streaming_tools.md): a Kafka topic as a governed stream, with a Studio step
- [MCP Studio User Guide](MCP%20Studio%20User%20Guide.md): permissions, ownership, deploy and delete
- [API Reference](../protocol/API%20Reference.md): the endpoints this page uses

---

Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
