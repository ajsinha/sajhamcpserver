# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
The broker abstraction (docs/architecture/Streaming Tools.md §16.4), with no broker: destination URIs
and start positions; option declarations generating validation (unknown options refused with the
nearest match, profiles); the bounded hand-off queue for pushing brokers; the reconnecting wrapper;
and the generic broker source end to end through the stream service over a stand-in driver
registered with ``register_broker``: decoding, header masking, ``_decoded_by``, ``key_from``,
tombstones removing a key from the state view, the stored position, and the Kafka driver's
declarations.
"""

import json

import pytest

from sajha.streams.brokers import base as B
from sajha.streams.brokers.base import (BrokerDriver, BrokerReader, Capabilities, Option, QueueReader, RawMessage,
                                        Reconnecting, ReaderError, Start, parse_destination, parse_start)


# ── destinations and starts ────────────────────────────────────────────

def test_destination_uris():
    assert parse_destination('kafka://orders', 'kafka').uri == 'kafka://orders'
    assert parse_destination('orders', 'kafka') == B.Destination('kafka', 'topic', 'orders')
    q = parse_destination('activemq://queue/trades', 'activemq', ('topic', 'queue'))
    assert (q.type, q.name, q.uri) == ('queue', 'trades', 'activemq://queue/trades')
    with pytest.raises(ValueError, match='reads kafka://'):
        parse_destination('activemq://topic/x', 'kafka')
    with pytest.raises(ValueError, match='has no queues'):
        parse_destination('kafka://queue/x', 'kafka')


def test_start_positions():
    assert parse_start('now') == Start('now') and parse_start('earliest') == Start('earliest')
    assert parse_start('last:25') == Start('last', 25)
    assert parse_start('seconds:60', now=1000.0) == Start('time', at=940.0)
    assert parse_start('time:1700000000').at == 1700000000.0
    assert parse_start('time:2023-11-14T22:13:20Z').at == 1700000000.0
    for bad in ('last:x', 'soon', 'time:yesterday'):
        with pytest.raises(ValueError):
            parse_start(bad)


# ── option declarations ────────────────────────────────────────────────

def test_kafka_options_are_declared_and_checked():
    from sajha.streams.brokers.kafka import KafkaDriver
    ok = KafkaDriver.validate({'bootstrap_servers': 'b:9092', 'auth_profile': 'sasl_scram_512', 'sasl_username': 'u'},
                              {'sasl_password': 'env:X'})
    assert ok == []
    probs = KafkaDriver.validate({'bootstrap_server': 'b:9092', 'sasl_mechanism': 'SCRAM'}, {'sasl_pasword': 'env:X'})
    joined = '; '.join(probs)
    assert "options.bootstrap_server: not an option of this kind (did you mean 'bootstrap_servers'?)" in joined
    assert 'options.bootstrap_servers: required' in joined
    assert "secrets.sasl_pasword: not a secret of this kind (did you mean 'sasl_password'?)" in joined
    assert 'options.sasl_mechanism: one of PLAIN' in joined
    probs = KafkaDriver.validate({'bootstrap_servers': 'b', 'auth_profile': 'mtls', 'security_protocol': 'PLAINTEXT'}, {})
    assert any('ssl_certificate_location: required by the mtls profile' in p for p in probs)
    assert any('secrets.ssl_key_pem: required by the mtls profile' in p for p in probs)
    assert any('the mtls profile sets it to SSL' in p for p in probs)
    assert "did you mean 'msk_iam'" in KafkaDriver.validate({'bootstrap_servers': 'b', 'auth_profile': 'msk'}, {})[0]
    assert 'options.start' in KafkaDriver.validate({'bootstrap_servers': 'b', 'start': 'whenever'}, {})[0]
    assert "unknown decoder 'protobf'" in KafkaDriver.validate({'bootstrap_servers': 'b', 'value_decoders': ['protobf']}, {})[0]
    form = KafkaDriver.form()
    names = [o['name'] for o in form['options']]
    assert 'bootstrap_servers' in names and 'value_decoders' in names and 'read_committed' in names
    assert {p['name'] for p in form['profiles']} >= {'sasl_plain', 'sasl_scram_256', 'oauthbearer', 'mtls', 'msk_iam'}
    assert form['capabilities']['start_at_time'] is True and form['capabilities']['server_side_filter'] is False
    # the Data Connectors page gets the declaration with the kind (GET /api/connectors/kinds)
    from sajha.connectors.service import kinds
    row = next(k for k in kinds() if k['kind'] == 'kafka')
    assert row['family'] == 'stream' and row['broker']['options'] == form['options']
    json.dumps(row)


def test_connection_record_is_refused_with_the_nearest_option():
    from sajha.connectors.model import ConnectorConfigError, parse
    with pytest.raises(ConnectorConfigError, match="did you mean 'client_id'"):
        parse({'id': 'bus', 'kind': 'kafka', 'options': {'bootstrap_servers': 'b:1', 'clientid': 'x'},
               'allow': {'topics': ['*']}})
    conn = parse({'id': 'bus', 'kind': 'kafka', 'options': {'bootstrap_servers': 'b:1', 'auth_profile': 'sasl_plain',
                                                            'sasl_username': '$ConnectionString'},
                  'secrets': {'sasl_password': 'env:EH_CONN'}, 'allow': {'topics': ['*']}})
    from sajha.streams.brokers.kafka import client_config
    import os
    os.environ['EH_CONN'] = 'Endpoint=sb://x/;SharedAccessKey=y'
    try:
        cfg = client_config(conn)
    finally:
        os.environ.pop('EH_CONN')
    assert cfg['security.protocol'] == 'SASL_SSL' and cfg['sasl.mechanism'] == 'PLAIN'
    assert cfg['sasl.password'].startswith('Endpoint=') and cfg['enable.auto.commit'] is False
    assert 'isolation.level' not in cfg              # read_committed: the client default
    conn = parse({'id': 'bus', 'kind': 'kafka', 'options': {'bootstrap_servers': 'b:1', 'read_committed': False},
                  'allow': {'topics': ['*']}})
    assert client_config(conn)['isolation.level'] == 'read_uncommitted'


def test_oauthbearer_and_msk_profiles(monkeypatch):
    from sajha.connectors.model import parse
    from sajha.streams.brokers.kafka import client_config
    monkeypatch.setenv('OIDC_SECRET', 's3')
    conn = parse({'id': 'bus', 'kind': 'kafka', 'options': {
        'bootstrap_servers': 'b:1', 'auth_profile': 'oauthbearer', 'oauth_token_endpoint_url': 'https://idp/token',
        'oauth_client_id': 'sajha', 'oauth_scope': 'kafka'}, 'secrets': {'oauth_client_secret': 'env:OIDC_SECRET'},
        'allow': {'topics': ['*']}})
    cfg = client_config(conn)
    assert cfg['sasl.oauthbearer.method'] == 'oidc' and cfg['sasl.oauthbearer.client.secret'] == 's3'
    conn = parse({'id': 'bus', 'kind': 'kafka', 'options': {'bootstrap_servers': 'b:1', 'auth_profile': 'msk_iam',
                                                            'aws_region': 'eu-west-1'}, 'allow': {'topics': ['*']}})
    try:
        import aws_msk_iam_sasl_signer  # noqa: F401
        assert callable(client_config(conn)['oauth_cb'])
    except ImportError:
        from sajha.connectors.drivers import DriverMissing
        with pytest.raises(DriverMissing, match='aws-msk-iam-sasl-signer-python'):
            client_config(conn)


# ── readers ────────────────────────────────────────────────────────────

def test_queue_reader_is_bounded_and_counts_drops():
    r = QueueReader(capacity=3)
    for i in range(5):
        r.offer(RawMessage('t', str(i).encode(), message_id=str(i)))
    assert r.take_dropped() == 2 and r.take_dropped() == 0
    assert [m.message_id for m in r.poll(10, 0)] == ['2', '3', '4']
    assert r.health()['dropped'] == 2 and r.poll(10, 0) == []


def test_reconnecting_backs_off_and_carries_the_position():
    now = [100.0]
    opened = []

    class Inner(BrokerReader):
        def __init__(self, pos):
            super().__init__()
            self.i = int(pos.get('i', 0))

        def _poll(self, n, t):
            if self.i == 2:
                self.i += 1
                raise RuntimeError('connection reset')
            self.i += 1
            return [RawMessage('t', b'x', message_id=str(self.i))]

        def position(self):
            return {'i': self.i}

    fails = [2]

    def factory(pos):
        if fails[0]:
            fails[0] -= 1
            raise RuntimeError('refused')
        opened.append(dict(pos))
        return Inner(pos)
    r = Reconnecting(factory, position={'i': 0}, clock=lambda: now[0])
    with pytest.raises(RuntimeError):
        r.poll(1, 0)
    assert r.attempts == 1 and r.health()['retry_in'] == 1.0
    with pytest.raises(B.BrokerError, match='retrying'):
        r.poll(1, 0)                                   # still within the backoff
    now[0] += 1
    with pytest.raises(RuntimeError):
        r.poll(1, 0)
    assert r.attempts == 2 and r.health()['retry_in'] == 2.0   # doubled
    now[0] += 2
    assert len(r.poll(1, 0)) == 1 and len(r.poll(1, 0)) == 1 and r.position() == {'i': 2}
    with pytest.raises(RuntimeError, match='reset'):
        r.poll(1, 0)
    now[0] += 1
    assert r.poll(1, 0)[0].message_id == '4' and opened[-1] == {'i': 3}   # resumed where it stopped
    assert r.reconnects == 2


# ── the generic broker source, end to end over a stand-in driver ───────

class FakeBus:
    messages = []


class FakeReader(BrokerReader):
    def __init__(self, sub):
        super().__init__(sub)
        self.i = int((sub.position or {}).get('i', 0))
        if not sub.position and sub.start.kind == 'last':
            self.i = max(0, len(FakeBus.messages) - sub.start.n)

    def _poll(self, n, timeout):
        out = FakeBus.messages[self.i:self.i + n]
        bad = [k for k, m in enumerate(out) if m == 'BOOM']
        if bad:
            good = out[:bad[0]]
            self.i += len(good) + 1
            raise ReaderError('a corrupt record', good)
        self.i += len(out)
        return out

    def position(self):
        return {'i': self.i}


class FakeDriver(BrokerDriver):
    kind = 'fakebus'
    title = 'Fake bus'
    from sajha.streams.brokers.decoding import DECODING_OPTIONS as _DEC
    OPTIONS = (Option('url', required=True), *_DEC, Option('headers', 'boolean', default=True),
               Option('tombstones', 'boolean', default=True))
    CAPABILITIES = Capabilities(replay=True, resume=True, keys=True, headers=True, tombstones=True)

    def test(self, conn):
        return {'success': True, 'connection': conn.id, 'topics': 1}

    def list_destinations(self, conn, pattern=None):
        return [{'topic': 'orders'}]

    def describe_destination(self, conn, dest):
        return {'messages': len(FakeBus.messages)}

    def open(self, conn, subscription):
        return FakeReader(subscription)


@pytest.fixture
def bus(tmp_path, monkeypatch):
    import sajha.core.storage as storage
    from sajha.connectors import store as cstore
    from sajha.connectors.model import KINDS, parse
    from sajha.connectors.service import tool_configs
    from sajha.connectors.tools import ConnectorTool
    from sajha.core import state as state_mod
    from sajha.core.state.memory import MemoryStateStore
    from sajha.streams import brokers, cursor as cursors, settings, sources, topics
    from sajha.streams.service import StreamService
    from sajha.streams.tool import StreamingTool
    from sajha.streams import decoders
    monkeypatch.setattr(storage, '_storage', storage.LocalStorageBackend(str(tmp_path)))
    for k, v in {'ENABLED': 'true', 'TOPICS_DEFAULT_ENABLED': 'true', 'CURSOR_SECRET': 's'}.items():
        monkeypatch.setenv(f'SAJHA_STREAMS_{k}', v)
    settings.reset_for_tests()
    topics.reset_for_tests()
    cursors.reset_secret_cache()
    decoders.reset_for_tests()
    monkeypatch.setattr(settings, 'overrides', lambda: {})
    brokers.register_broker('fakebus', FakeDriver)
    store = MemoryStateStore()
    state_mod.set_state_store(store)
    record = {'id': 'fb', 'kind': 'fakebus', 'options': {'url': 'fake://', 'json_lines_topics': ['lines*']},
              'allow': {'topics': ['orders', 'lines']},
              'masking': [{'column': 'email', 'mode': 'redact'}, {'column': 'authorization', 'mode': 'redact'}]}
    (tmp_path / 'config' / 'connectors').mkdir(parents=True)
    (tmp_path / 'config' / 'connectors' / 'fb.json').write_text(json.dumps(record))
    cstore.forget('fb')
    cfgs = tool_configs(parse(record))
    assert cfgs['fb__stream']['stream']['source']['type'] == 'fakebus'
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
    FakeBus.messages = []
    yield svc, tools
    reset(token)
    svc.shutdown()
    state_mod.set_state_store(None)
    brokers.unregister_broker('fakebus')
    sources.unregister_source_kind('fakebus')
    KINDS.pop('fakebus', None)
    cstore.forget('fb')


def _drain(svc, res):
    run = next(iter(svc._running.values()))
    run.source.tick(0)
    r = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
    res['cursor'] = r['cursor']
    return r


def test_broker_source_end_to_end(bus):
    svc, tools = bus
    M = RawMessage
    FakeBus.messages = [
        M('orders', b'{"n": 1, "email": "a@example.com"}', key=b'k1', message_id='1',
          headers=[('authorization', b'Bearer x'), ('trace', b't1'), ('bin', b'\xff\xfe')]),
        M('orders', b'{"n": 2}', key=b'k2', message_id='2'),
        M('orders', b'\x00\x00\x00\x00\x05zz', key=b'k3', message_id='3'),
    ]
    res = tools['fb__stream'].execute({'topic': 'orders', 'mode': 'events', 'start': 'earliest'})
    evs = [e['data'] for e in res['events']]
    assert [e['key'] for e in evs] == ['k1', 'k2', 'k3']
    first = evs[0]
    assert first['value'] == {'n': 1, 'email': '[REDACTED]'} and first['message_id'] == '1'
    assert first['headers']['authorization'] == '[REDACTED]' and first['headers']['trace'] == 't1'
    assert first['headers']['bin']['_binary'] is True
    assert 'headers' not in evs[1] and '_decoded_by' not in evs[1]
    assert evs[2]['_decoded_by'] == {'value': 'confluent'} and evs[2]['value']['_encoded'] == 'schema-registry'
    # tombstones: a message with no value removes its key from the state view
    state = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor'], 'mode': 'state'})
    assert {r['key'] for r in state['rows']} == {'k1', 'k2', 'k3'}
    FakeBus.messages.append(M('orders', None, key=b'k2', message_id='4'))
    r = _drain(svc, res)
    assert r['events'][0]['data']['tombstone'] is True and r['events'][0]['data']['value'] is None
    state = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor'], 'mode': 'state'})
    assert {r['key'] for r in state['rows']} == {'k1', 'k3'}
    # a reader failing mid-batch: what it read before is still emitted, and the source reports the error
    FakeBus.messages += [M('orders', b'{"n": 5}', key=b'k5', message_id='5'), 'BOOM',
                         M('orders', b'{"n": 6}', key=b'k6', message_id='6')]
    r = _drain(svc, res)
    run = next(iter(svc._running.values()))
    assert [e['data']['key'] for e in r['events']] == ['k5']
    assert 'corrupt record' in run.source.last_error
    r = _drain(svc, res)
    assert [e['data']['key'] for e in r['events']] == ['k6'] and not run.source.last_error
    assert run.source.position() == {'i': 7}
    h = run.source.health()
    assert h['decoders'] == {'value': ['confluent', 'json', 'text', 'binary'], 'key': ['confluent', 'json', 'text', 'binary']}
    assert h['decode_failures']['confluent']['count'] == 1 and h['destination'] == 'fakebus://topic/orders'


def test_broker_source_switches_and_json_lines(bus, monkeypatch):
    svc, tools = bus
    monkeypatch.setenv('SAJHA_STREAMS_BROKERS_HEADERS', 'false')
    monkeypatch.setenv('SAJHA_STREAMS_BROKERS_TOMBSTONES', 'false')
    FakeBus.messages = [RawMessage('lines', b'{"a": 1}\n{"a": 2}\n', key=b'k', message_id='1', headers=[('h', b'v')]),
                        RawMessage('lines', None, key=b'k', message_id='2')]
    res = tools['fb__stream'].execute({'topic': 'lines', 'mode': 'events', 'start': 'earliest'})
    evs = [e['data'] for e in res['events']]
    assert evs[0]['value'] == [{'a': 1}, {'a': 2}] and evs[0]['_decoded_by'] == {'value': 'json-lines'}
    assert 'headers' not in evs[0] and 'tombstone' not in evs[1]
    state = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor'], 'mode': 'state'})
    assert [r['data']['value'] for r in state['rows']] == [None]          # kept: tombstones are off


def test_source_validation_and_key_from():
    from sajha.streams.sources import source_class
    from sajha.streams.sources.kafka import KafkaSource
    cls = source_class({'type': 'kafka'})
    assert cls is KafkaSource
    assert cls.validate({'connection': 'c', 'start': 'soon'}) == [
        "stream.source.start: start 'soon': one of now, earliest, last:N, seconds:S, time:T"]
    assert 'key_from' in cls.validate({'connection': 'c', 'key_from': 'body'})[0]
    assert "unknown decoder 'jsn'" in cls.validate({'connection': 'c', 'value_decoders': 'jsn,text'})[0]
    assert cls.validate({'connection': 'c', 'start': 'time:2026-01-01T00:00:00Z', 'key_from': 'header:id'}) == []


def test_lint_reports_a_broker_connection_its_driver_refuses(tmp_path, monkeypatch):
    import sajha.core.storage as storage
    from sajha.connectors import store as cstore
    from sajha.quality.lint import _lint_broker_connections
    monkeypatch.setattr(storage, '_storage', storage.LocalStorageBackend(str(tmp_path)))
    d = tmp_path / 'config' / 'connectors'
    d.mkdir(parents=True)
    (d / 'badbus.json').write_text(json.dumps({'id': 'badbus', 'kind': 'kafka', 'allow': {'topics': ['*']},
                                               'options': {'bootstrap_servers': 'b:1', 'readcommitted': False}}))
    (d / 'goodbus.json').write_text(json.dumps({'id': 'goodbus', 'kind': 'kafka', 'allow': {'topics': ['*']},
                                                'options': {'bootstrap_servers': 'b:1'}}))
    cstore.forget()
    try:
        found = _lint_broker_connections('')
    finally:
        cstore.forget()
    assert [(f.tool, f.rule, f.level) for f in found] == [('connection:badbus', 'broker-connection', 'error')]
    assert "did you mean 'read_committed'" in found[0].message
