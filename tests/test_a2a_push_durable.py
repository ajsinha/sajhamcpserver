# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
A2A push retries through the state store (sajha/a2a/push.py, ``a2a.push.durable_retries``): a retry is
a queued record claimed by exactly one worker when due, so it survives the worker that queued it
(simulated: worker A queues or claims and stops; worker B makes the attempt). Bounded, expiring, and
the config is read again at each attempt. Runs on every state backend available here.
"""

import json
import tempfile
import threading
import time

import pytest

from sajha.core import state as state_mod
from tests.test_a2a_push import Receiver
from tests.test_state_store import _make

ENV = {'SAJHA_A2A_PUSH_ENABLED': 'true', 'SAJHA_A2A_PUSH_BACKOFF_SECONDS': '1',
       'SAJHA_A2A_PUSH_MAX_ATTEMPTS': '3', 'SAJHA_A2A_PUSH_TIMEOUT_SECONDS': '5',
       'SAJHA_TOOLS_OUTBOUND_EXEMPT_HOSTS': '127.0.0.1', 'SAJHA_A2A_PUSH_SWEEP_SECONDS': '3600'}


@pytest.fixture(params=['memory', 'fakeredis', 'redis', 'database'])
def store(request, monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    with tempfile.TemporaryDirectory() as tmp:
        s = _make(request.param, tmp)
        state_mod.set_state_store(s)
        yield s
        from sajha.a2a import push
        push.shutdown()
        state_mod.set_state_store(None)
        try:
            s.delete_prefix('')
        finally:
            s.close()


@pytest.fixture
def hook():
    r = Receiver()
    yield r
    r.close()


def _config(store, hook, task='t1', cid='c1'):
    from sajha.a2a import push
    cfg = {'id': cid, 'url': hook.url, 'token': 'tok', 'owner': 'alice', 'authentication': None, 'created': 1}
    store.set(push.KEY + task, {cid: cfg})
    return cfg


BODY = json.dumps({'kind': 'task', 'id': 't1', 'status': {'state': 'completed'}}).encode()


def test_a_failed_first_attempt_is_queued_and_delivered_when_due(store, hook):
    from sajha.a2a import push
    cfg = _config(store, hook)
    hook.statuses = [503]
    assert push.deliver_durable('t1', cfg, BODY) is None          # queued, not sleeping on a thread
    q = push.queued()
    assert len(q) == 1 and q[0]['attempt'] == 2 and q[0]['task_id'] == 't1' and 'body' not in q[0]
    assert push.sweep('w1') == 0                                    # not due yet (backoff)
    assert push.sweep('w1', now=time.time() + 5) == 1
    assert push.queued() == []
    assert len(hook.calls) == 2 and hook.calls[1]['body'] == BODY
    assert len({c['headers']['x-sajha-delivery'] for c in hook.calls}) == 1   # one notification


def test_a_retry_survives_the_worker_that_queued_it(store, hook):
    """Worker A queues a retry and stops; worker B (another holder, same store) delivers it."""
    from sajha.a2a import push
    cfg = _config(store, hook)
    hook.statuses = [500]
    push.deliver_durable('t1', cfg, BODY)                           # worker A
    push.shutdown()                                                 # A stops: its thread and memory are gone
    assert push.sweep('worker-B', now=time.time() + 5) == 1
    assert len(hook.calls) == 2 and push.queued() == []


def test_a_worker_that_stops_mid_attempt_leaves_a_lease_another_takes_over(store, hook):
    from sajha.a2a import push
    cfg = _config(store, hook)
    hook.statuses = [500]
    push.deliver_durable('t1', cfg, BODY)
    later = time.time() + 5
    key = push.QKEY + push.queued()[0]['delivery']
    assert push._claim(key, 'worker-A', later) is not None            # A claims, then dies before settling
    assert push.sweep('worker-B', now=later) == 0                     # held: B leaves it alone
    assert push.sweep('worker-B', now=later + push._lease_seconds() + 1) == 1   # A's lease ran out
    assert push.queued() == []
    push._settle(key, 'worker-A', 'ok', {'attempt': 2}, later)        # A's late settle changes nothing
    assert push.queued() == [] and len(hook.calls) == 2


def test_exactly_one_worker_makes_each_attempt(store, hook):
    from sajha.a2a import push
    cfg = _config(store, hook)
    hook.statuses = [500]
    push.deliver_durable('t1', cfg, BODY)
    later = time.time() + 5
    made = []
    threads = [threading.Thread(target=lambda h=h: made.append(push.sweep(h, now=later))) for h in ('A', 'B', 'C', 'D')]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert sum(made) == 1 and len(hook.calls) == 2


def test_retries_end_after_max_attempts(store, hook):
    from sajha.a2a import push
    cfg = _config(store, hook)
    hook.statuses = [500, 500, 500, 500]
    push.deliver_durable('t1', cfg, BODY)
    t = time.time()
    assert push.sweep('w', now=t + 5) == 1 and push.queued()[0]['attempt'] == 3
    assert push.sweep('w', now=t + 5) == 0                            # the next one waits its backoff
    assert push.sweep('w', now=t + 60) == 1
    assert push.queued() == [] and len(hook.calls) == 3               # max_attempts


def test_the_queue_is_bounded_and_a_deleted_config_is_not_called(store, hook, monkeypatch):
    from sajha.a2a import push
    cfg = _config(store, hook)
    monkeypatch.setenv('SAJHA_A2A_PUSH_QUEUE_MAX', '1')
    assert push.enqueue('t1', cfg, BODY, 'd1', 2) is True
    assert push.enqueue('t1', cfg, BODY, 'd2', 2) is False             # full
    store.delete(push.KEY + 't1')                                       # the caller deleted its config
    assert push.sweep('w', now=time.time() + 5) == 0
    assert push.queued() == [] and hook.calls == []


def test_the_sweeper_thread_delivers(store, hook, monkeypatch):
    from sajha.a2a import push
    monkeypatch.setenv('SAJHA_A2A_PUSH_SWEEP_SECONDS', '0.2')
    monkeypatch.setenv('SAJHA_A2A_PUSH_BACKOFF_SECONDS', '0')
    cfg = _config(store, hook)
    hook.statuses = [500]
    push.deliver_durable('t1', cfg, BODY)                               # queues and starts the sweeper
    assert hook.wait(lambda c: True, timeout=10) and len(hook.wait(lambda c: True)) >= 1
    end = time.time() + 10
    while time.time() < end and len(hook.calls) < 2:
        time.sleep(0.05)
    assert len(hook.calls) == 2 and push.queued() == []


def test_switched_off_retries_wait_on_the_thread(store, hook, monkeypatch):
    from sajha.a2a import push
    monkeypatch.setenv('SAJHA_A2A_PUSH_DURABLE_RETRIES', 'false')
    monkeypatch.setenv('SAJHA_A2A_PUSH_BACKOFF_SECONDS', '0')
    assert push.durable() is False and push.ensure_sweeper() is False
    _config(store, hook)
    hook.statuses = [500]

    class T:
        id = 't1'
    import sajha.a2a.tasks as tasks
    monkeypatch.setattr(tasks, 'view', lambda t: {'kind': 'task', 'id': t.id})
    assert push.notify(T()) == 1
    end = time.time() + 10
    while time.time() < end and len(hook.calls) < 2:
        time.sleep(0.05)
    assert len(hook.calls) == 2 and push.queued() == []
