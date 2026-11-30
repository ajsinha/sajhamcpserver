# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
The Streams console pages and their API (docs/architecture/Streaming Tools.md §11) in the real app,
with streams on over the memory state backend; and the same pages with streams off.
"""

import pytest

PAGES = ['/admin/streams', '/admin/streams/topics', '/admin/streams/subscriptions', '/admin/streams/watches',
         '/admin/streams/settings']


def _client(monkeypatch, tmp_path, on: bool):
    from fastapi.testclient import TestClient
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'true' if on else 'false')
    monkeypatch.setenv('SAJHA_STREAMS_RECORDS_DIR', 'data/test_streams_records')
    from sajha.streams import settings, topics
    settings.reset_for_tests()
    topics.reset_for_tests()
    from sajha.app import create_app
    return TestClient(create_app())


@pytest.fixture
def admin_on(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path, True) as c:
        r = c.post('/api/auth/login', json={'user_id': 'admin', 'password': 'admin123'})
        assert r.status_code == 200
        yield c, {'Authorization': f"Bearer {r.json()['token']}"}
    import shutil
    shutil.rmtree('data/test_streams_records', ignore_errors=True)
    from sajha.streams.runtime import shutdown_streams
    shutdown_streams()


def test_pages_render_when_on(admin_on):
    c, h = admin_on
    for p in PAGES:
        r = c.get(p, headers=h)
        assert r.status_code == 200, (p, r.status_code)
        assert 'Streams' in r.text
    ov = c.get('/api/streams/overview', headers=h).json()
    assert ov['success'] and ov['state'] == 'on' and ov['counts']['streaming_tools'] >= 1


def test_streams_tools_registered_and_health(admin_on):
    c, h = admin_on
    tools = {t['name'] for t in c.get('/api/tools', headers=h).json().get('tools', [])} \
        if c.get('/api/tools', headers=h).status_code == 200 else set()
    health = c.get('/health').json()
    assert health['streams']['state'] == 'available'
    if tools:
        assert {'sajha_stream_read', 'sajha_stream_list_sources', 'sajha_stream_watch'} <= tools


def test_settings_override_and_topic_record(admin_on):
    c, h = admin_on
    r = c.post('/api/streams/settings', headers=h, json={'changes': {'limits.max_events_per_read': 50}})
    assert r.status_code == 200 and r.json()['overrides']['limits.max_events_per_read'] == 50
    s = {x['name']: x for x in c.get('/api/streams/settings', headers=h).json()['settings']}
    assert s['limits.max_events_per_read']['effective'] == 50
    bad = c.post('/api/streams/settings', headers=h, json={'changes': {'limits.max_events_per_read': 10 ** 6}})
    assert bad.status_code == 400 and 'lowered' in bad.json()['error']
    restart = c.post('/api/streams/settings', headers=h, json={'changes': {'enabled': False}})
    assert restart.status_code == 400
    c.post('/api/streams/settings', headers=h, json={'changes': {'limits.max_events_per_read': None}})
    # switching a source kind off holds its tools back at once
    off = c.post('/api/streams/settings', headers=h, json={'changes': {'sources.poll.enabled': False}})
    assert off.status_code == 200
    from sajha.app import tools_registry
    assert 'hazards_earthquakes_stream' not in tools_registry.tools
    c.post('/api/streams/settings', headers=h, json={'changes': {'sources.poll.enabled': None}})
    assert 'hazards_earthquakes_stream' in tools_registry.tools
    t = c.post('/api/streams/topics/hazards_earthquakes_stream', headers=h,
               json={'enabled': True, 'retention': {'max_events': 100}})
    assert t.status_code == 200 and t.json()['record']['enabled'] is True
    too_big = c.post('/api/streams/topics/hazards_earthquakes_stream', headers=h,
                     json={'retention': {'max_events': 10 ** 9}})
    assert too_big.status_code == 400
    rows = {r['base']: r for r in c.get('/api/streams/topics', headers=h).json()['topics']}
    assert rows['hazards_earthquakes_stream']['enabled'] is True


def test_non_admin_is_refused(admin_on):
    c, h = admin_on
    for p in ['/api/streams/overview', '/api/streams/settings']:
        assert c.get(p).status_code in (401, 403, 307, 303)


def test_pages_render_when_off(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path, False) as c:
        r = c.post('/api/auth/login', json={'user_id': 'admin', 'password': 'admin123'})
        h = {'Authorization': f"Bearer {r.json()['token']}"}
        for p in PAGES:
            r = c.get(p, headers=h)
            assert r.status_code == 200 and 'streams.enabled' in r.text
        assert c.get('/health').json()['streams']['state'] == 'off'
