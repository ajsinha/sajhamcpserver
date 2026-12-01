"""
A2A push notifications (tasks/pushNotificationConfig/*, sajha/a2a/push.py): configs per task and
caller in the state store, delivery of the Task to a webhook with the token header, the configured
authentication and an HMAC signature, retries, the outbound guard, and a stream watch that finishes
an A2A task and pushes it. The webhook is a local receiver on an ephemeral port, exempted from the
outbound guard (``tools.outbound.exempt_hosts``) for the test.

Copyright All rights Reserved 2025-2030, Ashutosh Sinha
"""

import hashlib
import hmac
import json
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
os.chdir(str(Path(__file__).parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

RECORDS = 'data/test_a2a_push_records'
ENV = {
    'SAJHA_A2A_PUSH_ENABLED': 'true',
    'SAJHA_A2A_PUSH_BACKOFF_SECONDS': '0.05',
    'SAJHA_TOOLS_OUTBOUND_EXEMPT_HOSTS': '127.0.0.1',
    'SAJHA_POLICY_ENABLED': 'false',
    'SAJHA_STREAMS_ENABLED': 'true',
    'SAJHA_STREAMS_TOPICS_DEFAULT_ENABLED': 'true',
    'SAJHA_STREAMS_RECORDS_DIR': RECORDS,
}


class Receiver:
    """A webhook on 127.0.0.1: records each POST; answers with the queued statuses, then 200."""

    def __init__(self):
        self.calls = []
        self.statuses = []
        rec = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                rec.calls.append({'headers': {k.lower(): v for k, v in self.headers.items()}, 'body': body})
                code = rec.statuses.pop(0) if rec.statuses else 200
                self.send_response(code)
                self.end_headers()

            def log_message(self, *a):
                pass
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), H)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}/hook'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def wait(self, pred, timeout=10.0):
        end = time.time() + timeout
        while time.time() < end:
            hit = [c for c in list(self.calls) if pred(c)]
            if hit:
                return hit
            time.sleep(0.05)
        return []

    def close(self):
        self.server.shutdown()


def _task_of(call):
    return json.loads(call['body'])


@pytest.fixture(scope='module')
def app():
    saved = {k: os.environ.get(k) for k in ENV}
    os.environ.update(ENV)
    from sajha.streams import settings, topics
    settings.reset_for_tests()
    topics.reset_for_tests()
    from sajha.app import create_app
    with TestClient(create_app()) as c:
        r = c.post('/api/auth/login', json={'user_id': 'admin', 'password': 'admin123'})
        admin = {'Authorization': f"Bearer {r.json()['token']}"}
        uid = _make_user()
        r = c.post('/api/auth/login', json={'user_id': uid, 'password': 'A2a-Push-Pass-1'})
        user = {'Authorization': f"Bearer {r.json()['token']}"}
        yield c, admin, user
        _drop_user(uid)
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


@pytest.fixture
def hook():
    r = Receiver()
    yield r
    r.close()


def _make_user():
    from sajha.auth.password import hash_password
    from sajha.db.dao import RoleDAO, UserDAO
    from sajha.db.engine import get_db_session
    from sajha.db.models import User
    uid = f'a2a_push_{uuid.uuid4().hex[:8]}'
    db = get_db_session()
    try:
        u = User(user_id=uid, user_name=uid, email='', password_hash=hash_password('A2a-Push-Pass-1'), enabled=True)
        u.roles.append(RoleDAO(db).get_or_create('user'))
        UserDAO(db).create(u)
    finally:
        db.close()
    return uid


def _drop_user(uid):
    from sajha.db.dao import UserDAO
    from sajha.db.engine import get_db_session
    db = get_db_session()
    try:
        u = UserDAO(db).get_by_user_id(uid)
        if u:
            UserDAO(db).delete(u)
    finally:
        db.close()


def rpc(c, h, method, params):
    return c.post('/a2a', headers=h, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).json()


def send(c, h, text='hello', **extra):
    params = {'message': {'kind': 'message', 'role': 'user', 'messageId': uuid.uuid4().hex,
                          'parts': [{'kind': 'text', 'text': text}]}}
    params.update(extra)
    body = rpc(c, h, 'message/send', params)
    assert 'result' in body, body
    return body['result']


def _signed(call, token):
    ts = call['headers']['x-sajha-timestamp']
    mac = hmac.new(token.encode(), f'{ts}.'.encode() + call['body'], hashlib.sha256).hexdigest()
    return call['headers']['x-sajha-signature'] == f'sha256={mac}'


# ── card and config methods ──────────────────────────────────────

def test_card_declares_the_version_and_push_capability(app, monkeypatch):
    c, admin, _ = app
    card = c.get('/.well-known/agent.json', headers=admin).json()
    assert card['protocolVersion'] == '0.3.0' and card['capabilities']['pushNotifications'] is True
    monkeypatch.setenv('SAJHA_A2A_PUSH_ENABLED', 'false')
    assert c.get('/.well-known/agent.json').json()['capabilities']['pushNotifications'] is False
    task = send(c, admin)
    err = rpc(c, admin, 'tasks/pushNotificationConfig/list', {'id': task['id']})['error']
    assert err['code'] == -32003


def test_set_get_list_delete(app, hook):
    c, admin, _ = app
    task = send(c, admin)
    res = rpc(c, admin, 'tasks/pushNotificationConfig/set', {'taskId': task['id'], 'pushNotificationConfig': {
        'url': hook.url, 'authentication': {'schemes': ['Bearer'], 'credentials': 'secret-cred'}}})['result']
    pc = res['pushNotificationConfig']
    assert res['taskId'] == task['id'] and pc['url'] == hook.url and pc['token'] and pc['id']
    assert 'credentials' not in json.dumps(res)                     # never echoed
    got = rpc(c, admin, 'tasks/pushNotificationConfig/get', {'id': task['id'],
                                                              'pushNotificationConfigId': pc['id']})['result']
    assert got == res
    listed = rpc(c, admin, 'tasks/pushNotificationConfig/list', {'id': task['id']})['result']
    assert listed == [res]
    out = rpc(c, admin, 'tasks/pushNotificationConfig/delete', {'id': task['id'], 'pushNotificationConfigId': pc['id']})
    assert out['result'] is None
    assert rpc(c, admin, 'tasks/pushNotificationConfig/list', {'id': task['id']})['result'] == []


def test_private_and_loopback_urls_are_refused_by_default(app, monkeypatch):
    c, admin, _ = app
    task = send(c, admin)

    def set_url(url):
        return rpc(c, admin, 'tasks/pushNotificationConfig/set',
                   {'taskId': task['id'], 'pushNotificationConfig': {'url': url}})
    assert 'private' in set_url('http://10.1.2.3/hook')['error']['message']
    monkeypatch.setenv('SAJHA_TOOLS_OUTBOUND_EXEMPT_HOSTS', '')
    assert 'loopback' in set_url('http://127.0.0.1:9/hook')['error']['message']
    assert 'error' in set_url('http://169.254.169.254/latest')
    monkeypatch.setenv('SAJHA_A2A_PUSH_ALLOW_PRIVATE_NETWORKS', 'true')
    assert 'result' in set_url('http://10.1.2.3/hook')
    assert 'error' in set_url('http://127.0.0.1:9/hook')          # loopback stays refused


def test_configs_are_per_caller(app, hook):
    c, admin, user = app
    task = send(c, user)
    mine = rpc(c, user, 'tasks/pushNotificationConfig/set',
               {'taskId': task['id'], 'pushNotificationConfig': {'url': hook.url, 'id': 'u1'}})['result']
    assert mine['pushNotificationConfig']['id'] == 'u1'
    # the administrator sees the task but not the user's configs, and cannot change them
    assert rpc(c, admin, 'tasks/pushNotificationConfig/list', {'id': task['id']})['result'] == []
    assert 'error' in rpc(c, admin, 'tasks/pushNotificationConfig/delete',
                          {'id': task['id'], 'pushNotificationConfigId': 'u1'})
    assert 'error' in rpc(c, admin, 'tasks/pushNotificationConfig/set',
                          {'taskId': task['id'], 'pushNotificationConfig': {'url': hook.url, 'id': 'u1'}})
    # another user's task is not found
    other = send(c, admin)
    err = rpc(c, user, 'tasks/pushNotificationConfig/set',
              {'taskId': other['id'], 'pushNotificationConfig': {'url': hook.url}})['error']
    assert err['code'] == -32001
    assert rpc(c, user, 'tasks/pushNotificationConfig/list', {'id': task['id']})['result'] == [mine]


# ── delivery ─────────────────────────────────────────────────────

def test_delivery_carries_the_task_token_auth_and_signature(app, hook):
    c, admin, _ = app
    cfg = {'url': hook.url, 'token': 'tok-123', 'authentication': {'schemes': ['Bearer'], 'credentials': 'cred-9'}}
    task = send(c, admin, 'hello', configuration={'pushNotificationConfig': cfg})
    done = hook.wait(lambda call: _task_of(call)['status']['state'] == 'completed')
    assert done, hook.calls
    call = done[0]
    body = _task_of(call)
    assert body['kind'] == 'task' and body['id'] == task['id'] and body['artifacts']
    assert call['headers']['x-a2a-notification-token'] == 'tok-123'
    assert call['headers']['authorization'] == 'Bearer cred-9'
    assert call['headers']['content-type'] == 'application/json'
    assert _signed(call, 'tok-123')
    assert not _signed(call, 'another-token')
    # a push on each state change: working, then completed
    assert {_task_of(x)['status']['state'] for x in hook.calls} == {'working', 'completed'}


def test_retry_on_500_then_success_each_attempt_audited(app, hook, monkeypatch):
    from sajha import audit
    from sajha.a2a import push
    seen = []
    monkeypatch.setattr(audit, 'record', lambda event, **kw: seen.append((event, kw)))
    hook.statuses = [500, 503]
    cfg = {'id': 'c1', 'url': hook.url, 'token': 'tok', 'owner': 'admin'}
    before = push.DELIVERIES.value(('delivered',)) if hasattr(push.DELIVERIES, 'value') else None
    assert push.deliver('t-retry', cfg, b'{"kind": "task"}', sleep=lambda s: None) is True
    assert len(hook.calls) == 3
    assert len({x['headers']['x-sajha-delivery'] for x in hook.calls}) == 1   # one notification, three tries
    attempts = [kw for e, kw in seen if e == 'a2a.push.attempt']
    assert [a['details']['attempt'] for a in attempts] == [1, 2, 3]
    assert [a['outcome'] for a in attempts] == ['error', 'error', 'success']
    assert [a['details']['status'] for a in attempts] == [500, 503, 200]
    if before is not None:
        assert push.DELIVERIES.value(('delivered',)) == before + 1


def test_retries_are_bounded_and_4xx_is_not_retried(app, hook, monkeypatch):
    from sajha.a2a import push
    monkeypatch.setenv('SAJHA_A2A_PUSH_MAX_ATTEMPTS', '2')
    hook.statuses = [500, 500, 500]
    cfg = {'id': 'c1', 'url': hook.url, 'token': 'tok', 'owner': 'admin'}
    assert push.deliver('t-bounded', cfg, b'{}', sleep=lambda s: None) is False
    assert len(hook.calls) == 2
    hook.calls.clear()
    hook.statuses = [404]
    assert push.deliver('t-4xx', cfg, b'{}', sleep=lambda s: None) is False
    assert len(hook.calls) == 1


# ── watches ──────────────────────────────────────────────────────

WATCH = {'skill': 'sajha_stream_watch', 'arguments': {
    'tool': 'sajha_events_stream', 'condition': {'on': 'event', 'match': {'kind': {'eq': 'tools'}}}}}


def _arm(c, h, **extra):
    params = {'message': {'kind': 'message', 'role': 'user', 'messageId': uuid.uuid4().hex,
                          'parts': [{'kind': 'data', 'data': WATCH}]}}
    params.update(extra)
    body = rpc(c, h, 'message/send', params)
    assert 'result' in body, body
    task = body['result']
    assert task['status']['state'] == 'working', task
    assert task['metadata']['sajha.watch_id'].startswith('sw_')
    return task


def test_watch_fire_completes_the_task_and_pushes_it(app, hook):
    c, admin, _ = app
    task = _arm(c, admin, configuration={'pushNotificationConfig': {'url': hook.url, 'token': 'wtok'}})
    from sajha.core.change_bus import get_change_bus
    got = None
    for _ in range(100):
        get_change_bus().tools_changed()            # an internal event that matches the condition
        got = rpc(c, admin, 'tasks/get', {'id': task['id']})['result']
        if got['status']['state'] == 'completed':
            break
        time.sleep(0.1)
    assert got['status']['state'] == 'completed', got
    fire = [a for a in got['artifacts'] if a['name'] == 'watch fire']
    assert fire and fire[0]['parts'][0]['data']['fire']['hit']['event']['kind'] == 'tools'
    pushed = hook.wait(lambda call: _task_of(call)['status']['state'] == 'completed')
    assert pushed and _signed(pushed[0], 'wtok')
    assert any(a['name'] == 'watch fire' for a in _task_of(pushed[0])['artifacts'])


def test_cancel_deletes_the_watch(app):
    c, admin, _ = app
    task = _arm(c, admin)
    wid = task['metadata']['sajha.watch_id']
    out = rpc(c, admin, 'tasks/cancel', {'id': task['id']})['result']
    assert out['status']['state'] == 'canceled'
    from sajha.streams.watches import get_watch_service
    assert wid not in {w['id'] for w in get_watch_service().admin_list()}
    err = rpc(c, admin, 'tasks/cancel', {'id': task['id']})['error']
    assert err['code'] == -32002
