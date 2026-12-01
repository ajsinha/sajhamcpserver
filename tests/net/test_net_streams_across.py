# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
Streaming tools across SAJHA Net (Roadmap L63; docs/architecture/Streaming Tools.md §15; protocol §15.11):
three in-process SajhaNetService instances (risk-eu the home, cust-na the host of the streams, treasury-na a
member that does not list ``streams``), their MCP endpoints served by the real ``_serve_net`` so forwarded
calls stream, with a small identity resolver that carries the home user (guest and test-admin-key users too).

Covers: everything off by default (today's guard); export only by an exact rule with ``streams: true`` (a
wildcard or a pattern never exports one) and only to peers that list ``streams``; the stream offer (raw events
only with ``raw_events``); open, read and close through the home's shared tools with a home handle pinned to
one host and the host's cursor in the home's signed envelope (a forged or foreign cursor refused without a
hop); identity isolation at the host (another user, a wrong handle, the same account's local list); raw events
refused by default; classified streams refused, redacted or digest-only; the test admin key; guest caps and no
watches; the host gone, blocked or the tool withdrawn (the stream ends with a reason and a suggested start) and
an unreachable host (retryable, handle kept); a waiting read on the forwarded call's event stream with its wait
clamped below the hop's deadline; a watch armed at the host and followed by the home; linked audit; 2025-11-25
hops refused.
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from sajha.core.state.memory import MemoryStateStore
from sajha.net import EXTENSION_ID, plugins
from sajha.net.integration import streams as NS
from sajha.observability.caller import Caller, reset, set_caller
from sajha.streams import cursor as cursors
from sajha.streams import settings, topics
from sajha.streams.service import K, StreamError, StreamService
from sajha.streams.tool import SharedStreamTool, StreamingTool
from sajha.tools.base_mcp_tool import BaseMCPTool
from tests.net import test_net_routing_integration as tri
from tests.net.test_net_routing_integration import Echo, make, node, settle
from tests.net.test_net_streaming import StreamConnector, quick, stream_app_for

NET = 'acme-net'
QN = 'acme-net__cust-na__quakes_stream'
PN = 'acme-net__cust-na__people_stream'
EXACT = {'tools': ['quakes_stream', 'people_stream'], 'streams': True}
ORDINARY = {'tools': ['*']}


# ── the wiring ──────────────────────────────────────────────────────

class Feed(BaseMCPTool):
    """The request/response tool the host's poll sources wrap."""
    items: list = []

    def get_input_schema(self):
        return {'type': 'object', 'properties': {'region': {'type': 'string'}}}

    def get_output_schema(self):
        return {}

    def execute(self, arguments):
        return {'items': list(type(self).items)}


def stream_tool(name, **extra):
    cfg = {'name': name, 'implementation': 'sajha.streams.tool.StreamingTool', 'description': f'{name} feed',
           'annotations': {'readOnlyHint': True},
           'inputSchema': {'type': 'object', 'properties': {'region': {'type': 'string'}}},
           'stream': {'source': {'type': 'poll', 'tool': 'feed', 'interval_seconds': 3600, 'items': '$.items',
                                 'id': '$.id', 'time': '$.t'},
                      'key': ['region'], 'key_field': '$.id', 'modes': ['state', 'digest', 'events'],
                      'retention': {'max_events': 100, 'max_age_seconds': 3600},
                      'read': {'max_events': 20, 'max_bytes': 8192, 'max_wait_ms': 5000},
                      'digest': {'fields': {'$.mag': ['count', 'max'], '$.place': ['top:2']}}}}
    cfg.update(extra)
    return StreamingTool(cfg)


def shared(role):
    return SharedStreamTool({'name': f'sajha_stream_{role}', 'stream': {'shared': role},
                             'inputSchema': {'type': 'object', 'properties': {}}})


class TestIdentity(plugins.IdentityResolver):
    """Carries the home user's id; ``guest-*`` users are guests (map_roles) and ``tester`` came in under the
    test admin key, as the shipped resolvers mark them."""
    name = 'test_users'

    def outbound_headers(self, user):
        if not user or not user.get('user_id'):
            return {}
        return {'sajha-net-test-user': json.dumps({'id': user['user_id']})}

    def resolve(self, headers, sender, **kw):
        raw = headers.get('sajha-net-test-user')
        if not raw:
            return None
        uid = json.loads(raw)['id']
        guest = uid.startswith('guest-')
        return {'name': f'{sender}/{uid}', 'home': sender, 'user_id': uid, 'user_name': uid, 'roles': ['admin'],
                'is_admin': True, 'guest': guest, 'mapping': 'role_map' if guest else 'name', 'identity': 'test',
                'test_admin_key': uid == 'tester'}


def _stream_env(monkeypatch, serve=True, consume=True):
    for k, v in {'SAJHA_STREAMS_ENABLED': 'true', 'SAJHA_STREAMS_TOPICS_DEFAULT_ENABLED': 'true',
                 'SAJHA_STREAMS_SOURCES_POLL_MIN_INTERVAL_SECONDS': '1', 'SAJHA_STREAMS_CURSOR_SECRET': 'test-secret',
                 'SAJHA_STREAMS_WATCHES_WORKFLOW_HANDOFF': 'false',
                 'SAJHA_SAJHANET_STREAMS_SERVE': 'true' if serve else 'false',
                 'SAJHA_SAJHANET_STREAMS_CONSUME': 'true' if consume else 'false',
                 'SAJHA_SAJHANET_STREAMS_WATCHES_ENABLED': 'true'}.items():
        monkeypatch.setenv(k, v)
    settings.reset_for_tests()
    topics.reset_for_tests()
    monkeypatch.setattr(settings, 'overrides', lambda: {})
    cursors.reset_secret_cache()


def build(tmp_path, monkeypatch, serve=True, consume=True, rules=None):
    _stream_env(monkeypatch, serve, consume)
    from sajha.core import state as state_mod
    from sajha.streams import service as service_mod
    from sajha.streams import watches as watches_mod
    store = MemoryStateStore('netstreams:')
    state_mod.set_state_store(store)
    monkeypatch.setattr(tri, 'app_for', stream_app_for)
    conn = StreamConnector()
    Feed.items = [{'id': 'a', 'mag': 4.6, 'place': 'Chile', 't': 1}, {'id': 'b', 'mag': 5.2, 'place': 'Fiji', 't': 2}]
    host_tools = [Echo('rates', owner='cust-na'), Feed({'name': 'feed'}), stream_tool('quakes_stream'),
                  stream_tool('people_stream', data_classes={'results': {'place': 'eu-personal'}})] + \
        [shared(r) for r in ('read', 'close', 'list', 'watch')]
    a = make(tmp_path, 'risk-eu', conn, [Echo('var_calc', owner='risk-eu')] +
             [shared(r) for r in ('read', 'close', 'list', 'watch')], founder=True)
    b = make(tmp_path, 'cust-na', conn, host_tools)
    c = make(tmp_path, 'treasury-na', conn, [Echo('fx', owner='treasury-na')])
    export = list(rules if rules is not None else [EXACT, ORDINARY])
    for s in (a, b, c):
        s.authz.identity = TestIdentity()
        s.authz.nets = {NET: SimpleNamespace(settings=SimpleNamespace(export=export))}
    svc = StreamService(registry=b.tools_registry, store=store, worker_id='w1')
    monkeypatch.setattr(service_mod, '_service', svc)
    monkeypatch.setattr(watches_mod, '_watch', None)
    a.start(run_agents=False)
    a.ca_init(NET)
    assert node(a).try_join()
    for s in (b, c):
        s.start(run_agents=False)
        tok = a.ca_token(NET, 'cust-na' if s is b else 'treasury-na')
        s.enroll(NET, 'https://risk-eu.test', tok['token'], by='test')
        if s is c and 'streams' in node(c).extra_features:       # treasury-na does not list ``streams``
            node(c).extra_features.remove('streams')
            node(c).refresh_record()
        assert node(s).try_join()
    settle([a, b, c], 5)
    for s in (a, b, c):
        quick(s, progress_min_interval_ms=0, heartbeat_seconds=0.2)
    audits = []
    monkeypatch.setattr(NS, '_audit', lambda event, d, actor: audits.append(dict(d, _actor=actor)))
    token = set_caller(Caller('alice', roles=('user',), access=lambda n: True))
    return SimpleNamespace(a=a, b=b, c=c, conn=conn, svc=svc, store=store, export=export, audits=audits,
                           token=token, all=[a, b, c])


@pytest.fixture
def net(tmp_path, monkeypatch):
    env = build(tmp_path, monkeypatch)
    yield env
    teardown(env)


def teardown(env):
    reset(env.token)
    env.svc.shutdown()
    for s in env.all:
        s.stop()
        NS._instances.discard(s.catalogs.streams)        # one process holds one service outside tests
    from sajha.core import state as state_mod
    state_mod.set_state_store(None)
    cursors.reset_secret_cache()


def as_user(uid):
    return set_caller(Caller(uid, roles=('user',), access=lambda n: True))


def run(env, role, args):
    return env.a.tools_registry.get_tool(f'sajha_stream_{role}').execute(args)


def open_remote(env, name=QN, **args):
    out = env.a.tools_registry.get_tool(name).execute(dict({'region': 'pacific'}, **args))
    return out


def payload(out):
    return NS._payload(out)


def republish(env, export):
    """Change the host's export rules and let the home pull the catalog again."""
    env.export[:] = export
    book = env.b.catalogs.books[NET]
    book._own_cache = None
    book.invalidate()
    settle(env.all, 4)


def host_source(env):
    return next(iter(env.svc._running.values()))


def mcp_calls(env):
    return [json.loads(x[2]) for x in env.conn.mcp if x[1].get('mcp-method') == 'tools/call']


# ── off by default ──────────────────────────────────────────────────

def test_everything_off_by_default_keeps_todays_guard(tmp_path, monkeypatch):
    for k in ('SAJHA_SAJHANET_STREAMS_SERVE', 'SAJHA_SAJHANET_STREAMS_CONSUME'):
        monkeypatch.delenv(k, raising=False)
    assert NS.load_settings().serve is False and NS.load_settings().consume is False
    env = build(tmp_path, monkeypatch, serve=False, consume=False)
    try:
        assert 'streams' not in node(env.a).features and 'streams' not in node(env.b).features
        exported = {t['name'] for t in env.b.catalogs.books[NET].exports('risk-eu')}
        assert 'rates' in exported and not exported & {'quakes_stream', 'people_stream', 'sajha_stream_read'}
        assert env.a.tools_registry.get_tool(QN) is None
        assert env.a.tools_registry.get_tool('acme-net__cust-na__rates') is not None
        # a continuation forged by a home is refused before anything runs
        user = {'user_id': 'alice', 'authenticated': True, 'roles': ['user']}
        out = env.a.catalogs.router.call('acme-net__cust-na__rates', {'stream_id': 'st_x'}, user=user,
                                         net_meta={'continues': {'subscription': 'st_x', 'handle': 'sn_x'}},
                                         as_tool='sajha_stream_read')
        assert out['isError'] and NS._refusal(out)['reason'] == 'stream_unknown'
    finally:
        teardown(env)


# ── the offer ───────────────────────────────────────────────────────

def test_exact_rule_exports_to_peers_listing_streams_only(net):
    assert 'streams' in node(net.a).features and 'streams' not in node(net.c).features
    book = net.b.catalogs.books[NET]
    to_a = {t['name']: t for t in book.exports('risk-eu')}
    assert 'quakes_stream' in to_a and 'sajha_stream_read' not in to_a and 'sajha_stream_watch' not in to_a
    offer = to_a['quakes_stream']['_meta'][EXTENSION_ID]['stream']
    assert offer['modes'] == ['state', 'digest'] and offer['watches'] is True        # no raw events by default
    assert offer['key_arguments'] == ['region'] and offer['max_wait_ms'] > 0
    assert 'people_stream' not in to_a                                              # classified: refused
    assert 'quakes_stream' not in {t['name'] for t in book.exports('treasury-na')}   # no ``streams`` flag
    assert net.c.tools_registry.get_tool(QN) is None
    proxy = net.a.tools_registry.get_tool(QN)
    assert proxy is not None and proxy.meta['stream']['modes'] == ['state', 'digest']
    assert net.a.tools_registry.get_tool('acme-net__cust-na__sajha_stream_read') is None


@pytest.mark.parametrize('rule', [{'tools': ['*'], 'streams': True}, {'tools': ['quakes_*'], 'streams': True},
                                  {'tools': ['quakes_stream']}, {'tools': ['quakes_stream'], 'streams': True,
                                                                  'to_instances': ['treasury-na']}])
def test_a_wildcard_pattern_or_plain_rule_never_exports_a_stream(net, rule):
    republish(net, [rule, ORDINARY])
    assert 'quakes_stream' not in {t['name'] for t in net.b.catalogs.books[NET].exports('risk-eu')}
    assert net.a.tools_registry.get_tool(QN) is None
    assert net.a.tools_registry.get_tool('acme-net__cust-na__rates') is not None


def test_raw_events_only_with_the_rule_opt_in(net):
    out = open_remote(net, mode='events')
    assert out.get('isError') and 'not available' in NS._text(out)
    republish(net, [dict(EXACT, raw_events=True), ORDINARY])
    assert net.a.tools_registry.get_tool(QN).meta['stream']['modes'] == ['state', 'digest', 'events']
    p = payload(open_remote(net, mode='events', start='earliest'))
    assert [e['data']['id'] for e in p['events']] == ['a', 'b']


# ── open, read, close ───────────────────────────────────────────────

def test_open_read_close_with_a_pinned_home_handle(net):
    out = open_remote(net)
    assert not out.get('isError'), out
    p = payload(out)
    assert p['stream_id'].startswith('sn_') and p['cursor'].startswith('n1.')
    assert p['origin'] == {'net': NET, 'instance': 'cust-na'} and p['mode'] == 'state'
    assert {r['key'] for r in p['rows']} == {'a', 'b'}
    # the open went to the host with the home's handle; the host owns it under the net binding
    sent = mcp_calls(net)[-1]
    assert sent['params']['_meta'][EXTENSION_ID]['subscribe'] == {'handle': p['stream_id']}
    rec = net.a.catalogs.books[NET].kv.get(NS.SUB_KEY + p['stream_id'])
    host_sub = net.store.get(K.sub(rec['host_subscription']))
    assert host_sub['owner'] == f'{NET}/risk-eu/alice' and host_sub['net']['home_handle'] == p['stream_id']
    assert rec['host'] == 'cust-na' and rec['qualified_name'] == QN
    # read through the home's own shared tool
    Feed.items.append({'id': 'c', 'mag': 6.3, 'place': 'Japan', 't': 3})
    host_source(net).source.poll()
    r = run(net, 'read', {'stream_id': p['stream_id'], 'cursor': p['cursor']})
    assert r['stream_id'] == p['stream_id'] and r['cursor'].startswith('n1.') and r['cursor'] != p['cursor']
    assert {x['key'] for x in r['rows']} == {'a', 'b', 'c'} and r['transcript_digest']
    sent = mcp_calls(net)[-1]
    assert sent['params']['name'] == 'sajha_stream_read'
    assert sent['params']['_meta'][EXTENSION_ID]['continues'] == {'subscription': rec['host_subscription'],
                                                                  'handle': p['stream_id']}
    # list answers from the home's records, with no hop
    n = len(net.conn.mcp)
    listed = run(net, 'list', {})
    assert [s['id'] for s in listed['subscriptions']] == [p['stream_id']] and len(net.conn.mcp) == n
    assert listed['subscriptions'][0]['origin']['instance'] == 'cust-na'
    closed = run(net, 'close', {'stream_id': p['stream_id']})
    assert closed['closed'] and closed['totals']['transcript_digest']
    assert net.store.get(K.sub(rec['host_subscription'])) is None
    assert net.a.catalogs.books[NET].kv.get(NS.SUB_KEY + p['stream_id']) is None


def test_results_of_a_stream_are_never_cached(net, monkeypatch):
    monkeypatch.setattr(net.a.catalogs.settings, 'cache_seconds', 60)
    assert net.a.catalogs._cache_key(QN, {'region': 'pacific'}, {'user_id': 'alice', 'authenticated': True}) is None


# ── the cursor envelope and identity ────────────────────────────────

def test_forged_or_foreign_cursor_refused_without_a_hop(net):
    p = payload(open_remote(net))
    q = payload(open_remote(net, region='atlantic'))
    n = len(net.conn.mcp)
    body = p['cursor'].split('.')
    forged = '.'.join([body[0], body[1][:-2] + ('AA' if body[1][-2:] != 'AA' else 'BB'), body[2]])
    for bad, msg in ((forged, 'integrity|malformed'), (q['cursor'], 'another subscription'),
                     ('c1.x.y', 'not a cursor of this stream'), (None, 'malformed')):
        with pytest.raises(StreamError, match=msg):
            run(net, 'read', {'stream_id': p['stream_id'], 'cursor': bad})
    # the host's own cursor, unwrapped, is not accepted either
    host_cursor = NS.unwrap(p['cursor'], p['stream_id'], 'alice')
    with pytest.raises(StreamError):
        run(net, 'read', {'stream_id': p['stream_id'], 'cursor': host_cursor})
    assert len(net.conn.mcp) == n                                   # no hop for any of them
    # another home user does not see alice's handle at all
    tok = as_user('bob')
    try:
        with pytest.raises(StreamError, match='unknown or expired'):
            run(net, 'read', {'stream_id': p['stream_id'], 'cursor': p['cursor']})
        assert run(net, 'list', {})['subscriptions'] == []
    finally:
        reset(tok)


def test_identity_isolation_at_the_host(net):
    p = payload(open_remote(net))
    rec = net.a.catalogs.books[NET].kv.get(NS.SUB_KEY + p['stream_id'])
    host_cursor = NS.unwrap(p['cursor'], p['stream_id'], 'alice')
    sub = rec['host_subscription']

    def forward(user, handle=p['stream_id'], sid=sub, tool='sajha_stream_read'):
        return net.a.catalogs.router.call(QN, {'stream_id': sid, 'cursor': host_cursor},
                                          user={'user_id': user, 'authenticated': True, 'roles': ['user']},
                                          net_meta={'continues': {'subscription': sid, 'handle': handle}},
                                          as_tool=tool)
    assert NS._refusal(forward('bob'))['reason'] == 'stream_unknown'           # another user: does not exist
    assert NS._refusal(forward('alice', handle='sn_other'))['reason'] == 'stream_misaddressed'
    assert NS._refusal(forward('alice', tool='sajha_stream_list'))['reason'] == 'stream_misaddressed'
    assert NS._refusal(forward('alice', sid='st_nothere'))['reason'] == 'stream_unknown'
    assert not forward('alice').get('isError')
    # the same account's local subscriptions are another owner: the net-bound one is not listed locally
    from sajha.streams.service import get_service
    tok = as_user('alice')
    try:
        assert get_service().list_mine()['subscriptions'] == []
    finally:
        reset(tok)
    # an administrator's force-close at the host is told to the home, which ends the stream
    net.svc.admin_close(sub, 'maintenance', 'admin')
    r = run(net, 'read', {'stream_id': p['stream_id'], 'cursor': p['cursor']})
    assert r['ended'] and r['end_reason'] == 'closed_at_host'


# ── classified streams ──────────────────────────────────────────────

def test_classified_stream_refused_unless_the_rule_opts_in(net):
    assert net.a.tools_registry.get_tool(PN) is None
    republish(net, [dict(EXACT, classified='redact'), ORDINARY])
    proxy = net.a.tools_registry.get_tool(PN)
    assert proxy.meta['stream']['classified'] == 'redact' and proxy.meta['stream']['watches'] is False
    p = payload(open_remote(net, PN))
    assert {r['data']['place'] for r in p['rows']} == {'[REDACTED:eu-personal]'}
    d = payload(open_remote(net, PN, mode='digest', region='indian'))
    assert 'Chile' not in json.dumps(d) and 'Fiji' not in json.dumps(d)
    # the whole event becomes classified: it cannot be redacted field by field, so the host refuses the open
    net.b.tools_registry.get_tool('people_stream').config['data_classes'] = {'results': 'eu-personal'}
    out = open_remote(net, PN, region='arctic')
    assert out['isError'] and NS._refusal(out)['reason'] == 'residency_result'
    assert 'field by field' in NS._text(out)
    # the host withdraws the opt-in: the stream is no longer offered, and an open is refused before anything runs
    net.export[:] = [EXACT, ORDINARY]
    out = open_remote(net, PN, region='arctic')
    assert out['isError'] and NS._refusal(out)['reason'] == 'export'


def test_digest_only(net):
    republish(net, [dict(EXACT, classified='digest_only', raw_events=True), ORDINARY])
    assert net.a.tools_registry.get_tool(PN).meta['stream']['modes'] == ['digest']
    assert net.a.tools_registry.get_tool(QN).meta['stream']['modes'] == ['state', 'digest', 'events']
    out = open_remote(net, PN, mode='state')
    assert out['isError']
    p = payload(open_remote(net, PN))
    assert p['mode'] == 'digest' and 'digest' in p


# ── who may open ────────────────────────────────────────────────────

def test_test_admin_key_refused_unless_the_dev_switch(net):
    tok = as_user('tester')
    try:
        out = open_remote(net)
        assert out['isError'] and NS._refusal(out)['reason'] == 'access' and 'test admin key' in NS._text(out)
        net.b.catalogs.streams.override = NS.load_settings()
        net.b.catalogs.streams.override.allow_test_admin_key = True
        assert not open_remote(net).get('isError')
    finally:
        reset(tok)


def test_guests_get_a_lower_cap_and_no_watches(net):
    tok = as_user('guest-1')
    try:
        assert not open_remote(net).get('isError')
        out = open_remote(net, region='atlantic')
        assert out['isError'] and 'max_per_guest' in NS._text(out)
        with pytest.raises(StreamError, match='watches'):
            run(net, 'watch', {'tool': QN, 'condition': {'on': 'event', 'match': {'mag': {'min': 6}}}})
    finally:
        reset(tok)
    assert not open_remote(net).get('isError') and not open_remote(net, region='atlantic').get('isError')


def test_home_and_host_limits(net):
    net.a.catalogs.streams.override = NS.load_settings()
    net.a.catalogs.streams.override.max_per_user = 1
    assert not open_remote(net).get('isError')
    out = open_remote(net, region='atlantic')
    assert out['isError'] and 'max_per_user' in NS._text(out)


def test_legacy_hop_refused(net):
    net.a.catalogs.router._legacy_hosts.add((NET, 'cust-na'))
    out = open_remote(net)
    assert out['isError'] and NS._refusal(out)['reason'] == 'unsupported_version'


def test_consume_off_lists_no_remote_streams(net):
    net.a.catalogs.streams.override = NS.load_settings()
    net.a.catalogs.streams.override.consume = False
    net.a.catalogs.sync_registry()
    assert net.a.tools_registry.get_tool(QN) is None
    assert net.a.tools_registry.get_tool('acme-net__cust-na__rates') is not None


# ── the host gone ───────────────────────────────────────────────────

def test_unreachable_is_retryable_and_keeps_the_handle(net):
    p = payload(open_remote(net))
    net.conn.down.add('https://cust-na.test')
    node(net.a).members()                                            # nothing changes membership yet
    with pytest.raises(StreamError):
        run(net, 'read', {'stream_id': p['stream_id'], 'cursor': p['cursor']})
    assert net.a.catalogs.books[NET].kv.get(NS.SUB_KEY + p['stream_id']) is not None
    net.conn.down.discard('https://cust-na.test')
    assert 'rows' in run(net, 'read', {'stream_id': p['stream_id'], 'cursor': p['cursor']})


def test_tool_withdrawn_ends_the_stream_with_a_suggested_start(net):
    p = payload(open_remote(net))
    republish(net, [ORDINARY])
    r = run(net, 'read', {'stream_id': p['stream_id'], 'cursor': p['cursor']})
    assert r['ended'] and r['end_reason'] == 'tool_withdrawn' and r['stop_reason'] == 'ended'
    assert isinstance(r['suggested_start']['time'], int) and r['reopen_with'] == QN
    assert net.a.catalogs.books[NET].kv.get(NS.SUB_KEY + p['stream_id']) is None
    with pytest.raises(StreamError, match='unknown'):
        run(net, 'read', {'stream_id': p['stream_id'], 'cursor': p['cursor']})


def test_host_left_ends_the_stream(net):
    p = payload(open_remote(net))
    node(net.b).leave()
    settle([net.a, net.c], 3)
    r = run(net, 'read', {'stream_id': p['stream_id'], 'cursor': p['cursor']})
    assert r['ended'] and r['end_reason'] == 'host_left'


def test_blocked_host_ends_the_stream(net, monkeypatch):
    p = payload(open_remote(net))
    rules = net.a.catalogs.router.rules
    real = rules.decide
    monkeypatch.setattr(rules, 'decide', lambda rule, s: plugins.Decision(False, 'outbound')
                        if rule == 'block_peer' and s.get('direction') == 'outbound' else real(rule, s))
    r = run(net, 'read', {'stream_id': p['stream_id'], 'cursor': p['cursor']})
    assert r['ended'] and r['end_reason'] == 'blocked'


# ── waiting reads ───────────────────────────────────────────────────

def test_waiting_read_on_the_forwarded_calls_event_stream(net):
    republish(net, [dict(EXACT, raw_events=True), ORDINARY])
    net.a.catalogs.router.default_timeout = 3.0
    net.a.catalogs.router.peer.timeout_seconds = 3.0
    p = payload(open_remote(net, mode='events'))
    box = {}

    def reader():
        tok = as_user('alice')
        try:
            box['r'] = run(net, 'read', {'stream_id': p['stream_id'], 'cursor': p['cursor'], 'wait_ms': 20000})
        except Exception as e:                       # pragma: no cover - reported below
            box['e'] = e
        finally:
            reset(tok)
    t = threading.Thread(target=reader)
    t0 = time.monotonic()
    t.start()
    time.sleep(0.3)
    Feed.items.append({'id': 'w', 'mag': 7.1, 'place': 'Tonga', 't': 9})
    host_source(net).source.poll()
    t.join(10)
    assert 'e' not in box, box.get('e')
    assert [e['data']['id'] for e in box['r']['events']] == ['w'] and time.monotonic() - t0 < 3
    sent = mcp_calls(net)[-1]
    assert sent['params']['arguments']['wait_ms'] == 1000          # clamped below the hop's deadline (3 s - 2 s)
    assert sent['params']['_meta'][EXTENSION_ID].get('stream') == 1  # on the call's signed event stream


def test_host_caps_waiting_reads_per_instance(net):
    republish(net, [dict(EXACT, raw_events=True), ORDINARY])
    net.b.catalogs.streams.override = NS.load_settings()
    net.b.catalogs.streams.override.max_waiting_reads_per_instance = 0
    p = payload(open_remote(net, mode='events'))
    t0 = time.monotonic()
    r = run(net, 'read', {'stream_id': p['stream_id'], 'cursor': p['cursor'], 'wait_ms': 3000})
    assert r['events'] == [] and time.monotonic() - t0 < 2


# ── watches ─────────────────────────────────────────────────────────

def test_watch_armed_at_the_host_and_followed_by_the_home(net):
    w = run(net, 'watch', {'tool': QN, 'arguments': {'region': 'pacific'}, 'label': 'big ones',
                           'condition': {'on': 'event', 'match': {'mag': {'min': 6}}}})
    assert w['watch_id'].startswith('wn_') and w['origin']['instance'] == 'cust-na'
    rec = net.a.catalogs.books[NET].kv.get(NS.WATCH_KEY + w['watch_id'])
    from sajha.streams.watches import K as WK
    host_w = net.store.get(WK(rec['host_watch']))
    assert host_w['owner'] == f'{NET}/risk-eu/alice' and host_w['net']['peer'] == 'risk-eu'
    assert net.a.catalogs.streams.follow_once() == 0
    Feed.items.append({'id': 'q', 'mag': 6.8, 'place': 'Peru', 't': 5})
    net.svc.ensure_source(next(iter(net.svc.active_topics().values())))
    host_source(net).source.poll()
    assert host_w is not None and net.store.get(WK(rec['host_watch']))['fires'] == 1
    assert net.a.catalogs.streams.follow_once() == 1
    got = run(net, 'watch', {'action': 'get', 'watch_id': w['watch_id']})
    assert got['fires'] == 1 and got['recent_fires'][0]['host'] == 'cust-na'
    assert got['recent_fires'][0]['hit']['event']['id'] == 'q'
    assert net.a.catalogs.streams.follow_once() == 0                 # nothing new
    listed = run(net, 'watch', {'action': 'list'})
    assert [x['id'] for x in listed['watches']] == [w['watch_id']]
    run(net, 'watch', {'action': 'delete', 'watch_id': w['watch_id']})
    assert net.store.get(WK(rec['host_watch'])) is None


def test_no_workflow_hand_off_at_the_host_by_default(net):
    user = {'user_id': 'alice', 'authenticated': True, 'roles': ['user']}
    out = net.a.catalogs.router.call(QN, {'action': 'create', 'tool': 'quakes_stream', 'workflow': {'name': 'x'},
                                          'condition': {'on': 'event', 'match': {'mag': {'min': 6}}}},
                                     user=user, net_meta={'continues': {'watch': 'new'}}, as_tool='sajha_stream_watch')
    assert out['isError'] and NS._refusal(out)['reason'] == 'policy' and 'home hands off' in NS._text(out)


def test_watches_off_at_the_host(net):
    net.b.catalogs.streams.override = NS.load_settings()
    net.b.catalogs.streams.override.watches = False
    republish(net, [EXACT, ORDINARY])
    with pytest.raises(StreamError, match='does not offer watches'):
        run(net, 'watch', {'tool': QN, 'condition': {'on': 'event', 'match': {'mag': {'min': 6}}}})


# ── audit ───────────────────────────────────────────────────────────

def test_audit_on_both_sides_is_linked(net):
    p = payload(open_remote(net))
    run(net, 'read', {'stream_id': p['stream_id'], 'cursor': p['cursor']})
    run(net, 'close', {'stream_id': p['stream_id']})
    home = [x for x in net.audits if x['side'] == 'home']
    host = [x for x in net.audits if x['side'] == 'host']
    assert [x['action'] for x in home] == ['open', 'read', 'close']
    assert [x['action'] for x in host] == ['open', 'read', 'close']
    for h, s in zip(home, host):
        assert h['home_handle'] == s['home_handle'] == p['stream_id']
        assert h['subscription'] == s['subscription']
        assert h['transcript'] == s['transcript']
    assert home[0]['trace_id'] and home[0]['trace_id'] == host[0]['trace_id']
    assert host[0]['_actor'] == f'{NET}/risk-eu/alice' and home[0]['_actor'] == 'alice'
