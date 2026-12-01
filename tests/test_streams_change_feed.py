# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
The ``change_feed`` stream source (sajha/streams/sources/change_feed.py): a table of a SQLite
connection in Data Connectors as a stream of new and changed rows, by high-water mark, through the
connection's allowlist, statement guard, caps and masking; its position resumes on a new lease holder;
its switch; its validation; and the Stream creator offers it.
"""

import json
import sqlite3
import time

import pytest

ROWS = [(i, f'acct{i % 3}', 'new', i * 10.0, f'2026-01-01T00:00:{i:02d}', f'u{i}@example.com') for i in range(1, 6)]


def _db(path):
    db = str(path / 'feed.db')
    c = sqlite3.connect(db)
    c.executescript("""
        CREATE TABLE orders(id INTEGER PRIMARY KEY, account TEXT, status TEXT, total REAL, updated_at TEXT,
                            email TEXT, ssn TEXT);
        CREATE TABLE secrets(id INTEGER PRIMARY KEY, value TEXT, updated_at TEXT);
    """)
    c.executemany('INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, NULL)', ROWS)
    c.commit()
    c.close()
    return db


def _write(db, sql, *args):
    c = sqlite3.connect(db)
    c.execute(sql, args)
    c.commit()
    c.close()


RECORD = {'id': 'shopfeed', 'kind': 'sqlite', 'allow': {'tables': ['*'], 'deny_tables': ['secrets']},
          'masking': [{'column': 'email', 'mode': 'partial'}, {'column': 'ssn', 'mode': 'hide'}]}


def _tool(name, source, key_field='$.id'):
    return {'name': name, 'implementation': 'sajha.streams.tool.StreamingTool', 'description': 'orders feed',
            'inputSchema': {'type': 'object', 'properties': {}},
            'annotations': {'readOnlyHint': True, 'idempotentHint': False, 'openWorldHint': True},
            'stream': {'source': source, 'key_field': key_field, 'modes': ['state', 'digest', 'events'],
                       'retention': {'max_events': 1000, 'max_age_seconds': 3600},
                       'read': {'max_events': 200, 'max_bytes': 32768}}}


@pytest.fixture
def feed(tmp_path, monkeypatch):
    import sajha.core.storage as storage
    from sajha.connectors import catalog, pool, store as cstore
    from sajha.core import state as state_mod
    from sajha.core.state.memory import MemoryStateStore
    from sajha.streams import cursor as cursors, settings, topics
    from sajha.streams.service import StreamService
    monkeypatch.setattr(storage, '_storage', storage.LocalStorageBackend(str(tmp_path)))
    cstore.forget()
    catalog.invalidate()
    pool.clear()
    for k, v in {'ENABLED': 'true', 'TOPICS_DEFAULT_ENABLED': 'true', 'CURSOR_SECRET': 's',
                 'SOURCES_CHANGE_FEED_MIN_INTERVAL_SECONDS': '1'}.items():
        monkeypatch.setenv(f'SAJHA_STREAMS_{k}', v)
    settings.reset_for_tests()
    topics.reset_for_tests()
    cursors.reset_secret_cache()
    monkeypatch.setattr(settings, 'overrides', lambda: {})
    db = _db(tmp_path)

    class Reg:
        def __init__(self):
            self.tools, self.tool_configs, self.tool_errors, self._file_timestamps = {}, {}, {}, {}
            import threading
            self._tools_lock = threading.RLock()

        def get_tool(self, n):
            return self.tools.get(n)

        def load_tool_from_config(self, ref):
            pass

        def unregister_tool(self, n):
            self.tools.pop(n, None)
    reg = Reg()
    (tmp_path / 'config' / 'connectors').mkdir(parents=True)
    (tmp_path / 'config' / 'connectors' / 'shopfeed.json').write_text(json.dumps(dict(RECORD, options={'path': db})))
    store = MemoryStateStore()
    state_mod.set_state_store(store)
    from sajha.streams.tool import StreamingTool

    def add(name, source, key_field='$.id'):
        reg.tools[name] = StreamingTool(_tool(name, source, key_field))
        return reg.tools[name]
    svc = StreamService(registry=reg, store=store, worker_id='w1')
    from sajha.streams import service as service_mod
    monkeypatch.setattr(service_mod, '_service', svc)
    from sajha.observability.caller import Caller, reset, set_caller
    token = set_caller(Caller('alice', access=lambda n: True))
    yield svc, add, db, store, reg
    reset(token)
    svc.shutdown()
    state_mod.set_state_store(None)
    cstore.forget()
    catalog.invalidate()
    pool.clear()


SRC = {'type': 'change_feed', 'connection': 'shopfeed', 'table': 'orders', 'watermark': 'updated_at',
       'key': 'id', 'start': 'beginning', 'interval_seconds': 1}


def _tick(svc):
    for run in list(svc._running.values()):
        run.source.state['last_poll'] = 0
        run.source.tick(time.time())


def test_beginning_backfills_masks_and_follows_changes(feed):
    svc, add, db, store, reg = feed
    st = add('orders_feed', dict(SRC))
    res = st.execute({'mode': 'events', 'start': 'earliest'})
    assert [e['data']['id'] for e in res['events']] == [1, 2, 3, 4, 5]
    first = res['events'][0]['data']
    assert first['email'] != 'u1@example.com' and 'ssn' not in first          # partial mask; hidden column gone
    assert res['events'][0]['time'] == '2026-01-01T00:00:01'
    # an insert and an update (the update moves the watermark): both arrive, nothing else does
    _write(db, "INSERT INTO orders VALUES (6, 'acct0', 'new', 60, '2026-01-01T00:01:00', 'x@y.z', '1')")
    _write(db, "UPDATE orders SET status='paid', updated_at='2026-01-01T00:02:00' WHERE id=2")
    _tick(svc)
    r = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
    assert [(e['data']['id'], e['data']['status']) for e in r['events']] == [(6, 'new'), (2, 'paid')]
    # the state view keeps the latest row per key
    state = svc.read({'stream_id': res['stream_id'], 'cursor': r['cursor'], 'mode': 'state'})
    by_key = {row['key']: row['data'] for row in state['rows']}
    assert by_key[2]['status'] == 'paid' and len(by_key) == 6
    _tick(svc)
    r2 = svc.read({'stream_id': res['stream_id'], 'cursor': r['cursor']})
    assert r2['events'] == []


def test_rows_sharing_a_watermark_across_batches_are_not_skipped(feed):
    svc, add, db, store, reg = feed
    for i in range(7, 12):
        _write(db, "INSERT INTO orders VALUES (?, 'acct', 'new', 1, '2026-01-01T00:00:05', '', '')", i)
    st = add('orders_small', dict(SRC, batch=2))
    res = st.execute({'mode': 'events', 'start': 'earliest'})
    got = [e['data']['id'] for e in res['events']]
    for _ in range(10):
        _tick(svc)
        r = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
        res['cursor'] = r['cursor']
        got += [e['data']['id'] for e in r['events']]
    assert got == [1, 2, 3, 4, 5, 7, 8, 9, 10, 11]


def test_start_now_skips_existing_rows(feed):
    svc, add, db, store, reg = feed
    st = add('orders_now', dict(SRC, start='now'))
    res = st.execute({'mode': 'events', 'start': 'earliest'})
    assert res['events'] == []
    _write(db, "INSERT INTO orders VALUES (6, 'acct0', 'new', 60, '2026-01-01T00:01:00', '', '')")
    _tick(svc)
    r = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
    assert [e['data']['id'] for e in r['events']] == [6]


def test_a_new_lease_holder_resumes_from_the_stored_position(feed):
    svc, add, db, store, reg = feed
    from sajha.streams.service import K, StreamService
    st = add('orders_resume', dict(SRC))
    res = st.execute({'mode': 'events', 'start': 'earliest'})
    name = next(iter(svc._running))
    svc._stop_source(name, release=True)                    # the first worker stops
    pos = store.get(K.pos(name))
    assert pos['hwm'] == '2026-01-01T00:00:05' and pos['hkey'] == 5
    _write(db, "INSERT INTO orders VALUES (6, 'acct0', 'new', 60, '2026-01-01T00:01:00', '', '')")
    other = StreamService(registry=reg, store=store, worker_id='w2')
    try:
        topic = svc._topic_record(name)
        assert other.ensure_source(topic)
        run = other._running[name]
        run.source.state['last_poll'] = 0
        run.source.tick(time.time())
        r = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
        assert [e['data']['id'] for e in r['events']] == [6]                    # no replay of 1..5
    finally:
        other.shutdown()


def test_query_mode_and_the_guard(feed):
    svc, add, db, store, reg = feed
    st = add('paid_feed', {'type': 'change_feed', 'connection': 'shopfeed', 'watermark': 'id', 'key': 'id',
                           'query': "SELECT id, account, status FROM orders WHERE status = 'new'",
                           'start': 'beginning'})
    res = st.execute({'mode': 'events', 'start': 'earliest'})
    assert [e['data']['id'] for e in res['events']] == [1, 2, 3, 4, 5]
    from sajha.connectors import engine, store as cstore
    conn, _ = cstore.get('shopfeed')
    with pytest.raises(Exception):                         # a denied table stays denied
        engine.change_feed(conn, watermark='id', table='secrets')
    with pytest.raises(Exception):
        engine.change_feed(conn, watermark='id', query_sql='SELECT id FROM secrets')
    with pytest.raises(Exception):                         # one SELECT, never a write
        engine.change_feed(conn, watermark='id', query_sql="DELETE FROM orders")
    with pytest.raises(Exception, match='masked'):         # a masked column cannot be the watermark
        engine.change_feed(conn, watermark='email', table='orders')


def test_source_errors_are_reported_not_raised(feed):
    svc, add, db, store, reg = feed
    st = add('orders_bad', dict(SRC, watermark='no_such_column'))
    st.execute({'mode': 'events', 'start': 'earliest'})
    run = next(iter(svc._running.values()))
    assert 'no_such_column' in run.source.health()['error']


def test_validation_and_switch(feed, monkeypatch):
    from sajha.streams import gate, settings
    from sajha.streams.sources import kinds, source_class
    assert 'change_feed' in kinds()
    cls = source_class({'type': 'change_feed'})
    assert cls.validate(dict(SRC)) == []
    probs = ' '.join(cls.validate({'type': 'change_feed'}))
    assert 'connection' in probs and 'watermark' in probs and 'table or query' in probs
    assert cls.validate(dict(SRC, watermark='x; drop table')) and cls.validate(dict(SRC, start='later'))
    assert cls.validate(dict(SRC, query='SELECT 1'))          # both table and query
    assert gate.refusal(_tool('t', dict(SRC))) is None
    monkeypatch.setenv('SAJHA_STREAMS_SOURCES_CHANGE_FEED_ENABLED', 'false')
    settings.reset_for_tests()
    monkeypatch.setattr(settings, 'overrides', lambda: {})
    assert 'change_feed' in (gate.refusal(_tool('t', dict(SRC))) or '')


def test_stream_switch_of_the_connection(feed):
    from sajha.connectors import engine
    from sajha.connectors.model import parse
    svc, add, db, store, reg = feed
    conn = parse(dict(RECORD, options={'path': db}, tools={'stream': False}))
    with pytest.raises(Exception, match='stream'):
        engine.change_feed(conn, watermark='id', table='orders')


def test_the_stream_creator_offers_it(feed):
    from sajha.studio import stream_tool_builder as b
    kinds = {k['kind']: k for k in b.source_kinds()}
    assert kinds['change_feed']['enabled'] and kinds['change_feed']['form']
    opts = b.options()
    assert any(c['id'] == 'shopfeed' for c in opts['sql_connections'])
    tables = b.sql_tables('shopfeed')
    assert 'orders' in [t.split('.')[-1] for t in tables['tables']] and not any('secrets' in t for t in tables['tables'])
    form = {'name': 'orders_changes', 'description': 'Changes to orders.',
            'source': {'type': 'change_feed', 'settings': {'connection': 'shopfeed', 'table': 'orders',
                                                           'watermark': 'updated_at', 'key': 'id',
                                                           'interval_seconds': '30', 'start': 'now'}},
            'key_field': '$.id', 'modes': ['state', 'events'], 'default_mode': 'state'}
    cfg = b.build_config(form)
    assert cfg['stream']['source'] == {'type': 'change_feed', 'connection': 'shopfeed', 'table': 'orders',
                                       'watermark': 'updated_at', 'key': 'id', 'interval_seconds': 30,
                                       'start': 'now'}
    out = b.check(cfg, form)
    assert not out['errors'], json.dumps(out)
    bad = b.check(b.build_config(dict(form, source={'type': 'change_feed', 'settings': dict(
        form['source']['settings'], table='secrets')})), form)
    assert any(e['field'] == 'source.table' for e in bad['errors'])


# ── PostgreSQL (a throwaway server at SAJHA_TEST_CONNECTORS_POSTGRES_URL; skipped otherwise) ──

def test_postgres_timestamp_watermark(feed, monkeypatch):
    import os
    from urllib.parse import urlsplit
    url = os.environ.get('SAJHA_TEST_CONNECTORS_POSTGRES_URL')
    if not url:
        pytest.skip('SAJHA_TEST_CONNECTORS_POSTGRES_URL is not set')
    psycopg2 = pytest.importorskip('psycopg2')
    u = urlsplit(url)
    try:
        admin = psycopg2.connect(host=u.hostname, port=u.port or 5432, user=u.username, password=u.password,
                                 dbname=u.path.lstrip('/'), connect_timeout=3)
    except Exception as e:
        pytest.skip(f'PostgreSQL is not reachable: {e}')
    admin.autocommit = True
    cur = admin.cursor()
    cur.execute("""DROP SCHEMA IF EXISTS zz_feed CASCADE; CREATE SCHEMA zz_feed;
                   CREATE TABLE zz_feed.orders (id int PRIMARY KEY, status text, email text,
                                                updated_at timestamptz NOT NULL);
                   INSERT INTO zz_feed.orders SELECT g, 'new', 'u' || g || '@example.com',
                          timestamptz '2026-01-01 00:00:00+00' + g * interval '1 second'
                   FROM generate_series(1, 5) g;""")
    svc, add, db, store, reg = feed
    from sajha.connectors import store as cstore
    from sajha.core.storage import get_storage
    monkeypatch.setenv('ZZ_FEED_PG_PASSWORD', u.password or '')
    get_storage().write_json('config/connectors/pgfeed.json', {
        'id': 'pgfeed', 'kind': 'postgresql', 'allow': {'schemas': ['zz_feed'], 'tables': ['*']},
        'options': {'host': u.hostname, 'port': u.port or 5432, 'database': u.path.lstrip('/'), 'user': u.username},
        'secrets': {'password': 'env:ZZ_FEED_PG_PASSWORD'}, 'masking': [{'column': 'email', 'mode': 'redact'}]})
    cstore.forget()
    try:
        st = add('pg_orders', {'type': 'change_feed', 'connection': 'pgfeed', 'table': 'zz_feed.orders',
                               'watermark': 'updated_at', 'key': 'id', 'start': 'beginning', 'batch': 2})
        res = st.execute({'mode': 'events', 'start': 'earliest'})
        events = list(res['events'])
        cur.execute("UPDATE zz_feed.orders SET status = 'paid', updated_at = now() WHERE id = 1")
        for _ in range(6):
            _tick(svc)
            r = svc.read({'stream_id': res['stream_id'], 'cursor': res['cursor']})
            res['cursor'] = r['cursor']
            events += r['events']
        assert [e['data']['id'] for e in events] == [1, 2, 3, 4, 5, 1]
        assert events[-1]['data']['status'] == 'paid'
        assert all(e['data']['email'] != f'u{e["data"]["id"]}@example.com' for e in events)
    finally:
        cur.execute('DROP SCHEMA IF EXISTS zz_feed CASCADE')
        admin.close()
