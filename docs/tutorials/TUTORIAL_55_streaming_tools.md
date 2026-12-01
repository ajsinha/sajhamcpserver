# Tutorial 55: Read a Kafka Topic as a Governed Stream

Turn a Kafka topic into a stream an AI agent can use (and, in step 12, an ActiveMQ queue): switch streams on with Redis as the state
store, add the broker as a data connection, enable one topic, open the stream and read it with a
cursor, see the masked field, the current state per key and a gap, arm a watch that starts a
workflow, follow it in the console and the audit, and switch it off again. The design (the event
log, cursors, digests, the state view, watches, every switch) is in
[Streaming Tools](../architecture/Streaming%20Tools.md); broker connections are in
[Data Connectors](../architecture/Data%20Connectors.md) section 9.1.

**What was verified.** Every step below was run as written against a server started from a
checkout with two workers (`--workers 2`), Redis 8.2 as the state store and a single-node Kafka
broker (Confluent's community image) on `localhost:9092`; the outputs are from that run, shortened.
The broker commands use the Confluent image's tool names (`kafka-topics`,
`kafka-console-producer`); with the Apache image they are `/opt/kafka/bin/kafka-topics.sh` and so
on.

## What you'll learn

- Why a stream is read with bounded calls and a cursor, not pushed at a model
- How a Kafka connection becomes `orders__list_topics`, `orders__describe_topic` and `orders__stream`
- How masking, the state view and a gap look in a result
- How a watch starts a workflow, and how to switch every part off
- How to make a tool over one topic in MCP Studio, with no code
- How a Protobuf topic decodes through the Schema Registry, with no compiler
- How an ActiveMQ queue is browsed, never consumed, and filtered at the broker by a selector

## Prerequisites

- A SAJHA checkout with its virtual environment and an admin sign-in
  ([Tutorial 1](TUTORIAL_01_getting_started.md)); `pip install "confluent-kafka>=2.4" "redis>=5"`
- Docker, with Redis and a single-node Kafka broker running; for example
  `docker run -d --name sajha-redis -p 6379:6379 redis:8.2` and a broker container named
  `kafka` listening on `localhost:9092`
- `curl`, and a token (after step 2):

```bash
export SAJHA=http://localhost:3002
export TOKEN=$(curl -s -X POST $SAJHA/api/auth/login -H 'Content-Type: application/json' \
  -d '{"user_id":"admin","password":"<your password>"}' | python -c 'import sys,json;print(json.load(sys.stdin)["token"])')
call() { curl -s $SAJHA/api/tools/execute -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d "$1"; echo; }
```

## Steps

### 1. Write some events

```bash
docker exec kafka kafka-topics --bootstrap-server localhost:9092 --create --topic orders.status --partitions 3
for i in 1 2 3 4 5 6; do
  echo "A-$i:{\"order_id\":\"A-$i\",\"status\":\"NEW\",\"total\":$((i*10)),\"card_number\":\"4111111111111111\"}"
done | docker exec -i kafka kafka-console-producer --bootstrap-server localhost:9092 \
  --topic orders.status --property parse.key=true --property key.separator=:
```

### 2. Switch streams on, with Redis as the state store

Streams are off by default and run on any state backend: `memory` (one worker), `redis` or `database`. With
a shared backend, every worker must sign cursors with the same secret:

```bash
export SAJHA_STATE_BACKEND=redis
export SAJHA_STATE_REDIS_URL=redis://localhost:6379/0
export SAJHA_STREAMS_ENABLED=true
export SAJHA_STREAMS_CURSOR_SECRET=$(python -c 'import secrets;print(secrets.token_hex(32))')
export SAJHA_STREAMS_SOURCES_KAFKA_ENABLED=true
export SAJHA_STREAMS_WATCHES_WORKFLOW_HANDOFF=true
python run_sajha_web.py --workers 2
```

`curl -s $SAJHA/health` now has `"streams": {"state": "available", "per_process": false, ...}`, and
**Admin → Streams** shows the state `on` and the backend `redis`. Without Redis,
`SAJHA_STATE_BACKEND=database` works too (the log is two tables of the schema file): the same
steps run, and a read waiting on one worker for an event appended on another returns up to one
`state.database.poll_interval_ms` later. Try it the wrong way once: unset
`SAJHA_STREAMS_CURSOR_SECRET` and restart; SAJHA starts and works as before, the notice
`streams.cursor_secret_missing` is raised, and `/health` says `unavailable`. Put the secret back.

### 3. Add the Kafka connection

On **Admin → Data connectors → Add**, choose the kind `kafka`: Id `orders`, Bootstrap servers
`localhost:9092`, Allowed topics `orders.*`, Masking `card_number = partial`. Or with the API:

```bash
curl -s $SAJHA/api/connectors -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{
  "id": "orders", "kind": "kafka", "title": "Orders bus", "options": {"bootstrap_servers": "localhost:9092"},
  "allow": {"topics": ["orders.*"]}, "masking": [{"column": "card_number", "mode": "partial"}], "create": true}'
```

```json
{"connection": "orders", "added": ["orders__list_topics", "orders__describe_topic", "orders__stream"], "success": true, ...}
```

With several workers the others load the new tools within a few seconds. Then:

```bash
call '{"tool":"orders__list_topics","arguments":{}}'
```

```json
{"success": true, "result": {"connection": "orders", "topics": [{"topic": "orders.status", "partitions": 3}], "count": 1}}
```

### 4. Enable the topic

A topic serves nothing until an administrator enables it:

```bash
call '{"tool":"orders__stream","arguments":{"topic":"orders.status"}}'
```

```json
{"success": false, "error": "the topic orders/orders.status is not enabled; an administrator enables it on the Streams > Topics page (/admin/streams/topics)"}
```

On **Streams → Topics**, enter `orders/orders.status` under "Enable a topic by name" (or
`POST /api/streams/topics/orders%2Forders.status` with `{"enabled": true}`). Describe it:

```bash
call '{"tool":"orders__describe_topic","arguments":{"topic":"orders.status"}}'
```

```json
{"success": true, "result": {"topic": "orders.status", "partitions": [{"partition": 0, "low": 0, "high": 2, "messages": 2}, ...],
 "messages": 6, "stream_tool": "orders__stream", "stream_topic": "orders/orders.status", "stream_enabled": true, "materialized": false}}
```

### 5. Open the stream and read with a cursor

```bash
call '{"tool":"orders__stream","arguments":{"topic":"orders.status","mode":"events","start":"earliest","max_events":3}}'
```

```json
{"success": true, "result": {"stream_id": "st_...", "topic": "orders/orders.status", "mode": "events",
 "events": [{"seq": 1, "data": {"key": "A-1", "value": {"order_id": "A-1", "status": "NEW", "total": 10,
   "card_number": "************1111"}, "partition": 0, "offset": 0, ...}}, ...],
 "stop_reason": "max_events", "lag": 3, "cursor": "c1....", ...}}
```

The card number is masked before the event was stored; `stop_reason` says why the result ended and
`lag` how many events are behind it. Read on with the cursor (`ID` and `CUR` from the result):

```bash
call "{\"tool\":\"sajha_stream_read\",\"arguments\":{\"stream_id\":\"$ID\",\"cursor\":\"$CUR\",\"max_events\":10}}"
```

The next three events come back with `stop_reason: caught_up`. Run the same call again with the
same cursor: the same events come back, on whichever worker answers, because the read position is
in the cursor. The broker is unchanged; there is no consumer group of SAJHA's:

```bash
docker exec kafka kafka-consumer-groups --bootstrap-server localhost:9092 --list | grep -c sajha    # 0
```

The current state, one row per message key, in one capped call:

```bash
call "{\"tool\":\"sajha_stream_read\",\"arguments\":{\"stream_id\":\"$ID\",\"cursor\":\"$CUR\",\"mode\":\"state\",\"fields\":[\"value.order_id\",\"value.status\"]}}"
```

```json
{"success": true, "result": {"rows": [{"key": "A-6", ...}, {"key": "A-5", ...}, ...], "total_keys": 6, "stop_reason": "caught_up", ...}}
```

### 6. Wait for the next event

A read can wait (`wait_ms`, capped by `streams.long_poll.max_wait_ms`). Start one, and write an
event from another terminal while it waits:

```bash
call "{\"tool\":\"sajha_stream_read\",\"arguments\":{\"stream_id\":\"$ID\",\"cursor\":\"$CUR\",\"wait_ms\":15000}}"
printf 'A-7:{"order_id":"A-7","status":"NEW","total":70}\n' | docker exec -i kafka kafka-console-producer \
  --bootstrap-server localhost:9092 --topic orders.status --property parse.key=true --property key.separator=:
```

The waiting read returns the new event a few seconds later (the source reads the broker about once
a second), with `stop_reason: caught_up`. If nothing arrives, it returns empty with
`stop_reason: wait_elapsed`.

### 7. Arm a watch that starts a workflow

Save a one-step workflow:

```bash
curl -s -X POST $SAJHA/api/workflows -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/yaml' --data-binary $'name: order_failed_review\ndescription: Review failed orders\nsteps:\n  - id: subscriptions\n    kind: tool\n    tool: sajha_stream_list\n    params: {}\n'
```

Arm the watch:

```bash
call '{"tool":"sajha_stream_watch","arguments":{"tool":"orders__stream","arguments":{"topic":"orders.status"},
  "condition":{"on":"event","match":{"value.status":{"eq":"FAILED"}}},"workflow":{"name":"order_failed_review"},"label":"failed orders"}}'
```

```json
{"success": true, "result": {"watch_id": "sw_...", "state": "armed", "resource": "sajha://streams/watches/sw_...", ...}}
```

Write a failed order, then look at the watch:

```bash
printf 'A-2:{"order_id":"A-2","status":"FAILED","total":20,"card_number":"4111111111111111"}\n' | docker exec -i kafka \
  kafka-console-producer --bootstrap-server localhost:9092 --topic orders.status --property parse.key=true --property key.separator=:
call '{"tool":"sajha_stream_watch","arguments":{"action":"get","watch_id":"sw_..."}}'
```

```json
{"success": true, "result": {"state": "fired", "fires": 1, "recent_fires": [{"n": 1, "hit": {"seq": 7, "event": {"key": "A-2",
 "value": {"status": "FAILED", "card_number": "************1111", ...}}}, "workflow": {"name": "order_failed_review", "run_id": "..."}}], ...}}
```

The run is on the **Workflows** page with trigger type `event` and the watch as its trigger; it
succeeded. A watch fires once by default; more fires need a cooldown.

### 8. See a gap, and force-close

On **Streams → Topics**, open "Retention and TTL" for `orders/orders.status` and set Max events to
3. Write five more orders, then read with an old cursor:

```json
{"success": true, "result": {"gap": {"from": 4, "to": 11, "reason": "retention"}, "events": [{"seq": 12, ...}, ...], ...}}
```

The missed range is stated, never hidden. On **Streams → Subscriptions**, press **Force-close** on
your subscription and give a reason; your next read says
`"this stream was closed: closed by an administrator: <reason>"`.

### 9. Follow it in the console and the audit

- **Streams → Overview**: the topic, its source kind, the worker holding its source lease (with two
  workers it may be the other one), retained events and subscribers.
- **Streams → Watches**: the watch, its state and fires.
- **Admin → Audit**: `stream.open`, `stream.close` (with totals and a transcript digest),
  `stream.watch.create` and `stream.watch.fire`, and a configuration-change record for each thing
  you changed on the Streams pages.

### 10. Make a tool over one topic in Studio, with no code

`orders__stream` takes the topic as an argument. A tool over `orders.status` alone, with its own
key field, modes, retention and digest, is a form in MCP Studio
([Stream Tool Creator Guide](../studio/MCP%20Studio%20Stream%20Tool%20Creator%20Guide.md)). Open
**MCP Studio → Streaming tool** (`/studio/stream`; the item is there only while streams are on):

1. **Source kind** `kafka`; **Connection** `orders`; **Broker topic** `orders.status` (offered from
   the allowlist).
2. **Name** `order_status_stream`; **Description** "The status changes of orders, latest per order."
3. **Key field** `$.key`; tick the **state**, **digest** and **events** modes; **Default mode** `state`.
4. **Events kept** `2000`, **Oldest event kept** `3600`; a digest row `$.value.status` with `top:5`.
5. As an administrator, leave **Enable its topic when it is deployed** ticked.

The generated config on the right is rebuilt as you type and checked by the loader's and the
linter's own rules; try **Events kept** above `streams.retention.max_events_limit` and the error
appears under that field. Tick **I have reviewed this config** and **Deploy**. Then call it with no
arguments at all:

```bash
call '{"tool":"order_status_stream","arguments":{}}'
```

The first result is the state view: one row per order key, as in step 5, from a topic of its own
named `order_status_stream` on **Streams → Topics**. If a policy rule asks for approval of
`studio.deploy`, the deploy answers with an approval id; approve it on **Approvals** and deploy again.

### 11. Read a Protobuf topic through the Schema Registry

Message formats are a decoder chain per connection or topic
([Streaming Tools](../architecture/Streaming%20Tools.md) section 16.6); Protobuf in the Confluent wire
format needs only the registry's address. Start a Schema Registry beside the broker (on the broker's
Docker network; `kafka:29092` is the broker's address inside that network in Confluent's usual
two-listener setup) and write two orders with Confluent's Protobuf console producer, which registers
the schema itself:

```bash
docker run -d --name schema-registry --network <the broker's network> -p 8081:8081 \
  -e SCHEMA_REGISTRY_HOST_NAME=schema-registry -e SCHEMA_REGISTRY_LISTENERS=http://0.0.0.0:8081 \
  -e SCHEMA_REGISTRY_KAFKASTORE_BOOTSTRAP_SERVERS=PLAINTEXT://kafka:29092 confluentinc/cp-schema-registry:7.6.0
docker exec kafka kafka-topics --bootstrap-server localhost:9092 --create --topic orders.proto --partitions 1
printf 'P-1:{"order_id":"P-1","status":"PAID","total_cents":"1250"}\nP-2:{"order_id":"P-2","status":"NEW","total_cents":"990"}\n' | \
  docker exec -i schema-registry kafka-protobuf-console-producer --bootstrap-server kafka:29092 --topic orders.proto \
  --property schema.registry.url=http://localhost:8081 --property parse.key=true --property key.separator=: \
  --property key.serializer=org.apache.kafka.common.serialization.StringSerializer \
  --property value.schema='syntax = "proto3"; package shop; enum Status { NEW = 0; PAID = 1; } message Order { string order_id = 1; Status status = 2; int64 total_cents = 3; }'
```

Edit the `orders` connection: under **Apache Kafka options (from its driver)**, set **Schema registry url**
to `http://localhost:8081` and save (an option the driver does not declare is refused, naming the
nearest one). Enable `orders/orders.proto` on **Streams → Topics**, then:

```bash
call '{"tool":"orders__describe_topic","arguments":{"topic":"orders.proto"}}'
call '{"tool":"orders__stream","arguments":{"topic":"orders.proto","mode":"events","start":"earliest"}}'
```

```json
{"schemas": {"key": null, "value": {"subject": "orders.proto-value", "type": "PROTOBUF", "messages": ["shop.Order"], ...}}, ...}
{"events": [{"seq": 1, "data": {"key": "P-1", "value": {"order_id": "P-1", "status": "PAID", "total_cents": "1250"},
   "partition": 0, "offset": 0, "_decoded_by": {"value": "confluent-protobuf"}, ...}}, ...], ...}
```

The class was built from the registry's descriptor at run time; the 64-bit `total_cents` is text
and the enum is its name, as in Protobuf's standard JSON mapping, and `_decoded_by` says how the value
was decoded. A topic without a registry can name a descriptor set file and a message type instead
(`protobuf_descriptor_file`, `protobuf_message_type`, `value_decoders: ["protobuf", "json", "binary"]`).
This step was verified with the producer above against Confluent Schema Registry 7.6.0 and the tool
calls run in-process (the broker test bench), not against the two-worker server of the other steps.

### 12. Browse an ActiveMQ queue, and filter it at the broker

An ActiveMQ connection works the same way, with typed destinations (`topic/<name>`, `queue/<name>`):
a topic is read through a non-durable subscription from now, and a queue is browsed, never consumed
([Streaming Tools](../architecture/Streaming%20Tools.md) section 16.5). Start ActiveMQ Classic (its
STOMP acceptor and its web console, whose Jolokia endpoint gives depths), install the client library,
and put three trades on a queue, each with a `region` property:

```bash
docker run -d --name sajha-amq -p 61613:61613 -p 8161:8161 apache/activemq-classic:6.1.7
pip install stomp.py
python - <<'EOF'
import stomp
c = stomp.Connection12([('localhost', 61613)]); c.connect('admin', 'admin', wait=True)
for i, region in enumerate(['EU', 'US', 'EU']):
    c.send('/queue/trades.eu', '{"trade": %d, "px": 101.5}' % i, headers={'region': region})
c.disconnect()
EOF
```

Restart SAJHA with `SAJHA_STREAMS_SOURCES_ACTIVEMQ_ENABLED=true` and `AMQ_PASSWORD=admin` in its
environment, then add the connection (the allowlist names typed destinations; the management
endpoint is optional and used read-only):

```bash
curl -s $SAJHA/api/connectors -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{
  "id": "trades", "kind": "activemq", "title": "Trading bus",
  "options": {"servers": ["localhost:61613"], "user": "admin",
              "management_url": "http://localhost:8161/api/jolokia", "management_user": "admin"},
  "secrets": {"password": "env:AMQ_PASSWORD", "management_password": "env:AMQ_PASSWORD"},
  "allow": {"topics": ["queue/trades.*", "topic/prices.*"]}, "create": true}'
call '{"tool":"trades__list_topics","arguments":{}}'
```

```json
{"connection": "trades", "topics": [{"type": "queue", "name": "trades.eu", "consumers": 0, "enqueued": 3,
  "dequeued": 0, "depth": 3, "topic": "queue/trades.eu", "listed_from": "management"}], "count": 1}
```

Enable `trades/queue/trades.eu` on **Streams → Topics** as in step 4, then read it and describe it again:

```bash
call '{"tool":"trades__stream","arguments":{"topic":"queue/trades.eu","mode":"events","start":"earliest"}}'
call '{"tool":"trades__describe_topic","arguments":{"topic":"queue/trades.eu"}}'
```

```json
{"topic": "trades/queue/trades.eu", "mode": "events", "events": [{"seq": 1, "data": {"key": "ID:...:1",
  "value": {"trade": 0, "px": 101.5}, "message_id": "ID:...:1", "headers": {"priority": "4", "region": "EU", ...}}}, ...],
 "stop_reason": "caught_up"}
{"topic": "queue/trades.eu", "destination": "activemq://queue/trades.eu", "browse": true, "flavor": "classic",
 "consumers": 0, "enqueued": 3, "dequeued": 0, "depth": 3, "described_from": "management", ...}
```

The three trades are still on the queue (depth 3, nothing dequeued): the stream browsed them. Each
event carries its message id instead of a partition and offset, and is keyed by it. While someone
reads, the stream browses again every few seconds and emits only messages it has not emitted.

To filter at the broker, make a tool over the one queue in Studio's Stream creator (step 10): kind
`activemq`, connection `trades`, destination `queue/trades.eu`, **Selector** `region = 'EU'`. The
selector is checked against a small grammar as you type (`region = 'EU'; DROP` is refused) and is part
of the tool's configuration, never an argument a model can pass. Opened with `start: earliest`, it
returns trades 0 and 2 only, and its row on **Streams → Topics** shows the selector and the queue depth
it saw at its last browse (2). This step was verified against ActiveMQ Classic 6.1.7 with the tool calls
run in-process (as step 11), not against the two-worker server of the other steps; the same tests run
against ActiveMQ Artemis 2.42.0, whose queues are browsed over AMQP (`pip install python-qpid-proton`).

### 13. Switch it off again

On **Streams → Settings**, press **Switch off** on `streams.watches.enabled`: `sajha_stream_watch`
answers "Tool not found" on every worker within seconds; **Restore** brings it back. The page can
only switch off, lower or raise toward safety; to switch a feature on or loosen a limit, change
configuration. Delete `order_status_stream` (Studio's delete, `POST /admin/studio/delete`), remove the connections on the Data connectors page (their tools go with them),
delete the workflow, and finally:

```bash
unset SAJHA_STREAMS_ENABLED          # the default is off; restart SAJHA
docker exec kafka kafka-topics --bootstrap-server localhost:9092 --delete --topic orders.status
docker exec kafka kafka-topics --bootstrap-server localhost:9092 --delete --topic orders.proto
docker rm -f schema-registry sajha-amq
```

## What you built

- A Kafka topic behind three governed tools, with a masked field, read without touching the broker
- Cursor reads that any worker can answer, the current state per key, and an explicit gap
- A watch that started a workflow, visible in the console and the audit
- A tool over one topic made in Studio's Stream creator, with no code
- A Protobuf topic read as JSON through the Schema Registry
- An ActiveMQ queue browsed without consuming it, and filtered at the broker by a selector
- Every part switched off again from the console or configuration

## Next

- The design and every switch: [Streaming Tools](../architecture/Streaming%20Tools.md)
- Rules for who may open which stream: [Tutorial 20](TUTORIAL_20_policies_approvals_and_audit.md)
- Several workers on one state store: [Tutorial 13](TUTORIAL_13_run_sajha_on_several_workers.md)

---

Copyright © 2025–2030, Ashutosh Sinha. All rights reserved.
