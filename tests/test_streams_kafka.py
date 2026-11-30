# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
Kafka connections and the kafka stream source against a real single-node broker at
SAJHA_TEST_KAFKA (default localhost:9092); skipped when no broker answers or confluent-kafka is not
installed. Proves the wave gate "a read leaves a broker unchanged": no consumer group, no committed
offsets.
"""

import json
import os
import time
import uuid

import pytest

ck = pytest.importorskip('confluent_kafka')
import confluent_kafka.admin  # noqa: E402,F401
BROKER = os.environ.get('SAJHA_TEST_KAFKA', 'localhost:9092')


def _broker_up():
    try:
        admin = ck.admin.AdminClient({'bootstrap.servers': BROKER, 'socket.timeout.ms': 2000})
        admin.list_topics(timeout=3)
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _broker_up(), reason=f'no Kafka broker at {BROKER}')


@pytest.fixture
def kafka(tmp_path, monkeypatch):
    import sajha.core.storage as storage
    from sajha.connectors import store as cstore
    from sajha.core import state as state_mod
    from sajha.core.state.memory import MemoryStateStore
    from sajha.streams import cursor as cursors, settings, topics
    from sajha.streams.service import StreamService
    monkeypatch.setattr(storage, '_storage', storage.LocalStorageBackend(str(tmp_path)))
    for k, v in {'ENABLED': 'true', 'TOPICS_DEFAULT_ENABLED': 'true', 'SOURCES_KAFKA_ENABLED': 'true',
                 'CURSOR_SECRET': 's'}.items():
        monkeypatch.setenv(f'SAJHA_STREAMS_{k}', v)
    settings.reset_for_tests()
    topics.reset_for_tests()
    cursors.reset_secret_cache()
    monkeypatch.setattr(settings, 'overrides', lambda: {})
    store = MemoryStateStore()
    state_mod.set_state_store(store)
    topic = f'sajha_test_{uuid.uuid4().hex[:8]}'
    admin = ck.admin.AdminClient({'bootstrap.servers': BROKER})
    admin.create_topics([ck.admin.NewTopic(topic, num_partitions=2, replication_factor=1)])[topic].result(15)
    producer = ck.Producer({'bootstrap.servers': BROKER})
    for i in range(6):
        producer.produce(topic, key=f'acct{i % 3}', value=json.dumps({'n': i, 'email': f'u{i}@example.com'}))
    producer.flush(10)
    record = {'id': 'evbus', 'kind': 'kafka', 'options': {'bootstrap_servers': BROKER},
              'allow': {'topics': ['sajha_test_*']}, 'masking': [{'column': 'email', 'mode': 'redact'}]}
    (tmp_path / 'config' / 'connectors').mkdir(parents=True)
    (tmp_path / 'config' / 'connectors' / 'evbus.json').write_text(json.dumps(record))
    cstore.forget('evbus') if hasattr(cstore, 'forget') else None
    from sajha.connectors.model import parse
    from sajha.connectors.service import tool_configs
    from sajha.connectors.tools import ConnectorTool
    from sajha.streams.tool import StreamingTool
    cfgs = tool_configs(parse(record))
    tools = {n: (StreamingTool(c) if n.endswith('__stream') else ConnectorTool(c)) for n, c in cfgs.items()}

    class Reg:
        def __init__(self):
            self.tools = tools

        def get_tool(self, n):
            return self.tools.get(n)
    svc = StreamService(registry=Reg(), store=store, worker_id='w1')
    from sajha.streams import service as service_mod
    monkeypatch.setattr(service_mod, '_service', svc)
    from sajha.observability.caller import Caller, reset, set_caller
    token = set_caller(Caller('alice', access=lambda n: True))
    yield svc, tools, topic, admin, producer
    reset(token)
    svc.shutdown()
    admin.delete_topics([topic])
    state_mod.set_state_store(None)


def test_list_and_describe_topics(kafka):
    svc, tools, topic, admin, producer = kafka
    listed = tools['evbus__list_topics'].execute({})
    assert topic in [t['topic'] for t in listed['topics']]
    assert all(t['topic'].startswith('sajha_test_') for t in listed['topics'])         # allowlist
    d = tools['evbus__describe_topic'].execute({'topic': topic})
    assert d['messages'] == 6 and len(d['partitions']) == 2
    with pytest.raises(Exception, match='not one this connection offers'):
        tools['evbus__describe_topic'].execute({'topic': '__consumer_offsets'})


def test_stream_reads_masks_and_leaves_broker_unchanged(kafka):
    svc, tools, topic, admin, producer = kafka
    st = tools['evbus__stream']
    res = st.execute({'topic': topic, 'mode': 'events', 'start': 'earliest'})
    assert res['topic'] == f'evbus/{topic}'
    got = [e['data']['value'] for e in res['events']]
    for _ in range(10):
        if len(got) >= 6:
            break
        time.sleep(0.5)
        run = next(iter(svc._running.values()))
        run.source.tick(time.time())
        r = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
        res['cursor'] = r['cursor']
        got += [e['data']['value'] for e in r['events']]
    assert sorted(v['n'] for v in got) == list(range(6))
    assert all(v['email'] == '[REDACTED]' or v['email'] != f'u{v["n"]}@example.com' for v in got)
    # state view: latest message per key
    state = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor'], 'mode': 'state'})
    assert {r['key'] for r in state['rows']} == {'acct0', 'acct1', 'acct2'}
    # new messages arrive while reading
    producer.produce(topic, key='acct9', value=json.dumps({'n': 99}))
    producer.flush(10)
    run = next(iter(svc._running.values()))
    for _ in range(10):
        run.source.tick(time.time())
        r = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
        if r['events']:
            break
        time.sleep(0.3)
    assert [e['data']['value']['n'] for e in r['events']] == [99]
    svc.close({'stream_id': res['stream_id']})
    svc._stop_source(next(iter(svc._running)), release=True) if svc._running else None
    # the broker is unchanged: no group of ours, no committed offsets
    groups = admin.list_consumer_groups().result(timeout=10)
    ours = [g.group_id for g in groups.valid if g.group_id.startswith('sajha-peek-')]
    assert ours == []


# ── Schema Registry decoding (a registry at SAJHA_TEST_SCHEMA_REGISTRY, default localhost:58081) ──

REGISTRY = os.environ.get('SAJHA_TEST_SCHEMA_REGISTRY', 'http://localhost:58081')


def _registry_up():
    try:
        import httpx
        return httpx.get(REGISTRY + '/subjects', timeout=2).status_code == 200
    except Exception:
        return False


@pytest.mark.skipif(not _registry_up(), reason=f'no schema registry at {REGISTRY}')
def test_avro_and_json_schema_values_are_decoded_and_masked(kafka):
    import io
    import httpx
    fastavro = pytest.importorskip('fastavro')
    svc, tools, topic, admin, producer = kafka
    from sajha.connectors import broker
    from sajha.connectors.model import parse
    avro = {'type': 'record', 'name': 'Order', 'fields': [{'name': 'order_id', 'type': 'string'},
            {'name': 'total', 'type': 'double'}, {'name': 'email', 'type': 'string'}]}
    hdr = {'Content-Type': 'application/vnd.schemaregistry.v1+json'}
    sid = httpx.post(f'{REGISTRY}/subjects/{topic}-value/versions', headers=hdr,
                     json={'schema': json.dumps(avro)}).json()['id']
    buf = io.BytesIO()
    fastavro.schemaless_writer(buf, fastavro.parse_schema(avro), {'order_id': 'A-1', 'total': 12.5,
                                                                  'email': 'a@example.com'})
    avro_bytes = b'\x00' + sid.to_bytes(4, 'big') + buf.getvalue()
    js = {'type': 'object', 'properties': {'n': {'type': 'integer'}}}
    jid = httpx.post(f'{REGISTRY}/subjects/{topic}-json/versions', headers=hdr,
                     json={'schemaType': 'JSON', 'schema': json.dumps(js)}).json()['id']
    json_bytes = b'\x00' + jid.to_bytes(4, 'big') + json.dumps({'n': 7}).encode()
    conn = parse({'id': 'evbus', 'kind': 'kafka', 'options': {'bootstrap_servers': BROKER,
                  'schema_registry_url': REGISTRY}, 'allow': {'topics': ['sajha_test_*']},
                  'masking': [{'column': 'email', 'mode': 'redact'}]})
    reg = broker.registry_for(conn)
    decoded = broker.mask_event(conn, broker.decode(avro_bytes, registry=reg))
    assert decoded == {'order_id': 'A-1', 'total': 12.5, 'email': '[REDACTED]'}
    assert broker.decode(json_bytes, registry=reg) == {'n': 7}
    assert broker.decode(avro_bytes)['_encoded'] == 'schema-registry'           # no registry: a stub
    bad = broker.decode(b'\x00' + (99999).to_bytes(4, 'big') + b'x', registry=reg)
    assert bad['_encoded'] == 'schema-registry' and 'error' in bad
    latest = reg.latest(f'{topic}-value')
    assert latest['type'] == 'AVRO' and [f['name'] for f in latest['fields']] == ['order_id', 'total', 'email']
