# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
A stream watch as an MCP task (2026-07-28 tasks extension): ``tools/call sajha_stream_watch`` from a
client that declares the extension answers with a task; ``tasks/get`` follows the watch's durable
record until it fires; ``tasks/cancel`` deletes the watch. Uses the ``internal`` source, so nothing
leaves the process.
"""

import time

import pytest

TASKS = 'io.modelcontextprotocol/tasks'
META = {'io.modelcontextprotocol/protocolVersion': '2026-07-28',
        'io.modelcontextprotocol/clientCapabilities': {'extensions': {TASKS: {}}},
        'io.modelcontextprotocol/clientInfo': {'name': 'pytest', 'version': '1'}}


@pytest.fixture
def app(monkeypatch):
    from fastapi.testclient import TestClient
    for k, v in {'ENABLED': 'true', 'TOPICS_DEFAULT_ENABLED': 'true',
                 'RECORDS_DIR': 'data/test_streams_tasks_records'}.items():
        monkeypatch.setenv(f'SAJHA_STREAMS_{k}', v)
    from sajha.streams import settings, topics
    settings.reset_for_tests()
    topics.reset_for_tests()
    from sajha.app import create_app
    with TestClient(create_app()) as c:
        r = c.post('/api/auth/login', json={'user_id': 'admin', 'password': 'admin123'})
        yield c, {'Authorization': f"Bearer {r.json()['token']}"}
    import shutil
    shutil.rmtree('data/test_streams_tasks_records', ignore_errors=True)
    from sajha.streams.runtime import shutdown_streams
    shutdown_streams()


def rpc(c, h, method, params):
    params = dict(params, _meta=dict(META))
    hdrs = dict(h, **{'MCP-Protocol-Version': '2026-07-28', 'Mcp-Method': method,
                      'Accept': 'application/json, text/event-stream'})
    if method == 'tools/call':
        hdrs['Mcp-Name'] = params['name']
    elif method.startswith('tasks/'):
        hdrs['Mcp-Name'] = params['taskId']
    elif method == 'resources/read':
        hdrs['Mcp-Name'] = params['uri']
    body = c.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}, headers=hdrs).json()
    assert 'result' in body, body
    return body['result']


def _arm(c, h):
    res = rpc(c, h, 'tools/call', {'name': 'sajha_stream_watch', 'arguments': {
        'tool': 'sajha_events_stream', 'condition': {'on': 'event', 'match': {'kind': {'eq': 'tools'}}}}})
    assert res.get('resultType') == 'task', res
    return res['taskId']


def _get(c, h, tid):
    return rpc(c, h, 'tasks/get', {'taskId': tid})


def test_watch_task_completes_when_the_watch_fires(app):
    c, h = app
    tid = _arm(c, h)
    for _ in range(50):
        t = _get(c, h, tid)
        if t['status'] == 'working' and 'armed' in (t.get('statusMessage') or ''):
            break
        time.sleep(0.1)
    assert t['status'] == 'working'
    from sajha.core.change_bus import get_change_bus
    get_change_bus().tools_changed()                      # an internal event that matches the condition
    for _ in range(50):
        t = _get(c, h, tid)
        if t['status'] == 'completed':
            break
        time.sleep(0.1)
    assert t['status'] == 'completed', t
    out = t['result']['structuredContent']
    assert out['fired'] is True and out['fire']['hit']['event']['kind'] == 'tools'


def test_cancelling_the_task_deletes_the_watch(app):
    c, h = app
    tid = _arm(c, h)
    rpc(c, h, 'tasks/cancel', {'taskId': tid})          # at once: possibly before the watch is handed over
    time.sleep(1.0)
    assert _get(c, h, tid)['status'] == 'cancelled'
    from sajha.streams.watches import get_watch_service
    get_watch_service()._active_topics()        # the periodic check (every 5 s) removes a watch armed too late
    assert [w for w in get_watch_service().admin_list() if w['state'] == 'armed'] == []


def test_stream_and_watch_resources(app):
    c, h = app
    opened = rpc(c, h, 'tools/call', {'name': 'sajha_events_stream', 'arguments': {'mode': 'events'}})
    out = opened.get('structuredContent') or __import__('json').loads(opened['content'][0]['text'])
    sid = out['stream_id']
    listed = {r['uri'] for r in rpc(c, h, 'resources/list', {})['resources']}
    assert f'sajha://streams/subscriptions/{sid}' in listed
    sub = rpc(c, h, 'resources/read', {'uri': f'sajha://streams/subscriptions/{sid}'})
    import json
    body = json.loads(sub['contents'][0]['text'])
    assert body['stream_id'] == sid and body['tool'] == 'sajha_events_stream' and sub['ttlMs'] == 0
    topic = out['topic']
    tr = rpc(c, h, 'resources/read', {'uri': f'sajha://streams/topics/{topic}'})
    assert sid in json.loads(tr['contents'][0]['text'])['your_subscriptions']
    templates = {t['uriTemplate'] for t in rpc(c, h, 'resources/templates/list', {})['resourceTemplates']}
    assert 'sajha://streams/watches/{watch_id}' in templates
    # another caller's subscription is "not found"
    params = {'uri': 'sajha://streams/subscriptions/st_nope', '_meta': dict(META)}
    hdrs = dict(h, **{'MCP-Protocol-Version': '2026-07-28', 'Mcp-Method': 'resources/read',
                      'Mcp-Name': params['uri'], 'Accept': 'application/json, text/event-stream'})
    err = c.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'resources/read', 'params': params},
                 headers=hdrs).json()
    assert err['error']['code'] == -32602          # resource not found on 2026-07-28 (SEP-2164)
