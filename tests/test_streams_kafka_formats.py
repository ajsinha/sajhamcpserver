# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
Kafka completed and the message formats against real containers (docs/architecture/Streaming Tools.md
§16.5 and §16.6), through the broker test bench (tests/broker_bench.py): each test is skipped when its
container is absent and ends with the bench's "broker unchanged" check (no consumer group of SAJHA's,
no committed offset).

* headers on events and masked, keys through their own chain, tombstones removing a key from the
  state view, per-partition lag in describe_topic, the Kafka source on the broker abstraction;
* start at a time (``time:T`` through offsets_for_times);
* Protobuf through a Schema Registry (``SAJHA_TEST_SCHEMA_REGISTRY``), with a reference and a
  well-known import, values and a nested message by index, and describe_topic's schemas;
* Protobuf with a fixed descriptor set, for values and keys;
* ``read_committed`` against a Kafka that runs transactions on one node (``SAJHA_TEST_KAFKA_TX``).
"""

import json
import time

import pytest

pytest.importorskip('confluent_kafka')
from tests.broker_bench import broker_bench  # noqa: E402,F401  (the fixture)

KAFKA = pytest.mark.parametrize('broker_bench', ['kafka'], indirect=True)


@pytest.fixture
def make_env(tmp_path, monkeypatch):
    """A stream service over Data Connectors records (no web app): ``make_env([record, ...])`` returns
    (service, tools)."""
    import sajha.core.storage as storage
    from sajha.connectors import store as cstore
    from sajha.core import state as state_mod
    from sajha.core.state.memory import MemoryStateStore
    from sajha.streams import cursor as cursors, decoders, settings, topics
    monkeypatch.setattr(storage, '_storage', storage.LocalStorageBackend(str(tmp_path)))
    for k, v in {'ENABLED': 'true', 'TOPICS_DEFAULT_ENABLED': 'true', 'SOURCES_KAFKA_ENABLED': 'true',
                 'CURSOR_SECRET': 's'}.items():
        monkeypatch.setenv(f'SAJHA_STREAMS_{k}', v)
    settings.reset_for_tests()
    topics.reset_for_tests()
    cursors.reset_secret_cache()
    decoders.reset_for_tests()
    monkeypatch.setattr(settings, 'overrides', lambda: {})
    store = MemoryStateStore()
    state_mod.set_state_store(store)
    made = []

    def make(records):
        from sajha.connectors.model import parse
        from sajha.connectors.service import tool_configs
        from sajha.connectors.tools import ConnectorTool
        from sajha.streams.service import StreamService
        from sajha.streams.tool import StreamingTool
        d = tmp_path / 'config' / 'connectors'
        d.mkdir(parents=True, exist_ok=True)
        tools = {}
        for rec in records:
            (d / f'{rec["id"]}.json').write_text(json.dumps(rec))
            cstore.forget(rec['id'])
            for n, c in tool_configs(parse(rec)).items():
                tools[n] = StreamingTool(c) if n.endswith('__stream') else ConnectorTool(c)

        class Reg:
            def __init__(self):
                self.tools = tools

            def get_tool(self, n):
                return self.tools.get(n)
        svc = StreamService(registry=Reg(), store=store, worker_id='w1')
        from sajha.streams import service as service_mod
        monkeypatch.setattr(service_mod, '_service', svc)
        made.append(svc)
        return svc, tools
    from sajha.observability.caller import Caller, reset, set_caller
    token = set_caller(Caller('alice', access=lambda n: True))
    yield make
    reset(token)
    for svc in made:
        svc.shutdown()                   # closes every consumer before the bench checks the broker
    state_mod.set_state_store(None)


def collect(svc, tools, tool, args, n, seconds=20.0):
    res = tools[tool].execute(dict(args, mode='events', start='earliest'))
    events = list(res['events'])
    cursor = res['cursor']
    deadline = time.time() + seconds
    while len(events) < n and time.time() < deadline:
        r = svc.read({'stream_id': res['stream_id'], 'cursor': cursor, 'wait_ms': 1000})
        cursor = r['cursor']
        events += r['events']
    return res['stream_id'], cursor, [e['data'] for e in events]


@KAFKA
def test_headers_keys_tombstones_and_lag(broker_bench, make_env):
    b = broker_bench
    topic = b.create('orders', partitions=2)
    b.produce(topic, json.dumps({'n': 1, 'email': 'a@example.com'}).encode(), key=b'k1',
              headers=[('authorization', b'Bearer t'), ('trace-id', b'abc'), ('content-type', b'application/json')],
              partition=0)
    b.produce(topic, b'{"n": 2}', key=b'k2', partition=1)
    b.produce(topic, None, key=b'k1', partition=0)                      # a tombstone for k1
    rec = dict(b.connection('evbus'), masking=[{'column': 'email', 'mode': 'redact'},
                                               {'column': 'authorization', 'mode': 'redact'}])
    rec['options']['key_decoders'] = ['text']
    svc, tools = make_env([rec])
    sid, cursor, evs = collect(svc, tools, 'evbus__stream', {'topic': topic}, 3)
    by_offset = sorted(evs, key=lambda e: (e['partition'], e['offset']))
    first, tomb, k2 = by_offset[0], by_offset[1], by_offset[2]
    assert first['value'] == {'n': 1, 'email': '[REDACTED]'} and first['key'] == 'k1'
    assert first['headers'] == {'authorization': '[REDACTED]', 'trace-id': 'abc', 'content-type': 'application/json'}
    assert tomb['tombstone'] is True and tomb['value'] is None and tomb['key'] == 'k1'
    assert k2['value'] == {'n': 2} and 'headers' not in k2 and '_decoded_by' not in k2
    state = svc.read({'stream_id': sid, 'cursor': cursor, 'mode': 'state'})
    assert [r['key'] for r in state['rows']] == ['k2']                  # the tombstone removed k1
    # lag: SAJHA's stored position against the high offsets
    time.sleep(1.5)                                                     # the source loop stores its position
    d = tools['evbus__describe_topic'].execute({'topic': topic})
    assert d['destination'] == f'kafka://{topic}' and d['decoders']['key'] == ['text']
    assert [(p['partition'], p['lag']) for p in d['partitions']] == [(0, 0), (1, 0)] and d['lag'] == 0
    svc.close({'stream_id': sid})
    for name in list(svc._running):
        svc._stop_source(name, release=True)
    b.produce(topic, b'{"n": 3}', key=b'k3', partition=1)
    b.produce(topic, b'{"n": 4}', key=b'k4', partition=1)
    d = tools['evbus__describe_topic'].execute({'topic': topic})
    assert [(p['partition'], p['lag']) for p in d['partitions']] == [(0, 0), (1, 2)] and d['lag'] == 2


@KAFKA
def test_start_at_a_time(broker_bench, make_env):
    b = broker_bench
    topic = b.create('timed', partitions=2)
    t_old = int(time.time() * 1000) - 3_600_000
    t_new = int(time.time() * 1000) - 60_000
    for i in range(3):
        b.produce(topic, json.dumps({'old': i}).encode(), key=f'o{i}'.encode(), timestamp_ms=t_old + i, partition=i % 2)
    for i in range(3):
        b.produce(topic, json.dumps({'new': i}).encode(), key=f'n{i}'.encode(), timestamp_ms=t_new + i, partition=i % 2)
    rec = b.connection('timed')
    rec['options']['start'] = f'time:{(t_new - 1000) / 1000.0}'
    svc, tools = make_env([rec])
    _, _, evs = collect(svc, tools, 'timed__stream', {'topic': topic}, 3, seconds=8)
    assert sorted(e['value']['new'] for e in evs) == [0, 1, 2] and all('old' not in e['value'] for e in evs)
    assert {round(e['timestamp']) for e in evs} <= {round((t_new + i) / 1000) for i in range(3)}


# ── Protobuf ───────────────────────────────────────────────────────────

MONEY_PROTO = 'syntax = "proto3";\npackage common;\nmessage Money { int64 cents = 1; string currency = 2; }\n'
ORDER_PROTO = '''syntax = "proto3";
package shop;
import "common/money.proto";
import "google/protobuf/timestamp.proto";
enum Status { NEW = 0; PAID = 1; }
message Order {
  string order_id = 1;
  common.Money total = 2;
  Status status = 3;
  google.protobuf.Timestamp placed_at = 4;
  string email = 5;
  message Line { string sku = 1; int32 qty = 2; }
  repeated Line lines = 6;
}
message Customer { string id = 1; }
'''


def _shop_files():
    """The same schemas built with descriptor_pb2 (the producer side; no protoc)."""
    from google.protobuf import descriptor_pb2 as d
    F = d.FieldDescriptorProto
    money = d.FileDescriptorProto(name='common/money.proto', package='common', syntax='proto3')
    m = money.message_type.add(name='Money')
    m.field.add(name='cents', number=1, type=F.TYPE_INT64, label=F.LABEL_OPTIONAL)
    m.field.add(name='currency', number=2, type=F.TYPE_STRING, label=F.LABEL_OPTIONAL)
    shop = d.FileDescriptorProto(name='shop/order.proto', package='shop', syntax='proto3',
                                 dependency=['common/money.proto', 'google/protobuf/timestamp.proto'])
    st = shop.enum_type.add(name='Status')
    st.value.add(name='NEW', number=0)
    st.value.add(name='PAID', number=1)
    o = shop.message_type.add(name='Order')
    o.field.add(name='order_id', number=1, type=F.TYPE_STRING, label=F.LABEL_OPTIONAL)
    o.field.add(name='total', number=2, type=F.TYPE_MESSAGE, type_name='.common.Money', label=F.LABEL_OPTIONAL)
    o.field.add(name='status', number=3, type=F.TYPE_ENUM, type_name='.shop.Status', label=F.LABEL_OPTIONAL)
    o.field.add(name='placed_at', number=4, type=F.TYPE_MESSAGE, type_name='.google.protobuf.Timestamp',
                label=F.LABEL_OPTIONAL)
    o.field.add(name='email', number=5, type=F.TYPE_STRING, label=F.LABEL_OPTIONAL)
    o.field.add(name='lines', number=6, type=F.TYPE_MESSAGE, type_name='.shop.Order.Line', label=F.LABEL_REPEATED)
    line = o.nested_type.add(name='Line')
    line.field.add(name='sku', number=1, type=F.TYPE_STRING, label=F.LABEL_OPTIONAL)
    line.field.add(name='qty', number=2, type=F.TYPE_INT32, label=F.LABEL_OPTIONAL)
    c = shop.message_type.add(name='Customer')
    c.field.add(name='id', number=1, type=F.TYPE_STRING, label=F.LABEL_OPTIONAL)
    return money, shop


def _shop_classes():
    from google.protobuf import descriptor_pool, message_factory, timestamp_pb2
    money, shop = _shop_files()
    pool = descriptor_pool.DescriptorPool()
    for f in (timestamp_pb2.DESCRIPTOR.serialized_pb, money.SerializeToString(), shop.SerializeToString()):
        pool.AddSerializedFile(f)
    return lambda n: message_factory.GetMessageClass(pool.FindMessageTypeByName(n))


def _order(cls):
    o = cls('shop.Order')(order_id='A-1', status=1, email='a@example.com')
    o.total.cents = 2 ** 62
    o.total.currency = 'EUR'
    o.placed_at.seconds = 1700000000
    o.lines.add(sku='X', qty=2)
    return o


@KAFKA
def test_protobuf_through_the_schema_registry(broker_bench, make_env):
    b = broker_bench
    if not b.registry_available():
        pytest.skip(f'no schema registry at {b.registry_url}')
    topic = b.create('proto')
    money_subject = f'{topic}-money'
    b.register_schema(money_subject, MONEY_PROTO, 'PROTOBUF')
    sid = b.register_schema(f'{topic}-value', ORDER_PROTO, 'PROTOBUF',
                            references=[{'name': 'common/money.proto', 'subject': money_subject, 'version': 1}])
    cls = _shop_classes()
    frame = b'\x00' + sid.to_bytes(4, 'big')
    b.produce(topic, frame + b'\x00' + _order(cls).SerializeToString(), key=b'A-1')
    b.produce(topic, frame + b'\x04\x00\x00' + cls('shop.Order.Line')(sku='Y', qty=5).SerializeToString(), key=b'L')
    b.produce(topic, frame + b'\x02\x02' + cls('shop.Customer')(id='c7').SerializeToString(), key=b'C')
    rec = dict(b.connection('pbus', schema_registry_url=b.registry_url),
               masking=[{'column': 'email', 'mode': 'redact'}])
    svc, tools = make_env([rec])
    _, _, evs = collect(svc, tools, 'pbus__stream', {'topic': topic}, 3)
    by_key = {e['key']: e for e in evs}
    order = by_key['A-1']
    assert order['_decoded_by'] == {'value': 'confluent-protobuf'}
    assert order['value'] == {'order_id': 'A-1', 'total': {'cents': str(2 ** 62), 'currency': 'EUR'},
                              'status': 'PAID', 'placed_at': '2023-11-14T22:13:20Z', 'email': '[REDACTED]',
                              'lines': [{'sku': 'X', 'qty': 2}]}
    assert by_key['L']['value'] == {'sku': 'Y', 'qty': 5}
    assert by_key['C']['value'] == {'id': 'c7'}
    d = tools['pbus__describe_topic'].execute({'topic': topic})
    assert d['schemas']['value']['type'] == 'PROTOBUF'
    assert d['schemas']['value']['messages'] == ['shop.Order', 'shop.Customer']


@KAFKA
def test_protobuf_with_a_fixed_descriptor_for_values_and_keys(broker_bench, make_env, tmp_path):
    from google.protobuf import descriptor_pb2, timestamp_pb2
    b = broker_bench
    topic = b.create('fixed')
    money, shop = _shop_files()
    fds = descriptor_pb2.FileDescriptorSet()
    fds.file.extend([descriptor_pb2.FileDescriptorProto.FromString(timestamp_pb2.DESCRIPTOR.serialized_pb), money, shop])
    desc = tmp_path / 'shop.desc'
    desc.write_bytes(fds.SerializeToString())
    cls = _shop_classes()
    b.produce(topic, _order(cls).SerializeToString(), key=cls('shop.Customer')(id='c1').SerializeToString())
    b.produce(topic, b'{"not": "protobuf"}', key=b'plain', headers=[('content-type', b'application/json')])
    rec = b.connection('fixed', protobuf_descriptor_file=str(desc), protobuf_message_type='shop.Order',
                       protobuf_key_message_type='shop.Customer', value_decoders=['protobuf', 'json', 'binary'],
                       key_decoders=['protobuf', 'text'])
    svc, tools = make_env([rec])
    _, _, evs = collect(svc, tools, 'fixed__stream', {'topic': topic}, 2)
    first, second = sorted(evs, key=lambda e: e['offset'])
    assert first['key'] == {'id': 'c1'} and first['value']['total'] == {'cents': str(2 ** 62), 'currency': 'EUR'}
    assert first['_decoded_by'] == {'value': 'protobuf-fixed', 'key': 'protobuf-fixed'}
    assert second['value'] == {'not': 'protobuf'}                       # the content type says JSON
    # a wrong message type is refused when the connection is saved
    from sajha.connectors.model import ConnectorConfigError, parse
    bad = b.connection('fixed', protobuf_descriptor_file=str(desc), protobuf_message_type='shop.Nope',
                       value_decoders=['protobuf'])
    with pytest.raises(ConnectorConfigError, match='shop.Nope is not in'):
        parse(bad)


@pytest.mark.parametrize('broker_bench', ['kafka-tx'], indirect=True)
def test_read_committed_hides_aborted_transactions(broker_bench, make_env):
    b = broker_bench
    topic = b.create('tx')
    p = b.transactional_producer()
    for batch, commit in ((('a', 'b'), True), (('x',), False), (('c',), True)):
        p.begin_transaction()
        for v in batch:
            p.produce(topic, json.dumps({'v': v}).encode(), key=v.encode())
        p.flush(10)
        (p.commit_transaction if commit else p.abort_transaction)(30)
    committed = b.connection('txc')
    everything = b.connection('txu', read_committed=False)
    svc, tools = make_env([committed, everything])
    _, _, evs = collect(svc, tools, 'txc__stream', {'topic': topic}, 3, seconds=10)
    assert [e['value']['v'] for e in sorted(evs, key=lambda e: e['offset'])] == ['a', 'b', 'c']
    _, _, evs = collect(svc, tools, 'txu__stream', {'topic': topic}, 4, seconds=10)
    assert [e['value']['v'] for e in sorted(evs, key=lambda e: e['offset'])] == ['a', 'b', 'x', 'c']
