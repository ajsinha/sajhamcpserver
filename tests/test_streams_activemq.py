# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
ActiveMQ as a broker kind (docs/architecture/Streaming Tools.md §16.5): ActiveMQ Classic and Artemis.

Without a broker: the selector grammar, the driver's option declarations and form, typed destinations
and the allowlist, messages from STOMP and AMQP (TextMessage, BytesMessage, a map, an ObjectMessage
never deserialized), TLS that verifies the host name, the browse memory and the start of a queue, and
the topic reader's subscription headers (selector, retroactive, Artemis routing type) over a stand-in
STOMP client.

Against real brokers, through the test bench (tests/broker_bench.py; skipped when absent, and each ends
with the bench's "broker unchanged" check: queue depth as produced, nothing dequeued, no consumer and no
durable subscription left): a topic through a non-durable subscription with a selector; a queue browsed
and re-browsed (only unseen messages emitted); list and describe through management and without it;
the connection test.
"""

import json
import ssl
import sys
import time
import types

import pytest

from sajha.streams.brokers import jms_selector
from sajha.streams.brokers.base import RawMessage, Start, Subscription
from tests.broker_bench import broker_bench  # noqa: F401  (the fixture)

LIVE = pytest.mark.parametrize('broker_bench', ['activemq', 'activemq-artemis'], indirect=True)


# ── selectors ──────────────────────────────────────────────────────────

@pytest.mark.parametrize('text,canon', [
    ("region = 'EU'", "region = 'EU'"),
    ("region='EU' and priority>4", "region = 'EU' AND priority > 4"),
    ("JMSType IN ('a', 'b') OR NOT (x IS NULL)", "JMSType IN ('a', 'b') OR NOT (x IS NULL)"),
    ("name LIKE 'ab\\_%' ESCAPE '\\' AND amount NOT BETWEEN 1 AND 2.5", "name LIKE 'ab\\_%' ESCAPE '\\' AND amount NOT BETWEEN 1 AND 2.5"),
    ("flag = TRUE AND note <> 'it''s'", "flag = TRUE AND note <> 'it''s'"),
])
def test_selector_grammar_accepts_and_canonicalises(text, canon):
    assert jms_selector.check(text) == (canon, [])


@pytest.mark.parametrize('text,why', [
    ('', 'empty'),
    ("a = 'x'; DROP", 'unexpected text'),
    ("a = 'unterminated", 'unexpected text'),
    ('a = b', 'expected a literal'),
    ('a + 1 = 2', 'unexpected text'),
    ('upper(a) = 1', 'expected a comparison'),
    ("a = 'x'\nb = 1", 'control characters'),
    ('(' * 12 + "a = 1" + ')' * 12, 'nested'),
    (' OR '.join(f'a{i} = 1' for i in range(51)), 'more than 50'),
    ("a = 'x' " + 'x' * 1000, 'longer than'),
    ('a IN (1, 2)', 'expected str'),
])
def test_selector_grammar_refuses(text, why):
    canon, problems = jms_selector.check(text)
    assert canon == '' and problems and why in problems[0]


def test_selector_is_configuration_checked_at_load_time():
    from sajha.streams.sources import source_class
    amq, kafka = source_class({'type': 'activemq'}), source_class({'type': 'kafka'})
    assert amq.validate({'connection': 'c', 'selector': "region = 'EU'"}) == []
    assert 'unexpected text' in amq.validate({'connection': 'c', 'selector': "1=1; --"})[0]
    assert kafka.validate({'connection': 'c', 'selector': "a = 'x'"}) == ['stream.source.selector: a kafka source has no selectors']
    # the generated stream tool takes only a topic: a model cannot pass a selector
    from sajha.connectors.model import parse
    from sajha.connectors.service import tool_configs
    cfg = tool_configs(parse({'id': 'mq', 'kind': 'activemq', 'options': {'servers': ['b:61613']},
                              'allow': {'topics': ['queue/orders.*']}}))
    stream = cfg['mq__stream']
    assert 'selector' not in stream['inputSchema']['properties'] and stream['stream']['source']['type'] == 'activemq'
    assert 'queue/<name>' in stream['inputSchema']['properties']['topic']['description']
    assert 'nothing is consumed' in stream['description'] and 'partition' not in stream['description']


# ── options, form, destinations ────────────────────────────────────────

def test_driver_declaration_and_validation():
    from sajha.streams.brokers.activemq import ActiveMQDriver
    assert ActiveMQDriver.validate({'servers': ['a:61613', 'b:61613'], 'auth_profile': 'tls', 'user': 'reader'},
                                   {'password': 'env:AMQ'}) == []
    joined = '; '.join(ActiveMQDriver.validate({'server': 'a', 'management_url': 'jolokia', 'flavor': 'artmis'},
                                               {'pasword': 'env:X'}))
    assert "options.server: not an option of this kind (did you mean 'servers'?)" in joined
    assert 'options.servers: required' in joined and 'options.management_url: an http' in joined
    assert "did you mean 'artemis'" in joined and "did you mean 'password'" in joined
    probs = ActiveMQDriver.validate({'servers': 'a', 'auth_profile': 'mtls'}, {})
    assert any('tls_cert_file: required by the mtls profile' in p for p in probs)
    assert 'options.start' in ActiveMQDriver.validate({'servers': 'a', 'start': 'soon'}, {})[0]
    assert 'at least 1' in ActiveMQDriver.validate({'servers': 'a', 'browse_max_messages': 0}, {})[0]
    caps = ActiveMQDriver.CAPABILITIES
    assert caps.server_side_filter and caps.browse and caps.depth and not caps.replay and not caps.resume
    assert caps.destination_types == ('topic', 'queue')
    from sajha.connectors.service import kinds
    row = next(k for k in kinds() if k['kind'] == 'activemq')
    assert row['family'] == 'stream' and row['pip'] == 'stomp.py'
    assert row['broker']['shared']['servers'] == 'servers' and row['broker']['shared']['password'] == 'password'
    kafka = next(k for k in kinds() if k['kind'] == 'kafka')
    assert kafka['broker']['shared']['servers'] == 'bootstrap_servers'
    groups = {o['group'] for o in row['broker']['options']}
    assert {'connection', 'auth', 'tls', 'management', 'decoding', 'reading'} <= groups
    json.dumps(row)
    from sajha.connectors.model import ConnectorConfigError, parse
    with pytest.raises(ConnectorConfigError, match="did you mean 'heartbeat_ms'"):
        parse({'id': 'mq', 'kind': 'activemq', 'options': {'servers': 'b:1', 'heartbeat': 5}, 'allow': {'topics': ['*']}})


def test_typed_destinations_and_the_allowlist():
    from sajha.connectors.model import parse
    from sajha.streams.brokers import driver
    d = driver('activemq')
    for value, want in (('queue/orders.eu', ('queue', 'orders.eu')), ('topic/prices', ('topic', 'prices')),
                        ('prices', ('topic', 'prices')), ('activemq://queue/trades', ('queue', 'trades'))):
        dest = d.destination(value)
        assert (dest.type, dest.name) == want
    assert d.destination('queue/trades').uri == 'activemq://queue/trades'
    assert d.allowlist_name(d.destination('queue/trades')) == 'queue/trades'
    with pytest.raises(ValueError, match='reads activemq://'):
        d.destination('kafka://x')
    conn = parse({'id': 'mq', 'kind': 'activemq', 'options': {'servers': 'b:61613'},
                  'allow': {'topics': ['queue/orders.*', 'topic/prices.>', 'topic/fx']}})
    assert conn.topic_allowed('queue/orders.eu') and not conn.topic_allowed('topic/orders.eu')
    assert conn.topic_allowed('topic/prices.>') and not conn.topic_allowed('topic/>')
    # without management, listing shows the names the allowlist spells out
    rows = d.list_destinations(conn)
    assert [r['topic'] for r in rows] == ['topic/fx', 'topic/prices.>'] and rows[0]['listed_from'] == 'allowlist'
    assert rows[1]['wildcard'] is True and 'wildcard' not in rows[0]


# ── messages ───────────────────────────────────────────────────────────

def test_messages_from_stomp():
    from sajha.streams.brokers.activemq import message_from_stomp
    m = message_from_stomp({'message-id': 'ID:1', 'destination': '/topic/prices.eu', 'timestamp': '1700000000123',
                            'subscription': 's', 'content-length': '7', 'priority': '4', 'region': 'EU',
                            'content-type': 'application/json'}, b'{"a":1}', 'topic')
    assert (m.destination, m.message_id, m.timestamp, m.content_type) == ('topic/prices.eu', 'ID:1', 1700000000.123,
                                                                          'application/json')
    assert dict(m.headers) == {'priority': b'4', 'region': b'EU'} and m.partition is None and m.event_id == 'ID:1'
    obj = message_from_stomp({'message-id': 'ID:2', 'destination': 'q'}, b'\xac\xed\x00\x05sr\x00\x10java', 'queue')
    stub = json.loads(obj.value)
    assert stub['_encoded'] == 'java-serialized' and 'never deserialized' in stub['note'] and stub['bytes'] == 12


def test_messages_from_amqp():
    from sajha.streams.brokers.activemq import message_from_amqp

    class M:
        def __init__(self, body, ann=None, props=None, mid=None, ct=None):
            self.body, self.annotations, self.properties, self.id, self.content_type = body, ann or {}, props or {}, mid, ct
            self.creation_time, self.correlation_id, self.subject = 1700000000.5, None, None
    text = message_from_amqp(M('{"a": 1}', mid='ID:t', props={'region': 'EU'}), 'queue', 'q')
    assert text.value == b'{"a": 1}' and text.content_type == 'text/plain' and text.message_id == 'ID:t'
    assert text.headers == [('region', b'EU')] and text.destination == 'queue/q'
    raw = message_from_amqp(M(memoryview(b'\x01\x02')), 'queue', 'q')
    assert raw.value == b'\x01\x02' and raw.message_id.startswith('sha256:')       # no id: a content hash
    assert message_from_amqp(M(memoryview(b'\x01\x02')), 'queue', 'q').message_id == raw.message_id
    mp = message_from_amqp(M({'a': 1, 'b': 'x'}), 'queue', 'q')
    assert json.loads(mp.value) == {'a': 1, 'b': 'x'} and mp.content_type == 'application/json'
    obj = message_from_amqp(M(b'whatever', ann={'x-opt-jms-msg-type': 1}), 'queue', 'q')
    assert json.loads(obj.value)['_encoded'] == 'java-serialized'


# ── a stand-in STOMP client ────────────────────────────────────────────

class FakeStomp:
    """Records what the driver asks of stomp.py; ``server`` is the CONNECTED frame's server header."""
    server = 'ActiveMQ/6.1.7'
    check_hostname = True
    made = []

    class Connection12:
        def __init__(self, hosts, **kw):
            self.hosts, self.kw, self.ssl, self.subs, self.unsubs, self.listener = hosts, kw, None, [], [], None
            FakeStomp.made.append(self)
            self.transport = types.SimpleNamespace(socket=None)

        def set_ssl(self, for_hosts=(), key_file=None, cert_file=None, ca_certs=None, cert_validator=None,
                    ssl_version=None, password=None, verify=True):
            self.ssl = dict(ssl_version=ssl_version, verify=verify, ca_certs=ca_certs)

        def set_listener(self, name, listener):
            self.listener = listener

        def connect(self, user, password, wait=False, **kw):
            self.user, self.password = user, password
            if self.ssl:
                ctx = types.SimpleNamespace(check_hostname=FakeStomp.check_hostname and self.ssl['verify'],
                                            verify_mode=ssl.CERT_REQUIRED if self.ssl['verify'] else ssl.CERT_NONE)
                self.transport.socket = types.SimpleNamespace(context=ctx)
            self.listener.on_connected(types.SimpleNamespace(headers={'server': FakeStomp.server}))

        def subscribe(self, destination, id, ack='auto', headers=None):
            self.subs.append((destination, id, ack, dict(headers or {})))
            if (headers or {}).get('browser') == 'true':      # a browse: what is waiting, then the end frame
                for mid in FakeStomp.queue:
                    self.deliver({'subscription': id, 'message-id': mid, 'destination': destination}, b'{}')
                self.deliver({'subscription': id, 'browser': 'end', 'message-id': '0'}, b'')

        def unsubscribe(self, id, headers=None):
            self.unsubs.append(id)

        def disconnect(self, *a, **k):
            pass

        def deliver(self, headers, body):
            self.listener.on_message(types.SimpleNamespace(headers=headers, body=body))


@pytest.fixture
def fake_stomp(monkeypatch):
    FakeStomp.made, FakeStomp.server, FakeStomp.check_hostname, FakeStomp.queue = [], 'ActiveMQ/6.1.7', True, []
    monkeypatch.setitem(sys.modules, 'stomp', FakeStomp)
    from sajha.streams.brokers import activemq
    activemq._FLAVORS.clear()
    monkeypatch.setenv('AMQ_PW', 'pw')
    return FakeStomp


def _conn(**options):
    from sajha.connectors.model import parse
    return parse({'id': 'mq', 'kind': 'activemq', 'options': dict({'servers': ['a:61613', 'b:61614']}, **options),
                  'secrets': {'password': 'env:AMQ_PW'}, 'allow': {'topics': ['topic/prices.*', 'queue/orders']}})


def test_tls_verifies_the_host_name(fake_stomp):
    from sajha.streams.brokers.activemq import stomp_connect
    from sajha.streams.brokers.base import BrokerError
    c, listener = stomp_connect(_conn(auth_profile='tls', user='reader'))
    assert c.hosts == [('a', 61613), ('b', 61614)] and c.user == 'reader' and c.password == 'pw'
    assert c.ssl['ssl_version'] == ssl.PROTOCOL_TLS_CLIENT and c.ssl['verify'] is True
    assert c.kw['heartbeats'] == (10000, 10000) and c.kw['auto_decode'] is False
    fake_stomp.check_hostname = False          # a client library that wrapped without checking the host
    with pytest.raises(BrokerError, match='without verifying'):
        stomp_connect(_conn(auth_profile='tls'))
    c, _ = stomp_connect(_conn(tls=True, tls_verify=False))      # an explicit opt-out is honoured
    assert c.ssl['verify'] is False
    assert stomp_connect(_conn())[0].ssl is None


def test_topic_reader_subscribes_without_changing_the_broker(fake_stomp):
    from sajha.streams.brokers import driver
    d = driver('activemq')
    conn = _conn(retroactive_topics=['prices.eu'])
    sub = Subscription(destination=d.destination('topic/prices.eu'), start=Start('last', 10),
                       selector="region='EU'", position={'seen_until': 1700000000.0})
    r = d.open(conn, sub)
    r.open()
    c = fake_stomp.made[-1]
    dest, sid, ack, headers = c.subs[0]
    assert (dest, ack) == ('/topic/prices.eu', 'auto')
    assert headers == {'selector': "region = 'EU'", 'activemq.prefetchSize': '1000', 'activemq.retroactive': 'true'}
    assert not any('durable' in k or 'subscriptionName' in k for k in headers)
    c.deliver({'subscription': sid, 'message-id': 'ID:1', 'destination': '/topic/prices.eu'}, b'{"p": 1}')
    got = r.poll(10, 0)
    assert [m.message_id for m in got] == ['ID:1'] and r.position()['seen_until']
    h = r.health()
    assert h['selector'] == "region = 'EU'" and h['retroactive'] is True and h['gap']['reason'] == 'resubscribed'
    r.close()
    assert c.unsubs == [sid]
    # Artemis: the routing type in a header, no prefix; a start it cannot honour is "now", and said so
    fake_stomp.server = 'ActiveMQ-Artemis/2.42.0 ActiveMQ Artemis Messaging Engine'
    from sajha.streams.brokers import activemq
    activemq._FLAVORS.clear()
    r = d.open(_conn(), Subscription(destination=d.destination('topic/prices.>'), start=Start('earliest')))
    r.open()
    c = fake_stomp.made[-1]
    dest, sid, _, headers = c.subs[0]
    assert dest == 'prices.>' and headers == {'subscription-type': 'MULTICAST'}
    assert 'started now' in r.health()['start'] and 'earliest' in r.health()['start'] and 'gap' not in r.health()
    # a wildcard reaches only what the allowlist lets through
    c.deliver({'subscription': sid, 'message-id': 'a', 'destination': 'prices.eu'}, b'1')
    c.deliver({'subscription': sid, 'message-id': 'b', 'destination': 'secret.x'}, b'2')
    assert [m.message_id for m in r.poll(10, 0)] == ['a'] and r.health()['filtered_by_allowlist'] == 1
    # the connection lost: a ReaderError the reconnecting wrapper reopens on
    c.listener.on_disconnected()
    from sajha.streams.brokers.base import ReaderError
    with pytest.raises(ReaderError) as e:
        r.poll(10, 0)
    assert e.value.reconnect


def test_queue_is_browsed_and_peek_only(fake_stomp):
    from sajha.streams.brokers import driver
    from sajha.streams.brokers.base import BrokerError
    d = driver('activemq')
    conn = _conn(browse_interval_seconds=1)
    with pytest.raises(BrokerError, match='peek only'):
        d.open(conn, Subscription(destination=d.destination('queue/orders'), materialized=True))
    fake_stomp.queue = ['m0', 'm1', 'm2']
    r = d.open(conn, Subscription(destination=d.destination('queue/orders'), start=Start('last', 2)))
    r.open()                                                               # waits for the first browse
    c = fake_stomp.made[-1]
    dest, sid, ack, headers = c.subs[0]
    assert dest == '/queue/orders' and headers == {'browser': 'true'}
    assert [m.message_id for m in r.poll(10, 0)] == ['m1', 'm2']        # last:2 of what is waiting
    assert r.health()['depth'] == 3 and c.unsubs == [sid]
    fake_stomp.queue = ['m1', 'm2', 'm3']                                 # m0 was consumed by someone else
    r.last_browse_at -= 2                                                  # the interval has passed
    assert r.poll(10, 0) == []                                            # the browse starts
    assert [m.message_id for m in r.poll(10, 0)] == ['m3']               # only what was not seen
    assert set(r.memory.ids) == {'m1', 'm2', 'm3'} and r.health()['browses'] == 2
    r.close()


def test_browse_memory_is_bounded_and_start_is_applied_to_the_first_browse():
    from sajha.streams.brokers.activemq import _BrowseMemory, _Browser
    mem = _BrowseMemory(3)
    for i in range(5):
        mem.add(str(i))
    assert list(mem.ids) == ['2', '3', '4']
    mem.replace([str(i) for i in range(10)])
    assert list(mem.ids) == ['7', '8', '9']
    msgs = [RawMessage('queue/q', b'x', message_id=str(i), timestamp=100.0 + i) for i in range(5)]
    for start, want in ((Start('now'), []), (Start('earliest'), ['0', '1', '2', '3', '4']),
                        (Start('time', at=103.0), ['3', '4']), (Start('last', 0), [])):
        b = _Browser()
        b._browse_init(_conn_stub(), Subscription(destination=None, start=start))
        b.browses = 1
        assert [m.message_id for m in b._settle(msgs, True)] == want


def _conn_stub():
    from sajha.connectors.model import parse
    return parse({'id': 'mq', 'kind': 'activemq', 'options': {'servers': 'a'}, 'allow': {'topics': ['*']}})


def test_studio_offers_activemq_connections(tmp_path, monkeypatch):
    import sajha.core.storage as storage
    from sajha.connectors import store
    from sajha.studio import stream_tool_builder as b
    monkeypatch.setattr(storage, '_storage', storage.LocalStorageBackend(str(tmp_path)))
    d = tmp_path / 'config' / 'connectors'
    d.mkdir(parents=True)
    (d / 'mq.json').write_text(json.dumps({'id': 'mq', 'kind': 'activemq', 'options': {'servers': 'a:61613'},
                                           'allow': {'topics': ['queue/orders', 'topic/prices.*']}}))
    store.forget()
    try:
        conns = b.broker_connections()
        assert conns == [{'id': 'mq', 'kind': 'activemq', 'label': conns[0]['label'],
                          'allow': ['queue/orders', 'topic/prices.*'], 'topics': ['queue/orders']}]
        form = next(k for k in b.source_kinds() if k['kind'] == 'activemq')['form']
        assert [f['name'] for f in form] == ['connection', 'topic', 'selector']
        conn, _ = store.get('mq')
        assert b._broker_topic_allowed(conn, 'queue/orders') and not b._broker_topic_allowed(conn, 'topic/orders')
        assert b._broker_topic_allowed(conn, 'activemq://queue/orders')
        form = {'name': 'amq_orders', 'description': 'Orders waiting.', 'modes': ['events'],
                'source': {'type': 'activemq', 'settings': {'connection': 'mq', 'topic': 'queue/orders',
                                                            'selector': "region = 'EU' ; x"}}}
        cfg = b.build_config(form)
        assert cfg['stream']['source']['selector'] == "region = 'EU' ; x"
        errors = b.check(cfg, form).get('errors') or []
        assert any(e['field'] == 'source.selector' and 'unexpected text' in e['message'] for e in errors)
        form['source']['settings']['topic'] = 'topic/orders'
        errors = b.check(b.build_config(form), form).get('errors') or []
        assert any(e['field'] == 'source.topic' for e in errors)
    finally:
        store.forget()


# ── against real brokers ───────────────────────────────────────────────

@pytest.fixture
def make_env(tmp_path, monkeypatch):
    """A stream service over Data Connectors records (no web app): ``make_env([record])`` -> (service, tools)."""
    import sajha.core.storage as storage
    from sajha.connectors import store as cstore
    from sajha.core import state as state_mod
    from sajha.core.state.memory import MemoryStateStore
    from sajha.streams import cursor as cursors, decoders, settings, topics
    from sajha.streams.brokers import activemq
    activemq._FLAVORS.clear()
    monkeypatch.setattr(storage, '_storage', storage.LocalStorageBackend(str(tmp_path)))
    for k, v in {'ENABLED': 'true', 'TOPICS_DEFAULT_ENABLED': 'true', 'SOURCES_ACTIVEMQ_ENABLED': 'true',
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

    def make(records, extra_tools=None):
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
        for n, c in (extra_tools or {}).items():
            tools[n] = StreamingTool(c)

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
        svc.shutdown()                   # closes every subscription before the bench checks the broker
    state_mod.set_state_store(None)
    cstore.forget()


def collect(svc, res, n, seconds=15.0):
    events = list(res['events'])
    cursor = res['cursor']
    deadline = time.time() + seconds
    while len(events) < n and time.time() < deadline:
        r = svc.read({'stream_id': res['stream_id'], 'cursor': cursor, 'wait_ms': 1000})
        cursor = r['cursor']
        events += r['events']
    res['cursor'], res['events'] = cursor, []        # the next call reads on from here
    return [e['data'] for e in events]


def _selector_tool(cid, topic, selector):
    return {'name': f'{cid}_sel', 'description': 'A selected topic.', 'implementation': 'sajha.streams.tool.StreamingTool',
            'inputSchema': {'type': 'object', 'properties': {}},
            'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': True},
            'stream': {'source': {'type': 'activemq', 'connection': cid, 'topic': topic, 'selector': selector},
                       'topic': f'{cid}_sel', 'modes': ['events', 'state', 'digest'], 'key_field': '$.key',
                       'retention': {'max_events': 500, 'max_age_seconds': 3600},
                       'read': {'max_events': 200, 'max_bytes': 32768, 'max_event_bytes': 8192, 'max_wait_ms': 20000}}}


@LIVE
def test_topic_non_durable_subscription_with_a_selector(broker_bench, make_env):
    b = broker_bench
    topic = b.create('prices', type='topic')
    rec = dict(b.connection('mq'), masking=[{'column': 'trader', 'mode': 'redact'}])
    svc, tools = make_env([rec], {'mq_sel': _selector_tool('mq', topic, "region = 'EU'")})
    res = tools['mq__stream'].execute({'topic': topic, 'mode': 'events'})
    sel = tools['mq_sel'].execute({'mode': 'events'})
    time.sleep(1.0)                                   # the subscriptions are open
    b.produce(topic, json.dumps({'px': 1, 'trader': 'ann'}).encode(), headers=[('region', 'EU')], text=True)
    b.produce(topic, b'{"px": 2}', headers=[('region', 'US')])
    evs = collect(svc, res, 2)
    assert sorted(e['value']['px'] for e in evs) == [1, 2]
    first = next(e for e in evs if e['value']['px'] == 1)
    assert first['value']['trader'] == '[REDACTED]' and first['headers']['region'] == 'EU'
    assert first['message_id'] and first['key'] == first['message_id'] and 'partition' not in first
    sevs = collect(svc, sel, 1, seconds=5)
    assert [e['value']['px'] for e in sevs] == [1]                   # filtered at the broker
    run = next(r for r in svc._running.values() if r.topic.base == 'mq_sel')
    h = run.source.health()
    assert h['selector'] == "region = 'EU'" and h['reader']['durable'] is False
    assert h['reader']['flavor'] == b.flavor
    # describe through management: consumers while the streams run
    d = tools['mq__describe_topic'].execute({'topic': topic})
    assert d['destination'] == f'activemq://{topic}' and d['described_from'] == 'management'
    assert d['consumers'] >= 1


@LIVE
def test_queue_is_browsed_never_consumed(broker_bench, make_env):
    b = broker_bench
    q = b.create('orders', type='queue')
    b.produce(q, b'{"n": 1}', headers=[('kind', 'a')], text=True)
    b.produce(q, b'{"n": 2}', headers=[('kind', 'b')])
    b.produce(q, b'\xac\xed\x00\x05sr\x00\x08whatever', headers=[('kind', 'obj')])
    if b.flavor == 'artemis':
        b.produce_amqp(q, {'n': 4, 'm': 'map'}, {'kind': 'map'})
    n0 = 4 if b.flavor == 'artemis' else 3
    rec = b.connection('mq', browse_interval_seconds=1, start='earliest')
    svc, tools = make_env([rec])
    # describe and list through management
    d = tools['mq__describe_topic'].execute({'topic': q})
    assert d['depth'] == n0 and d['messages'] == n0 and d['consumers'] == 0 and d['browse'] is True
    listed = tools['mq__list_topics'].execute({'pattern': 'queue/sajha_bench_orders*'})
    assert q in [t['topic'] for t in listed['topics']]
    res = tools['mq__stream'].execute({'topic': q, 'mode': 'events', 'start': 'earliest'})
    evs = collect(svc, res, n0)
    by_kind = {e["headers"]["kind"]: e for e in evs}
    assert by_kind['a']['value'] == {'n': 1} and by_kind['b']['value'] == {'n': 2}
    assert by_kind['obj']['value']['_encoded'] == 'java-serialized'
    if b.flavor == 'artemis':
        assert by_kind['map']['value'] == {'n': 4, 'm': 'map'}
    assert len({e['message_id'] for e in evs}) == n0
    # a new message: the next browse emits only it
    b.produce(q, b'{"n": 5}', headers=[('kind', 'late')], text=True)
    more = collect(svc, res, 1, seconds=10)
    assert [e['headers']['kind'] for e in more] == ['late']
    time.sleep(1.5)
    assert collect(svc, res, 1, seconds=2.5) == []                     # re-browsed: nothing new
    run = next(iter(svc._running.values()))
    h = run.source.health()
    assert h['depth'] == n0 + 1 and h['reader']['browses'] >= 3 and h['reader']['flavor'] == b.flavor


@LIVE
def test_queue_selector_and_listing_without_management(broker_bench, make_env):
    b = broker_bench
    q = b.create('trades', type='queue')
    for k in ('EU', 'US', 'EU'):
        b.produce(q, json.dumps({'region': k}).encode(), headers=[('region', k)], text=True)
    rec = b.connection('plain', management=False, start='earliest')
    rec['allow'] = {'topics': [q, 'queue/sajha_bench_*']}
    svc, tools = make_env([rec], {'plain_sel': _selector_tool('plain', q, "region = 'EU'")})
    assert [t['topic'] for t in tools['plain__list_topics'].execute({})['topics']] == [q]
    d = tools['plain__describe_topic'].execute({'topic': q})
    assert d['described_from'] == 'browse' and d['depth'] == 3
    res = tools['plain_sel'].execute({'mode': 'events', 'start': 'earliest'})
    evs = collect(svc, res, 2, seconds=8)
    assert [e['value']['region'] for e in evs] == ['EU', 'EU']
    t = driver_test(rec)
    assert t['success'] and t['flavor'] == b.flavor and t['server']


def driver_test(rec):
    from sajha.connectors.model import parse
    from sajha.streams.brokers import driver
    return driver('activemq').test(parse(rec))


@LIVE
def test_protobuf_bytes_message_with_a_fixed_descriptor(broker_bench, make_env, tmp_path):
    """A BytesMessage carrying Protobuf decodes through the same chain as on Kafka; the per-topic options
    match the typed name (queue/<name>)."""
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
    F = descriptor_pb2.FieldDescriptorProto
    f = descriptor_pb2.FileDescriptorProto(name='tick.proto', package='mkt', syntax='proto3')
    m = f.message_type.add(name='Tick')
    m.field.add(name='sym', number=1, type=F.TYPE_STRING, label=F.LABEL_OPTIONAL)
    m.field.add(name='px_micros', number=2, type=F.TYPE_INT64, label=F.LABEL_OPTIONAL)
    desc = tmp_path / 'tick.desc'
    desc.write_bytes(descriptor_pb2.FileDescriptorSet(file=[f]).SerializeToString())
    pool = descriptor_pool.DescriptorPool()
    pool.AddSerializedFile(f.SerializeToString())
    Tick = message_factory.GetMessageClass(pool.FindMessageTypeByName('mkt.Tick'))
    b = broker_bench
    q = b.create('ticks', type='queue')
    b.produce(q, Tick(sym='ABC', px_micros=2 ** 40).SerializeToString())
    rec = b.connection('pb', start='earliest', protobuf_descriptor_file=str(desc),
                       topic_message_types={'queue/sajha_bench_ticks_*': 'mkt.Tick'},
                       topic_value_decoders={'queue/sajha_bench_ticks_*': 'protobuf, json, binary'})
    svc, tools = make_env([rec])
    res = tools['pb__stream'].execute({'topic': q, 'mode': 'events', 'start': 'earliest'})
    evs = collect(svc, res, 1)
    assert evs[0]['value'] == {'sym': 'ABC', 'px_micros': str(2 ** 40)}
    assert evs[0]['_decoded_by'] == {'value': 'protobuf-fixed'}
    assert tools['pb__describe_topic'].execute({'topic': q})['decoders']['value'] == ['protobuf', 'json', 'binary']
