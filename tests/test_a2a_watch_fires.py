# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
Later fires of a stream watch armed through /a2a (``a2a.watches.fire_mode``, sajha/a2a/watches.py):
``first`` (the default) completes the task at the first fire; ``each`` keeps it working, adds every
fire as an artifact (an artifact-update event and a push) and completes it at max_fires or expiry;
a fire whose task update was lost (its worker stopped) is added when the task is next read.
"""

import json
import time
import uuid

import pytest

from tests.test_a2a_push import _task_of, app, hook, rpc  # noqa: F401  (fixtures)


def _arm(c, h, max_fires=1, **extra):
    watch = {'skill': 'sajha_stream_watch', 'arguments': {
        'tool': 'sajha_events_stream', 'max_fires': max_fires, 'cooldown_seconds': 0,
        'condition': {'on': 'event', 'match': {'kind': {'eq': 'tools'}}}}}
    params = {'message': {'kind': 'message', 'role': 'user', 'messageId': uuid.uuid4().hex,
                          'parts': [{'kind': 'data', 'data': watch}]}}
    params.update(extra)
    body = rpc(c, h, 'message/send', params)
    assert 'result' in body, body
    task = body['result']
    assert task['status']['state'] == 'working', task
    return task


def _log(tid):
    from sajha.a2a import tasks
    return json.dumps([e for _, e in tasks.read_events(tid, 0)[0]])


def _fires(task):
    return [a for a in task.get('artifacts') or [] if a.get('name') == 'watch fire']


def _poke_until(c, h, tid, pred, tries=100):
    from sajha.core.change_bus import get_change_bus
    got = None
    for _ in range(tries):
        get_change_bus().tools_changed()
        got = rpc(c, h, 'tasks/get', {'id': tid})['result']
        if pred(got):
            return got
        time.sleep(0.1)
    return got


@pytest.fixture
def cooldown_zero(monkeypatch):
    monkeypatch.setenv('SAJHA_STREAMS_WATCHES_MIN_COOLDOWN_SECONDS', '0')


def test_first_mode_is_the_default_and_completes_at_the_first_fire(app, cooldown_zero):  # noqa: F811
    c, admin, _ = app
    task = _arm(c, admin, max_fires=3)
    assert 'first fires' in _log(task['id'])
    got = _poke_until(c, admin, task['id'], lambda t: t['status']['state'] == 'completed')
    assert got['status']['state'] == 'completed' and len(_fires(got)) == 1


def test_each_mode_streams_every_fire_and_completes_at_max_fires(app, hook, cooldown_zero, monkeypatch):  # noqa: F811
    c, admin, _ = app
    monkeypatch.setenv('SAJHA_A2A_WATCHES_FIRE_MODE', 'each')
    task = _arm(c, admin, max_fires=2, configuration={'pushNotificationConfig': {'url': hook.url, 'token': 'eh'}})
    assert 'each fire' in _log(task['id'])
    one = _poke_until(c, admin, task['id'], lambda t: len(_fires(t)) >= 1)
    assert len(_fires(one)) >= 1
    if len(_fires(one)) == 1:
        assert one['status']['state'] == 'working'                    # still watching after fire 1
    done = _poke_until(c, admin, task['id'], lambda t: t['status']['state'] == 'completed')
    assert done['status']['state'] == 'completed'
    fires = _fires(done)
    assert [f['parts'][0]['data']['fire']['n'] for f in fires] == [1, 2]
    assert len({f['artifactId'] for f in fires}) == 2
    # the event log: an artifact-update per fire and exactly one final status
    from sajha.a2a import tasks
    events = [e for _, e in tasks.read_events(task['id'], 0)[0]]
    assert [e['artifact']['name'] for e in events if e['kind'] == 'artifact-update'].count('watch fire') == 2
    finals = [e for e in events if e['kind'] == 'status-update' and e['final']]
    assert len(finals) == 1 and finals[0]['status']['state'] == 'completed'
    # a push per fire: the working Task carrying fire 1, then the completed one carrying both
    working = hook.wait(lambda call: _task_of(call)['status']['state'] == 'working' and _fires(_task_of(call)))
    assert working and len(_fires(_task_of(working[0]))) == 1
    completed = hook.wait(lambda call: _task_of(call)['status']['state'] == 'completed')
    assert completed and len(_fires(_task_of(completed[0]))) == 2


def test_each_mode_lost_fire_and_expiry_are_reconciled_on_read(app, cooldown_zero, monkeypatch):  # noqa: F811
    c, admin, _ = app
    monkeypatch.setenv('SAJHA_A2A_WATCHES_FIRE_MODE', 'each')
    task = _arm(c, admin, max_fires=5)
    wid = task['metadata']['sajha.watch_id']
    from sajha.core.state import get_state_store
    from sajha.streams.watches import K, KF
    store = get_state_store()
    # a fire recorded on the watch whose task update never landed (its worker stopped), a minute ago
    store.update(K(wid), lambda w: dict(w, fires=1, last_fire=time.time() - 60, state='paused'))
    store.set(KF(wid), [{'n': 1, 'at': time.time() - 60, 'hit': {'event': {'kind': 'tools'}}}])
    got = rpc(c, admin, 'tasks/get', {'id': task['id']})['result']
    assert got['status']['state'] == 'working' and [f['parts'][0]['data']['fire']['n'] for f in _fires(got)] == [1]
    assert len(_fires(rpc(c, admin, 'tasks/get', {'id': task['id']})['result'])) == 1     # added once
    # the watch expires: the task completes with the number of fires
    store.update(K(wid), lambda w: dict(w, expires=time.time() - 1))
    got = rpc(c, admin, 'tasks/get', {'id': task['id']})['result']
    assert got['status']['state'] == 'completed'
    expired = [a for a in got['artifacts'] if a['name'] == 'watch expired'][0]['parts'][0]['data']
    assert expired == {'watch_id': wid, 'fired': True, 'fires': 1, 'state': 'expired'}


def test_each_mode_cancel_deletes_the_watch(app, cooldown_zero, monkeypatch):  # noqa: F811
    c, admin, _ = app
    monkeypatch.setenv('SAJHA_A2A_WATCHES_FIRE_MODE', 'each')
    task = _arm(c, admin, max_fires=5)
    out = rpc(c, admin, 'tasks/cancel', {'id': task['id']})['result']
    assert out['status']['state'] == 'canceled'
    from sajha.streams.watches import get_watch_service
    assert task['metadata']['sajha.watch_id'] not in {w['id'] for w in get_watch_service().admin_list()}
