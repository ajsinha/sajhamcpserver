"""
Offline tests for the A2A client's 0.3 methods: message/send, message/stream and tasks/resubscribe
(sync and async iterators over SSE), the push notification config methods, and
verify_push_notification.

Copyright All rights Reserved 2025-2030, Ashutosh Sinha
"""

import asyncio
import hashlib
import hmac
import io
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from sajhaclient import SajhaConfig, verify_push_notification  # noqa: E402
from sajhaclient import a2a_client  # noqa: E402
from sajhaclient.a2a_client import A2AClient, parse_sse  # noqa: E402
from sajhaclient.exceptions import SajhaA2AError  # noqa: E402


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, ctype: str):
        super().__init__(body)
        self.headers = {'Content-Type': ctype}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Server:
    """Stands in for urllib.request.urlopen: records each request, answers from ``reply(payload)``."""

    def __init__(self, reply):
        self.reply = reply
        self.payloads = []

    def __call__(self, req, timeout=None):
        payload = json.loads(req.data.decode())
        self.payloads.append((payload, dict(req.header_items())))
        return self.reply(payload)


def _sse(*results):
    out = [': keep-alive\n\n']
    for r in results:
        out.append('data: ' + json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': r}) + '\n\n')
    return _Resp(''.join(out).encode(), 'text/event-stream')


def _json(result):
    return _Resp(json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': result}).encode(), 'application/json')


EVENTS = [{'kind': 'task', 'id': 't1', 'status': {'state': 'submitted'}},
          {'kind': 'status-update', 'taskId': 't1', 'status': {'state': 'working'}, 'final': False},
          {'kind': 'artifact-update', 'taskId': 't1', 'artifact': {'artifactId': 'a', 'parts': []}},
          {'kind': 'status-update', 'taskId': 't1', 'status': {'state': 'completed'}, 'final': True}]


@pytest.fixture
def client():
    return A2AClient(SajhaConfig(base_url='http://x', api_key='sja_test'))


def test_stream_message_yields_each_result(client, monkeypatch):
    srv = _Server(lambda p: _sse(*EVENTS))
    monkeypatch.setattr(a2a_client.urllib.request, 'urlopen', srv)
    got = list(client.stream_message(skill='calc', arguments={'a': 1}, push_config={'url': 'https://h/x'}))
    assert got == EVENTS
    payload, headers = srv.payloads[-1]
    assert payload['method'] == 'message/stream'
    assert payload['params']['message']['parts'] == [{'kind': 'data',
                                                      'data': {'skill': 'calc', 'arguments': {'a': 1}}}]
    assert payload['params']['configuration'] == {'pushNotificationConfig': {'url': 'https://h/x'}}
    assert headers['Accept'] == 'text/event-stream'


def test_resubscribe_sync_and_async(client, monkeypatch):
    srv = _Server(lambda p: _sse(*EVENTS[1:]))
    monkeypatch.setattr(a2a_client.urllib.request, 'urlopen', srv)
    assert list(client.resubscribe('t1')) == EVENTS[1:]
    assert srv.payloads[-1][0]['method'] == 'tasks/resubscribe' and srv.payloads[-1][0]['params'] == {'id': 't1'}

    async def collect():
        return [e async for e in client.aresubscribe('t1')]
    assert asyncio.run(collect()) == EVENTS[1:]

    async def collect_stream():
        return [e async for e in client.astream_message('hello')]
    assert asyncio.run(collect_stream()) == EVENTS[1:]
    assert srv.payloads[-1][0]['method'] == 'message/stream'


def test_stream_refused_with_a_json_error(client, monkeypatch):
    err = _Resp(json.dumps({'jsonrpc': '2.0', 'id': 1, 'error': {'code': -32601, 'message': 'nope'}}).encode(),
                'application/json')
    monkeypatch.setattr(a2a_client.urllib.request, 'urlopen', _Server(lambda p: err))
    with pytest.raises(SajhaA2AError, match='-32601'):
        list(client.stream_message('x'))


def test_send_message_and_push_config_methods(client, monkeypatch):
    srv = _Server(lambda p: _json({'method': p['method'], 'params': p['params']}))
    monkeypatch.setattr(a2a_client.urllib.request, 'urlopen', srv)
    out = client.send_message('run calc', context_id='ctx-1')
    assert out['method'] == 'message/send'
    assert out['params']['message']['contextId'] == 'ctx-1' and out['params']['message']['role'] == 'user'
    out = client.set_push_config('t1', 'https://h/x', token='tok',
                                 authentication={'schemes': ['Bearer'], 'credentials': 'c'})
    assert out == {'method': 'tasks/pushNotificationConfig/set', 'params': {
        'taskId': 't1', 'pushNotificationConfig': {
            'url': 'https://h/x', 'token': 'tok', 'authentication': {'schemes': ['Bearer'], 'credentials': 'c'}}}}
    assert client.get_push_config('t1', 'c1')['params'] == {'id': 't1', 'pushNotificationConfigId': 'c1'}
    assert client.list_push_configs('t1')['method'] == 'tasks/pushNotificationConfig/list'
    client.delete_push_config('t1', 'c1')
    assert srv.payloads[-1][0]['params'] == {'id': 't1', 'pushNotificationConfigId': 'c1'}


def test_parse_sse_handles_comments_and_multiline_data():
    lines = [b': ping\n', b'data: {"a":\n', b'data: 1}\n', b'\n', b'event: x\n', b'data: {"b": 2}\n']
    assert list(parse_sse(lines)) == [{'a': 1}, {'b': 2}]


def _signed(token, body, ts):
    mac = hmac.new(token.encode(), f'{ts}.'.encode() + body, hashlib.sha256).hexdigest()
    return {'X-A2A-Notification-Token': token, 'X-Sajha-Timestamp': str(ts), 'X-Sajha-Signature': f'sha256={mac}'}


def test_verify_push_notification():
    body = b'{"kind": "task", "id": "t1"}'
    ts = int(time.time())
    headers = _signed('tok', body, ts)
    assert verify_push_notification(body, headers, 'tok') is True
    assert verify_push_notification(body + b' ', headers, 'tok') is False          # body changed
    assert verify_push_notification(body, headers, 'other') is False               # wrong token
    assert verify_push_notification(body, dict(headers, **{'X-Sajha-Signature': 'sha256=00'}), 'tok') is False
    assert verify_push_notification(body, _signed('tok', body, ts - 1000), 'tok') is False   # too old
    assert verify_push_notification(body, _signed('tok', body, ts - 1000), 'tok', tolerance_seconds=2000) is True
