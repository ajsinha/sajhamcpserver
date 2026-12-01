# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
Streaming tools (docs/architecture/Streaming Tools.md): the service, cursors, modes, gaps, limits,
the registry gate, feature switches and pluggable source kinds. Runs on the memory state backend
and on fakeredis; tests/test_stream_log.py covers the log operations on every backend.
"""

import json
import time
import uuid

import pytest

from sajha.core.state.memory import MemoryStateStore
from sajha.observability.caller import Caller, reset, set_caller
from sajha.streams import cursor as cursors
from sajha.streams import gate, settings, topics
from sajha.streams.service import StreamError, StreamService
from sajha.streams.sources import register_source_kind, unregister_source_kind
from sajha.streams.sources.base import StreamSource
from sajha.streams.tool import SharedStreamTool, StreamingTool
from sajha.tools.base_mcp_tool import BaseMCPTool


# ── fixtures ──────────────────────────────────────────────────────────

class FeedTool(BaseMCPTool):
    """A request/response tool the poll source wraps: returns whatever ``items`` holds."""
    items: list = []

    def get_input_schema(self):
        return {'type': 'object', 'properties': {'region': {'type': 'string'}}}

    def get_output_schema(self):
        return {}

    def execute(self, arguments):
        return {'items': list(type(self).items), 'region': arguments.get('region')}


class FakeRegistry:
    def __init__(self, *tools):
        self.tools = {t.name: t for t in tools}

    def get_tool(self, name):
        return self.tools.get(name)


def stream_config(name='quakes_stream', **over):
    cfg = {
        'name': name, 'implementation': 'sajha.streams.tool.StreamingTool',
        'description': 'test feed', 'annotations': {'readOnlyHint': True},
        'inputSchema': {'type': 'object', 'properties': {'region': {'type': 'string'}}},
        'stream': {'source': {'type': 'poll', 'tool': 'feed', 'interval_seconds': 3600, 'items': '$.items',
                              'id': '$.id', 'time': '$.t'},
                   'key': ['region'], 'key_field': '$.id', 'modes': ['state', 'digest', 'events'],
                   'retention': {'max_events': 50, 'max_age_seconds': 3600},
                   'read': {'max_events': 5, 'max_bytes': 4096, 'max_event_bytes': 1024, 'max_wait_ms': 2000},
                   'digest': {'fields': {'$.mag': ['count', 'max', 'mean'], '$.place': ['top:2']}}},
    }
    cfg['stream'].update(over.pop('stream', {}))
    cfg.update(over)
    return cfg


def shared(role):
    return SharedStreamTool({'name': f'sajha_stream_{role}', 'stream': {'shared': role},
                             'inputSchema': {'type': 'object', 'properties': {}}})


@pytest.fixture(params=['memory', 'fakeredis', 'database', 'database_pg'])
def env(request, monkeypatch, tmp_path):
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'true')
    monkeypatch.setenv('SAJHA_STREAMS_TOPICS_DEFAULT_ENABLED', 'true')
    monkeypatch.setenv('SAJHA_STREAMS_SOURCES_POLL_MIN_INTERVAL_SECONDS', '1')
    monkeypatch.setenv('SAJHA_STREAMS_CURSOR_SECRET', 'test-secret')
    settings.reset_for_tests()
    topics.reset_for_tests()
    monkeypatch.setattr(settings, 'overrides', lambda: {})
    cursors.reset_secret_cache()
    if request.param == 'memory':
        store = MemoryStateStore(f't{uuid.uuid4().hex[:6]}:')
    else:
        from tests.test_state_store import _make
        store = _make(request.param, str(tmp_path))     # database: SQLite in tmp_path (L62)
    from sajha.core import state as state_mod
    state_mod.set_state_store(store)
    FeedTool.items = [{'id': 'a', 'mag': 4.6, 'place': 'Chile', 't': 1}, {'id': 'b', 'mag': 5.2, 'place': 'Fiji', 't': 2}]
    feed = FeedTool({'name': 'feed'})
    tool = StreamingTool(stream_config())
    reg = FakeRegistry(feed, tool)
    svc = StreamService(registry=reg, store=store, worker_id='w1')
    from sajha.streams import service as service_mod
    monkeypatch.setattr(service_mod, '_service', svc)
    token = set_caller(Caller('alice', access=lambda n: True))
    yield svc, tool, store
    reset(token)
    svc.shutdown()
    state_mod.set_state_store(None)
    cursors.reset_secret_cache()
    if request.param.startswith('database'):
        store.delete_prefix('')
        store.close()


# ── open / read / close ───────────────────────────────────────────────

def test_open_returns_handle_cursor_and_first_state(env):
    svc, tool, store = env
    res = tool.execute({'region': 'pacific'})
    assert res['stream_id'].startswith('st_') and res['cursor'].startswith('c1.')
    assert res['mode'] == 'state'                        # keyed stream: state by default
    assert {r['key'] for r in res['rows']} == {'a', 'b'}
    assert res['stop_reason'] == 'caught_up' and res['lag'] == 0


def test_events_mode_reads_new_events_with_cursor(env):
    svc, tool, store = env
    res = tool.execute({'region': 'pacific', 'mode': 'events'})
    assert res['events'] == [] and res['stop_reason'] == 'caught_up'     # start: now
    FeedTool.items.append({'id': 'c', 'mag': 6.1, 'place': 'Japan', 't': 3})
    run = next(iter(svc._running.values()))
    run.source.poll()
    nxt = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
    assert [e['data']['id'] for e in nxt['events']] == ['c']
    again = svc.read({'stream_id': res['stream_id'], 'cursor': nxt['cursor']})
    assert again['events'] == [] and again['stop_reason'] == 'caught_up'
    # the same cursor read twice gives the same events (at-least-once, client-held position)
    replay = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
    assert [e['data']['id'] for e in replay['events']] == ['c']


def test_start_earliest_and_max_events_and_byte_budget(env):
    svc, tool, store = env
    FeedTool.items = [{'id': str(i), 'mag': i, 'place': 'x' * 300, 't': i} for i in range(12)]
    res = tool.execute({'region': 'r', 'mode': 'events', 'start': 'earliest'})
    assert len(res['events']) == 5 and res['stop_reason'] in ('max_events', 'max_bytes')
    seen = [e['data']['id'] for e in res['events']]
    cur = res['cursor']
    while True:
        r = svc.read({'stream_id': res['stream_id'], 'cursor': cur})
        seen += [e['data']['id'] for e in r['events']]
        cur = r['cursor']
        assert len(json.dumps(r)) < 4096 + 1024
        if r['stop_reason'] == 'caught_up':
            break
    assert seen == [str(i) for i in range(12)]


def test_digest_mode(env):
    svc, tool, store = env
    res = tool.execute({'region': 'r', 'mode': 'digest'})
    d = res['digest']
    assert d['count'] == 2 and d['fields']['$.mag']['max'] == 5.2
    assert d['fields']['$.place']['top'][0]['count'] == 1


def test_state_filter_order_and_max_rows(env):
    svc, tool, store = env
    FeedTool.items = [{'id': str(i), 'mag': i, 'place': 'p', 't': i} for i in range(10)]
    res = tool.execute({'region': 'r', 'filter': {'mag': {'min': 5}}, 'order_by': '-mag', 'max_rows': 3})
    assert [r['data']['mag'] for r in res['rows']] == [9, 8, 7]
    assert res['stop_reason'] == 'max_rows' and res['total_keys'] == 5


def test_gap_when_cursor_older_than_retention(env):
    svc, tool, store = env
    res = tool.execute({'region': 'r', 'mode': 'events', 'start': 'earliest', 'max_events': 1})
    run = next(iter(svc._running.values()))
    FeedTool.items = [{'id': f'n{i}', 'mag': 1, 'place': 'p', 't': i} for i in range(80)]   # retention 50
    run.source.poll()
    r = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
    assert r['gap']['reason'] == 'retention' and r['gap']['from'] <= r['gap']['to']


def test_cursor_tamper_foreign_and_expired(env, monkeypatch):
    svc, tool, store = env
    res = tool.execute({'region': 'r', 'mode': 'events'})
    body = res['cursor'].split('.')
    forged = '.'.join([body[0], body[1][:-2] + 'AA', body[2]])
    with pytest.raises(StreamError, match='integrity|malformed'):
        svc.read({'stream_id': res['stream_id'], 'cursor': forged})
    other = cursors.sign(sub='st_other', topic='x', owner='alice', seq=0)
    with pytest.raises(StreamError, match='another subscription'):
        svc.read({'stream_id': res['stream_id'], 'cursor': other})
    token = set_caller(Caller('mallory', access=lambda n: True))
    try:
        with pytest.raises(StreamError, match='unknown or expired'):
            svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
    finally:
        reset(token)
    monkeypatch.setenv('SAJHA_STREAMS_TTL_CURSOR_MAX_AGE_SECONDS', '1')
    old = cursors.sign(sub=res['stream_id'], topic='x', owner='alice', seq=0)
    monkeypatch.setattr(cursors.time, 'time', lambda: time.monotonic() + 10 ** 10)
    with pytest.raises(StreamError, match='expired'):
        svc.read({'stream_id': res['stream_id'], 'cursor': old})


def test_close_audits_totals_and_forgets(env):
    svc, tool, store = env
    res = tool.execute({'region': 'r'})
    out = svc.close({'stream_id': res['stream_id']})
    assert out['closed'] and out['totals']['reads'] == 1 and out['totals']['transcript_digest']
    with pytest.raises(StreamError):
        svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})


def test_admin_force_close_tells_owner(env):
    svc, tool, store = env
    res = tool.execute({'region': 'r'})
    assert svc.admin_close(res['stream_id'], 'maintenance', 'admin')
    with pytest.raises(StreamError, match='maintenance'):
        svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})


def test_revoked_access_closes_at_next_read(env):
    svc, tool, store = env
    res = tool.execute({'region': 'r'})
    token = set_caller(Caller('alice', access=lambda n: n != tool.name))
    try:
        with pytest.raises(StreamError, match='closed'):
            svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
    finally:
        reset(token)


def test_cannot_open_a_stream_over_a_tool_the_caller_may_not_call(env):
    svc, tool, store = env
    token = set_caller(Caller('bob', access=lambda n: n != 'feed'))
    try:
        with pytest.raises(StreamError, match='may not call feed'):
            tool.execute({'region': 'r'})
    finally:
        reset(token)


def test_per_user_limit(env, monkeypatch):
    svc, tool, store = env
    monkeypatch.setenv('SAJHA_STREAMS_LIMITS_MAX_SUBSCRIPTIONS_PER_USER', '2')
    tool.execute({'region': 'a'})
    tool.execute({'region': 'b'})
    with pytest.raises(StreamError, match='max_subscriptions_per_user'):
        tool.execute({'region': 'c'})


def test_disabled_mode_is_refused(env, monkeypatch):
    svc, tool, store = env
    monkeypatch.setenv('SAJHA_STREAMS_MODES_EVENTS', 'false')
    with pytest.raises(StreamError, match="mode 'events' is not available"):
        tool.execute({'region': 'r', 'mode': 'events'})


def test_topic_not_enabled(env, monkeypatch):
    svc, tool, store = env
    monkeypatch.setenv('SAJHA_STREAMS_TOPICS_DEFAULT_ENABLED', 'false')
    with pytest.raises(StreamError, match='not enabled'):
        tool.execute({'region': 'r'})


def test_long_poll_wakes_on_event(env):
    import threading
    svc, tool, store = env
    res = tool.execute({'region': 'r', 'mode': 'events'})
    run = next(iter(svc._running.values()))

    def later():
        time.sleep(0.3)
        FeedTool.items.append({'id': 'late', 'mag': 1, 'place': 'p', 't': 9})
        run.source.poll()
    threading.Thread(target=later).start()
    t0 = time.time()
    r = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor'], 'wait_ms': 2000})
    assert [e['data']['id'] for e in r['events']] == ['late'] and time.time() - t0 < 1.9
    t0 = time.time()
    r2 = svc.read({'stream_id': res['stream_id'], 'cursor': r['cursor'], 'wait_ms': 300})
    assert r2['events'] == [] and r2['stop_reason'] == 'wait_elapsed' and time.time() - t0 >= 0.25


def test_shared_tools_read_list_close_describe(env):
    svc, tool, store = env
    res = tool.execute({'region': 'r'})
    assert shared('list').execute({})['count'] == 1
    assert shared('read').execute({'stream_id': res['stream_id'], 'cursor': res['cursor']})['cursor']
    d = shared('describe').execute({'tool': tool.name})
    assert d['default_mode'] == 'state' and d['modes'] == ['state', 'digest', 'events']
    assert shared('close').execute({'stream_id': res['stream_id']})['closed']


def test_event_payload_clipped_with_marker(env):
    svc, tool, store = env
    FeedTool.items = [{'id': 'big', 'mag': 1, 'place': 'x' * 5000, 't': 1}]
    res = tool.execute({'region': 'r', 'mode': 'events', 'start': 'earliest'})
    data = res['events'][0]['data']
    assert data['_truncated'] and data['original_bytes'] > 5000


def test_source_lease_one_worker_and_takeover(env):
    svc, tool, store = env
    res = tool.execute({'region': 'r'})
    name = next(iter(svc._running))
    from sajha.streams.service import K
    assert store.lease_holder(K.src(name)) == 'w1'
    other = StreamService(registry=svc.registry, store=store, worker_id='w2')
    from sajha.streams.service import Topic
    t = svc._topic_record(name)
    assert other.ensure_source(t) is False                  # w1 holds it
    svc._stop_source(name, release=True)                    # w1 goes away
    assert other.ensure_source(t) is True
    assert store.lease_holder(K.src(name)) == 'w2'
    # the new holder resumed from the stored position: nothing re-emitted
    first, last = store.log_bounds(K.log(name))
    next(iter(other._running.values())).source.poll()
    assert store.log_bounds(K.log(name))[1] == last
    other.shutdown()


def test_cursor_resumes_on_another_worker(env):
    svc, tool, store = env
    res = tool.execute({'region': 'r', 'mode': 'events', 'start': 'earliest', 'max_events': 1})
    other = StreamService(registry=svc.registry, store=store, worker_id='w2')
    r = other.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
    assert [e['data']['id'] for e in r['events']] == ['b']
    other.shutdown()


# ── gate, switches, pluggability ─────────────────────────────────────

def test_gate_states(monkeypatch):
    from sajha.core import state as state_mod
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'false')
    assert gate.status()['state'] == 'off'
    assert gate.refusal({'stream': {'shared': 'list_sources'}}) == 'streams.enabled is false'
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'true')
    import tempfile
    from sajha.core.state import database as dbmod
    from sajha.core.state.database import DatabaseStateStore
    with tempfile.TemporaryDirectory() as tmp:
        db = DatabaseStateStore(url=f'sqlite:///{tmp}/s.db')     # the database backend has a log (L62)
        state_mod.set_state_store(db)
        monkeypatch.setenv('SAJHA_STREAMS_CURSOR_SECRET', 'test-secret')
        try:
            st = gate.status()
            assert st['state'] == 'on' and st['backend'] == 'database' and st['per_process'] is False
            monkeypatch.setenv('SAJHA_STREAMS_CURSOR_SECRET', '')
            assert gate.status()['notice'] == gate.NOTICE_SECRET            # shared: needs the secret
        finally:
            state_mod.set_state_store(None)
            db.close()
        # a database whose schema predates the log tables (PostgreSQL before the operator applies them)
        monkeypatch.setattr(dbmod, 'log_tables_missing', lambda engine: ['sajha_state_logs'])
        db = DatabaseStateStore(url=f'sqlite:///{tmp}/s2.db')
        state_mod.set_state_store(db)
        try:
            st = gate.status()
            assert st['state'] == 'unavailable' and st['notice'] == gate.NOTICE_BACKEND
            assert 'sajha_state_logs' in st['reason']
            assert gate.refusal({'stream': {'shared': 'describe'}}) is None         # discovery stays
            assert gate.refusal({'stream': {'shared': 'read'}})
            assert gate.refusal(stream_config())
            tool = SharedStreamTool({'name': 'sajha_stream_list_sources', 'stream': {'shared': 'list_sources'}})
            out = tool.execute({})
            assert out['available'] is False and 'state.backend' in out['reason']
        finally:
            state_mod.set_state_store(None)
            db.close()


def test_gate_redis_needs_cursor_secret(monkeypatch):
    from sajha.core import state as state_mod
    from tests.test_state_store import _make
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'true')
    monkeypatch.setenv('SAJHA_STREAMS_CURSOR_SECRET', '')
    store = _make('fakeredis', None)
    state_mod.set_state_store(store)
    try:
        assert gate.status()['notice'] == gate.NOTICE_SECRET
    finally:
        state_mod.set_state_store(None)


def test_feature_switches_gate_tools(monkeypatch):
    from sajha.core import state as state_mod
    state_mod.set_state_store(MemoryStateStore())
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'true')
    monkeypatch.setattr(settings, 'overrides', lambda: {})
    try:
        assert gate.refusal(stream_config()) is None
        monkeypatch.setenv('SAJHA_STREAMS_SOURCES_POLL_ENABLED', 'false')
        assert 'sources.poll' in gate.refusal(stream_config())
        assert gate.refusal({'stream': {'shared': 'watch'}}) is None
        monkeypatch.setenv('SAJHA_STREAMS_WATCHES_ENABLED', 'false')
        assert 'watches' in gate.refusal({'stream': {'shared': 'watch'}})
        assert 'sql' in gate.refusal({'stream': {'shared': 'sql'}})       # off by default
    finally:
        state_mod.set_state_store(None)


def test_runtime_override_only_tightens(monkeypatch):
    monkeypatch.setenv('SAJHA_STREAMS_LIMITS_MAX_EVENTS_PER_READ', '100')
    assert settings.check_override('limits.max_events_per_read', 50) == 50
    with pytest.raises(ValueError, match='only be lowered'):
        settings.check_override('limits.max_events_per_read', 500)
    with pytest.raises(ValueError, match='off in configuration'):
        settings.check_override('sql.enabled', True)
    assert settings.check_override('modes.events', False) is False
    with pytest.raises(ValueError, match='restart'):
        settings.check_override('enabled', False)
    with pytest.raises(ValueError, match='only be raised'):
        settings.check_override('sources.poll.min_interval_seconds', 1)
    monkeypatch.setattr(settings, 'overrides', lambda: {'limits.max_events_per_read': 30, 'modes.events': False})
    assert settings.get('limits.max_events_per_read') == 30
    assert settings.get('modes.events') is False


def test_streaming_tool_lint():
    bad = stream_config(annotations={})
    with pytest.raises(ValueError, match='readOnlyHint'):
        StreamingTool(bad)
    bad = stream_config(cache_ttl=60)
    with pytest.raises(ValueError, match='cache_ttl'):
        StreamingTool(bad)
    bad = stream_config()
    bad['stream'].pop('retention')
    with pytest.raises(ValueError, match='retention'):
        StreamingTool(bad)
    with pytest.raises(ValueError, match='unknown stream source kind'):
        StreamingTool(stream_config(stream={'source': {'type': 'nope'}}))


class CounterSource(StreamSource):
    kind = 'counter'

    def prime(self):
        self.emit([{'id': str(i), 'data': {'n': i}} for i in range(3)])


def test_plugin_source_kind_needs_no_core_change(env):
    svc, tool, store = env
    register_source_kind('counter', CounterSource)
    try:
        t = StreamingTool(stream_config('counter_stream', stream={'source': {'type': 'counter'}, 'key': [],
                                                                    'key_field': None, 'modes': ['events']}))
        svc.registry.tools[t.name] = t
        res = t.execute({'mode': 'events', 'start': 'earliest'})
        assert [e['data']['n'] for e in res['events']] == [0, 1, 2]
    finally:
        unregister_source_kind('counter')


def test_source_by_dotted_implementation(env):
    svc, tool, store = env
    t = StreamingTool(stream_config('dotted_stream', stream={
        'source': {'implementation': 'tests.test_streams.CounterSource'}, 'key': [], 'key_field': None,
        'modes': ['events']}))
    svc.registry.tools[t.name] = t
    res = t.execute({'mode': 'events', 'start': 'earliest'})
    assert len(res['events']) == 3


# ── watches ───────────────────────────────────────────────────────────

def _watches(svc):
    from sajha.streams.watches import WatchService
    return WatchService(svc)


def test_watch_event_condition_fires_once_and_is_audited(env):
    svc, tool, store = env
    ws = _watches(svc)
    out = ws.tool_call({'tool': tool.name, 'arguments': {'region': 'r'},
                        'condition': {'on': 'event', 'match': {'mag': {'min': 7}}}})
    wid = out['watch_id']
    assert out['state'] == 'armed'
    assert any(t.name.startswith(tool.name) for t in svc.active_topics().values())   # keeps the topic alive
    run = next(iter(svc._running.values()))
    FeedTool.items.append({'id': 'big', 'mag': 7.4, 'place': 'Peru', 't': 5})
    run.source.poll()
    got = ws.tool_call({'action': 'get', 'watch_id': wid})
    assert got['state'] == 'fired' and got['fires'] == 1
    assert got['recent_fires'][0]['hit']['event']['id'] == 'big'
    FeedTool.items.append({'id': 'big2', 'mag': 8.0, 'place': 'Peru', 't': 6})
    run.source.poll()
    assert ws.tool_call({'action': 'get', 'watch_id': wid})['fires'] == 1             # max_fires 1


def test_watch_digest_condition(env):
    svc, tool, store = env
    ws = _watches(svc)
    out = ws.tool_call({'tool': tool.name, 'arguments': {'region': 'r'},
                        'condition': {'on': 'digest', 'field': '$.mag', 'aggregate': 'count',
                                      'window_seconds': 60, 'match': {'value': {'min': 4}}}})
    run = next(iter(svc._running.values()))
    FeedTool.items.append({'id': 'x1', 'mag': 1, 'place': 'p', 't': 1})
    run.source.poll()
    assert ws.tool_call({'action': 'get', 'watch_id': out['watch_id']})['fires'] == 0   # 3 events in window
    FeedTool.items.append({'id': 'x2', 'mag': 1, 'place': 'p', 't': 1})
    run.source.poll()
    assert ws.tool_call({'action': 'get', 'watch_id': out['watch_id']})['fires'] == 1


def test_watch_rules(env, monkeypatch):
    svc, tool, store = env
    ws = _watches(svc)
    base = {'tool': tool.name, 'arguments': {'region': 'r'}, 'condition': {'on': 'event', 'match': {'mag': {'min': 9}}}}
    with pytest.raises(StreamError, match='cooldown'):
        ws.tool_call(dict(base, max_fires=3, cooldown_seconds=1))
    with pytest.raises(StreamError, match='workflow_handoff'):
        ws.tool_call(dict(base, workflow={'name': 'wf'}))
    with pytest.raises(StreamError, match='condition.match'):
        ws.tool_call(dict(base, condition={'on': 'event'}))
    w = ws.tool_call(base)['watch_id']
    assert ws.tool_call({'action': 'pause', 'watch_id': w})['done']
    assert ws.tool_call({'action': 'get', 'watch_id': w})['state'] == 'paused'
    ws.tool_call({'action': 'resume', 'watch_id': w})
    token = set_caller(Caller('mallory', access=lambda n: True))
    try:
        with pytest.raises(StreamError, match='unknown watch_id'):
            ws.tool_call({'action': 'get', 'watch_id': w})
    finally:
        reset(token)
    ws.tool_call({'action': 'delete', 'watch_id': w})
    assert ws.tool_call({'action': 'list'})['watches'] == []
    monkeypatch.setenv('SAJHA_STREAMS_WATCHES_MAX_PER_USER', '1')
    ws.tool_call(base)
    with pytest.raises(StreamError, match='max_per_user'):
        ws.tool_call(base)


# ── not across SAJHA Net (yet) ────────────────────────────────────────

def test_stream_tools_are_not_offered_into_a_net(env):
    from sajha.net.integration.catalogs import _is_stream_tool
    svc, tool, store = env
    assert _is_stream_tool(tool) and _is_stream_tool(shared('read'))
    assert not _is_stream_tool(FeedTool({'name': 'feed'}))


def test_calls_forwarded_from_a_net_are_refused(env):
    from sajha.policy.context import using_source
    svc, tool, store = env
    with using_source('sajhanet', override=True):
        with pytest.raises(StreamError, match='SAJHA Net'):
            tool.execute({'region': 'r'})
        with pytest.raises(StreamError, match='SAJHA Net'):
            svc.list_mine()


def test_poll_source_refuses_a_proxied_tool(env, monkeypatch):
    svc, tool, store = env
    from sajha.streams.sources import poll
    monkeypatch.setattr(poll, '_remote', lambda t: True)
    run = next(iter(svc._running.values()), None)
    if run is None:
        tool.execute({'region': 'r'})
        run = next(iter(svc._running.values()))
    run.source.poll()
    assert 'tool of another server' in run.source.last_error


def test_replay_store_keeps_no_event_payloads(env):
    from sajha.core.tool_health import get_replay_store
    svc, tool, store = env
    res = tool.execute_with_tracking({'region': 'r', 'mode': 'events', 'start': 'earliest'})
    entry = get_replay_store().get_history(tool.name)[0]
    text = str(entry)
    assert 'Chile' not in text and 'Fiji' not in text
    assert 'payload not kept' in text
    r = shared('read')
    svc.registry.tools[r.name] = r
    r.execute_with_tracking({'stream_id': res['stream_id'], 'cursor': res['cursor']})
    assert 'Chile' not in str(get_replay_store().get_history(r.name))


# ── the policy stream obligation ──────────────────────────────────────

def test_stream_obligation_parse_and_merge():
    from sajha.policy.errors import PolicyError  # noqa: F401
    from sajha.policy.model import PolicyParseError, StreamObligation
    a = StreamObligation.parse({'max_lifetime': '1h', 'max_events_per_read': 50, 'modes': ['digest', 'state']}, 'r')
    b = StreamObligation.parse({'max_events_per_read': 20, 'min_window_seconds': 60, 'modes': ['digest', 'events'],
                                'max_subscriptions': 2}, 'r')
    m = a.merge(b).to_dict()
    assert m == {'max_lifetime': 3600.0, 'max_events_per_read': 20, 'min_window_seconds': 60, 'modes': ['digest'],
                 'max_subscriptions': 2}
    for bad in ({'modes': ['raw']}, {'max_events_per_read': 0}, {'nope': 1}, {}):
        with pytest.raises(PolicyParseError):
            StreamObligation.parse(bad, 'r')


@pytest.fixture
def policy_engine():
    import textwrap
    from sajha.policy.engine import PolicyEngine, set_engine
    from sajha.policy.loader import PolicySet
    from sajha.policy.model import parse_text

    def use(doc):
        ps = PolicySet()
        ps.set_policies([parse_text(textwrap.dedent(doc), 'p0', 'p0.yaml')])
        set_engine(PolicyEngine(ps))
    yield use
    set_engine(None)


def test_policy_stream_obligation_is_enforced(env, policy_engine):
    svc, tool, store = env
    policy_engine(f"""
        rules:
          - id: streams-small
            match: {{tools: [{tool.name}]}}
            stream: {{modes: [digest, events], max_events_per_read: 2, max_subscriptions: 1, max_lifetime: 10m,
                      min_window_seconds: 30}}
    """)
    with pytest.raises(StreamError, match="mode 'state' is not available"):
        tool.execute({'region': 'r', 'mode': 'state'})
    res = tool.execute({'region': 'r'})                       # keyed stream: falls back to an allowed mode
    assert res['mode'] == 'digest'
    sub = store.get(f'stream:sub:{res["stream_id"]}')
    assert sub['expires_max'] - sub['created'] <= 600 + 1
    with pytest.raises(StreamError, match='1 open stream'):
        tool.execute({'region': 'other'})
    r = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor'], 'mode': 'events'})
    assert len(r['events']) <= 2
    with pytest.raises(StreamError, match='at least 30 seconds'):
        svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor'], 'mode': 'digest', 'window_seconds': 5})


def test_stream_metrics_and_lag_notice(env, monkeypatch):
    from sajha.streams import metrics as M
    svc, tool, store = env
    before = M.EVENTS.value((tool.name,))
    res = tool.execute({'region': 'r', 'mode': 'events', 'start': 'earliest', 'max_events': 1})
    assert M.EVENTS.value((tool.name,)) >= before + 2
    assert M.READS.value((tool.name, 'events', 'max_events')) >= 1
    raised = []
    from sajha import notices
    monkeypatch.setattr(notices, 'raise_notice', lambda nid, **kw: raised.append(nid))
    monkeypatch.setattr(notices, 'clear_notice', lambda nid, **kw: None)
    run = next(iter(svc._running.values()))
    FeedTool.items = [{'id': f'z{i}', 'mag': 1, 'place': 'p', 't': i} for i in range(45)]    # retention 50
    run.source.poll()
    svc._gauges_and_lag(svc.active_topics())
    assert any(n.startswith('streams.lag:') for n in raised)
    assert M.SUBSCRIPTIONS.samples()[0][2] >= 1


def test_conflation_keeps_the_latest_per_key_per_interval(env, monkeypatch):
    from sajha.streams import service as service_mod
    svc, tool, store = env
    t = StreamingTool(stream_config('ticks_stream', stream={
        'source': {'implementation': 'tests.test_streams.CounterSource'}, 'key': [], 'key_field': None,
        'modes': ['events'],
        'conflate': {'key': '$.sym', 'interval_ms': 1000}}))
    with pytest.raises(ValueError, match='conflate'):
        StreamingTool(stream_config('bad', stream={'conflate': {'key': '$.sym'}}))
    svc.registry.tools[t.name] = t
    clock = [1000.0]
    monkeypatch.setattr(service_mod, '_now', lambda: clock[0])
    topic = service_mod.Topic('ticks_stream', 'ticks_stream', 'ticks_stream', {})
    svc.emit(topic, [{'data': {'sym': 'A', 'px': 1}}])                  # first in the interval: at once
    svc.emit(topic, [{'data': {'sym': 'A', 'px': 2}}, {'data': {'sym': 'A', 'px': 3}},
                     {'data': {'sym': 'B', 'px': 9}}, {'data': {'nosym': True}}])
    got = [e['data'] for _, _, e in store.log_read('stream:log:ticks_stream', 0, 50)]
    assert got == [{'sym': 'A', 'px': 1}, {'sym': 'B', 'px': 9}, {'nosym': True}]
    svc.flush_conflated(topic)                                           # interval not over: nothing
    assert len(store.log_read('stream:log:ticks_stream', 0, 50)) == 3
    clock[0] += 1.5
    svc.flush_conflated(topic)
    got = [e['data'] for _, _, e in store.log_read('stream:log:ticks_stream', 0, 50)]
    assert got[-1] == {'sym': 'A', 'px': 3}                              # the latest of the interval


# ── SQL over a window ─────────────────────────────────────────────────

def test_stream_sql_queries_the_window_and_refuses_everything_else(env, monkeypatch):
    svc, tool, store = env
    monkeypatch.setenv('SAJHA_STREAMS_SQL_ENABLED', 'true')
    FeedTool.items = [{'id': str(i), 'mag': float(i), 'place': 'Fiji' if i % 2 else 'Chile', 't': i}
                      for i in range(10)]
    res = tool.execute({'region': 'r', 'mode': 'events'})
    out = svc.sql({'stream_id': res['stream_id'],
                   'sql': 'SELECT place, count(*) AS n, max(mag) AS top FROM events GROUP BY place ORDER BY place'})
    assert out['rows'] == [{'place': 'Chile', 'n': 5, 'top': 8.0}, {'place': 'Fiji', 'n': 5, 'top': 9.0}]
    assert out['fields']['mag'] == 'DOUBLE' and out['window']['events'] == 10
    st = svc.sql({'stream_id': res['stream_id'], 'sql': 'SELECT count(*) AS keys FROM state'})
    assert st['rows'] == [{'keys': 10}]
    capped = svc.sql({'stream_id': res['stream_id'], 'sql': 'SELECT seq FROM events', 'max_rows': 3})
    assert capped['row_count'] == 3 and capped['stop_reason'] == 'max_rows'
    for bad in ('DELETE FROM events', "SELECT * FROM read_csv('/etc/passwd')", 'SELECT 1; SELECT 2',
                'SELECT * FROM other_table', "COPY events TO '/tmp/x.csv'", 'CREATE TABLE t AS SELECT 1'):
        with pytest.raises(StreamError):
            svc.sql({'stream_id': res['stream_id'], 'sql': bad})
    token = set_caller(Caller('mallory', access=lambda n: True))
    try:
        with pytest.raises(StreamError, match='unknown or expired'):
            svc.sql({'stream_id': res['stream_id'], 'sql': 'SELECT 1'})
    finally:
        reset(token)


def test_stream_sql_is_off_by_default(env):
    svc, tool, store = env
    res = tool.execute({'region': 'r'})
    with pytest.raises(StreamError, match='sql.enabled'):
        svc.sql({'stream_id': res['stream_id'], 'sql': 'SELECT 1'})


# ── the federated source ─────────────────────────────────────────────

class FakeFederation:
    def __init__(self):
        self.text = '{"price": 1}'
        self.watched, self.released = [], []

    def subscribe_problem(self, uri):
        return None

    def watch(self, holder, uri):
        self.watched.append((holder, uri))

    def release(self, holder):
        self.released.append(holder)

    def read_resource(self, uri):
        return {'contents': [{'uri': uri, 'mimeType': 'application/json', 'text': self.text}]}


def test_federated_source_appends_on_change_only(env, monkeypatch):
    svc, tool, store = env
    from sajha.streams.sources import federated
    fake = FakeFederation()
    monkeypatch.setattr(federated, '_manager', lambda: fake)
    uri = 'sajha-federation://pricing/res%3A%2F%2Fquote'
    t = StreamingTool(stream_config('quote_stream', stream={
        'source': {'type': 'federated', 'uri': uri, 'interval_seconds': 3600}, 'key': [], 'key_field': None,
        'modes': ['events']}))
    svc.registry.tools[t.name] = t
    res = t.execute({'mode': 'events', 'start': 'earliest'})
    assert [e['data']['contents'][0]['data'] for e in res['events']] == [{'price': 1}]
    assert fake.watched and fake.watched[0][1] == uri
    run = svc._running['quote_stream']
    from sajha.core.change_bus import ChangeEvent
    run.source._on_event(ChangeEvent('resource_updated', uri))          # an update with no change
    run.source.tick(time.time())
    fake.text = '{"price": 2}'
    run.source._on_event(ChangeEvent('resource_updated', uri))
    run.source.tick(time.time())
    r = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
    assert [e['data']['contents'][0]['data'] for e in r['events']] == [{'price': 2}]
    svc._stop_source('quote_stream')
    assert fake.released
    with pytest.raises(ValueError, match='proxied resource URI'):
        StreamingTool(stream_config('bad_fed', stream={'source': {'type': 'federated', 'uri': 'http://x'}}))


def test_a_model_caller_gets_results_sized_for_its_context(env, monkeypatch):
    from sajha.policy.context import using_source
    from sajha.streams import service as service_mod
    svc, tool, store = env
    FeedTool.items = [{'id': str(i), 'mag': 1, 'place': 'p' * 50, 't': i} for i in range(120)]
    monkeypatch.setenv('SAJHA_STREAMS_LIMITS_MAX_EVENTS_PER_READ', '200')
    monkeypatch.setitem(stream_config()['stream']['read'], 'max_events', 200)
    with using_source('ask', override=True):
        res = tool.execute({'region': 'r', 'mode': 'events', 'start': 'earliest', 'max_events': 500})
    assert len(res['events']) <= service_mod.MODEL_MAX_EVENTS
    assert len(json.dumps(res)) < 4000 + 1500
    with using_source('ask', override=True):
        assert service_mod._model_defaults({'wait_ms': 60000})['wait_ms'] == service_mod.MODEL_MAX_WAIT_MS
    assert service_mod._model_defaults({'wait_ms': 60000}) == {'wait_ms': 60000}     # other callers unchanged
