"""
A2A streaming (message/stream, tasks/resubscribe; sajha/routes/a2a_routes.py, sajha/a2a/tasks.py):
the event sequence and its final flag, a failed tool, progress as status updates, re-attaching to a
running task (also from a fresh app instance on the same state store), keep-alive comments and the
stream's lifetime, the switch, and a stream watch's fire as an artifact update.

Copyright All rights Reserved 2025-2030, Ashutosh Sinha
"""

import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
os.chdir(str(Path(__file__).parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

RECORDS = 'data/test_a2a_streaming_records'
ENV = {
    'SAJHA_POLICY_ENABLED': 'false',
    'SAJHA_A2A_STREAMING_ENABLED': 'true',
    'SAJHA_STREAMS_ENABLED': 'true',
    'SAJHA_STREAMS_TOPICS_DEFAULT_ENABLED': 'true',
    'SAJHA_STREAMS_RECORDS_DIR': RECORDS,
}
PROGRESS_TOOL, FAIL_TOOL, BLOCK_TOOL = 'zz_a2a_progress_tool', 'zz_a2a_fail_tool', 'zz_a2a_block_tool'
RELEASE = threading.Event()
STARTED = {}


def _tools():
    from sajha.core.mcp_tool_context import current_context, report_progress
    from sajha.tools.base_mcp_tool import BaseMCPTool

    class T(BaseMCPTool):
        def __init__(self, name, fn):
            super().__init__({'name': name, 'description': 'a2a streaming test tool',
                              'inputSchema': {'type': 'object', 'properties': {}}})
            self.fn = fn

        def get_input_schema(self):
            return self._input_schema

        def get_output_schema(self):
            return {}

        def execute(self, arguments):
            return self.fn(arguments)

    def progress(args):
        report_progress(1, 2, 'half way')
        report_progress(2, 2, 'done')
        return {'answer': 42, 'echo': args.get('x')}

    def fail(args):
        raise RuntimeError('this tool always fails')

    def block(args):
        STARTED['task'] = current_context().a2a_task_id
        RELEASE.wait(20)
        return {'released': True}
    return [T(PROGRESS_TOOL, progress), T(FAIL_TOOL, fail), T(BLOCK_TOOL, block)]


@pytest.fixture(scope='module')
def app():
    saved = {k: os.environ.get(k) for k in ENV}
    os.environ.update(ENV)
    from sajha.streams import settings, topics
    settings.reset_for_tests()
    topics.reset_for_tests()
    from sajha.app import create_app
    with TestClient(create_app()) as c:
        from sajha.app import tools_registry
        for t in _tools():
            tools_registry.register_tool(t)
        r = c.post('/api/auth/login', json={'user_id': 'admin', 'password': 'admin123'})
        yield c, {'Authorization': f"Bearer {r.json()['token']}"}
        from sajha.app import tools_registry as reg
        for n in (PROGRESS_TOOL, FAIL_TOOL, BLOCK_TOOL):
            reg.unregister_tool(n)
    from sajha.streams.runtime import shutdown_streams
    shutdown_streams()
    import shutil
    shutil.rmtree(RECORDS, ignore_errors=True)
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    settings.reset_for_tests()
    topics.reset_for_tests()


def _params(skill=None, arguments=None, text=None, data=None):
    parts = []
    if text:
        parts.append({'kind': 'text', 'text': text})
    if skill:
        parts.append({'kind': 'data', 'data': {'skill': skill, 'arguments': arguments or {}}})
    if data:
        parts.append({'kind': 'data', 'data': data})
    return {'message': {'kind': 'message', 'role': 'user', 'messageId': uuid.uuid4().hex, 'parts': parts}}


def stream(c, h, method, params, raw=False):
    """The SSE lines of a streamed answer (raw), or the JSON-RPC results."""
    with c.stream('POST', '/a2a', headers=dict(h, Accept='text/event-stream'),
                  json={'jsonrpc': '2.0', 'id': 7, 'method': method, 'params': params}) as r:
        assert r.status_code == 200
        if not r.headers['content-type'].startswith('text/event-stream'):
            return json.loads(r.read())
        lines = list(r.iter_lines())
    if raw:
        return lines
    out = []
    for line in lines:
        if line.startswith('data: '):
            msg = json.loads(line[6:])
            assert msg['jsonrpc'] == '2.0' and msg['id'] == 7
            out.append(msg['result'])
    return out


def _finals(events):
    return [e for e in events if e.get('kind') == 'status-update' and e['final']]


def test_event_sequence_progress_and_final_flag(app):
    c, h = app
    events = stream(c, h, 'message/stream', _params(PROGRESS_TOOL, {'x': 'y'}))
    first = events[0]
    assert first['kind'] == 'task' and first['status']['state'] == 'submitted'
    tid = first['id']
    assert all(e['taskId'] == tid for e in events[1:])
    kinds = [e['kind'] for e in events]
    assert kinds[1] == 'status-update' and events[1]['status']['state'] == 'working'
    progress = [e['status']['message']['parts'][0]['text'] for e in events
                if e['kind'] == 'status-update' and e['status'].get('message')
                and e['status']['state'] == 'working']
    assert progress == ['progress 1/2: half way', 'progress 2/2: done']
    art = [e for e in events if e['kind'] == 'artifact-update']
    assert len(art) == 1 and art[0]['artifact']['artifactId'] and art[0]['lastChunk'] is True
    assert art[0]['artifact']['parts'][1]['data'] == {'answer': 42, 'echo': 'y'}
    assert _finals(events) == [events[-1]] and events[-1]['status']['state'] == 'completed'
    got = c.post('/a2a', headers=h, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tasks/get',
                                          'params': {'id': tid}}).json()['result']
    assert got['status']['state'] == 'completed' and got['contextId'] == tid


def test_failed_tool(app):
    c, h = app
    events = stream(c, h, 'message/stream', _params(FAIL_TOOL))
    last = events[-1]
    assert _finals(events) == [last] and last['status']['state'] == 'failed'
    assert 'always fails' in json.dumps(last['status'])


def test_unknown_skill_is_refused_before_streaming(app):
    c, h = app
    out = stream(c, h, 'message/stream', _params('zz_no_such_tool'))
    assert out['error']['code'] == -32602


def _start_blocked(c, h):
    RELEASE.clear()
    STARTED.clear()
    box = {}
    t = threading.Thread(target=lambda: box.setdefault('events', stream(c, h, 'message/stream',
                                                                         _params(BLOCK_TOOL))))
    t.start()
    for _ in range(100):
        if STARTED.get('task'):
            break
        time.sleep(0.05)
    assert STARTED.get('task')
    return STARTED['task'], t, box


def test_resubscribe_mid_task(app):
    c, h = app
    tid, t, box = _start_blocked(c, h)
    got = {}
    r = threading.Thread(target=lambda: got.setdefault('events', stream(c, h, 'tasks/resubscribe', {'id': tid})))
    r.start()
    time.sleep(0.5)
    RELEASE.set()
    r.join(20)
    t.join(20)
    events = got['events']
    assert events[0]['kind'] == 'task' and events[0]['status']['state'] == 'working'
    assert _finals(events) == [events[-1]] and events[-1]['status']['state'] == 'completed'
    assert any(e['kind'] == 'artifact-update' for e in events)
    assert box['events'][-1]['status']['state'] == 'completed'
    # a finished task: the Task and a final status update, then the stream ends
    again = stream(c, h, 'tasks/resubscribe', {'id': tid})
    assert [e['kind'] for e in again] == ['task', 'status-update'] and again[-1]['final'] is True


def test_resubscribe_from_a_fresh_app_instance(app):
    """Task state and events are in the database and the state store, not in the worker that ran the
    tool: another app instance on the same store follows the task to its end."""
    c, h = app
    tid, t, box = _start_blocked(c, h)
    from sajha.app import create_app
    got = {}
    other = TestClient(create_app())          # no lifespan: shares this process's database and state store
    r = threading.Thread(target=lambda: got.setdefault('events', stream(other, h, 'tasks/resubscribe', {'id': tid})))
    r.start()
    time.sleep(0.5)
    RELEASE.set()
    r.join(20)
    t.join(20)
    assert got['events'][0]['id'] == tid
    assert got['events'][-1]['final'] is True and got['events'][-1]['status']['state'] == 'completed'


def test_keepalive_and_stream_lifetime(app, monkeypatch):
    c, h = app
    tid, t, box = _start_blocked(c, h)
    monkeypatch.setenv('SAJHA_A2A_STREAMING_KEEPALIVE_SECONDS', '0.2')
    monkeypatch.setenv('SAJHA_A2A_STREAMING_MAX_STREAM_SECONDS', '1')
    try:
        lines = stream(c, h, 'tasks/resubscribe', {'id': tid}, raw=True)
    finally:
        RELEASE.set()
        t.join(20)
    assert ': keep-alive' in lines
    data = [json.loads(x[6:])['result'] for x in lines if x.startswith('data: ')]
    assert data[0]['kind'] == 'task' and not _finals(data)     # ended by its lifetime, not by the task


def test_switch_off(app, monkeypatch):
    c, h = app
    monkeypatch.setenv('SAJHA_A2A_STREAMING_ENABLED', 'false')
    assert c.get('/.well-known/agent.json', headers=h).json()['capabilities']['streaming'] is False
    for method, params in (('message/stream', _params(PROGRESS_TOOL)), ('tasks/resubscribe', {'id': 'x'})):
        body = c.post('/a2a', headers=h, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).json()
        assert body['error']['code'] == -32601
    monkeypatch.setenv('SAJHA_A2A_STREAMING_ENABLED', 'true')
    assert c.get('/.well-known/agent.json', headers=h).json()['capabilities']['streaming'] is True


def test_watch_fire_is_an_artifact_update(app):
    c, h = app
    watch = {'skill': 'sajha_stream_watch', 'arguments': {
        'tool': 'sajha_events_stream', 'condition': {'on': 'event', 'match': {'kind': {'eq': 'tools'}}}}}
    stop = threading.Event()

    def poke():
        from sajha.core.change_bus import get_change_bus
        time.sleep(0.5)
        while not stop.is_set():
            get_change_bus().tools_changed()
            time.sleep(0.1)
    p = threading.Thread(target=poke)
    p.start()
    try:
        events = stream(c, h, 'message/stream', _params(data=watch))
    finally:
        stop.set()
        p.join(5)
    arts = [e['artifact'] for e in events if e['kind'] == 'artifact-update']
    assert arts[-1]['name'] == 'watch fire'
    assert arts[-1]['parts'][0]['data']['fire']['hit']['event']['kind'] == 'tools'
    working = [e for e in events if e['kind'] == 'status-update' and not e['final']]
    assert any('Watch armed' in json.dumps(e['status']) for e in working)
    assert _finals(events) == [events[-1]] and events[-1]['status']['state'] == 'completed'
