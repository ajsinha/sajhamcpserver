"""
SAJHA MCP Server — A2A push notifications (``tasks/pushNotificationConfig/*``).
Copyright All rights Reserved 2025-2030, Ashutosh Sinha

A caller registers a ``PushNotificationConfig`` (url, token, authentication) for one of its tasks.
When the task's state moves, SAJHA POSTs the A2A ``Task`` to each registered URL:

* ``X-A2A-Notification-Token``: the config's token (SAJHA makes one when the caller gave none, and
  returns it from ``set``);
* ``Authorization``: from ``authentication`` (``Bearer`` or ``Basic`` with its ``credentials``);
* ``X-Sajha-Timestamp`` and ``X-Sajha-Signature: sha256=HMAC-SHA256(token, timestamp + "." + body)``,
  the scheme of workflow webhooks (sajha/workflows/service.py ``WorkflowService.sign``), and
  ``X-Sajha-Delivery`` (one id per notification, the same on every retry).

Configs live in the state store (``a2a:push:<task id>``), so every worker sees them; each is owned by
the caller that set it, and only that caller lists, reads or deletes it. Delivery runs on a small
thread pool, off the request path, through the outbound fetch guard (sajha/core/outbound.py), with
private addresses refused as well unless ``a2a.push.allow_private_networks``. A failed attempt
(network error, 408, 429 or 5xx) is retried with exponential backoff up to ``a2a.push.max_attempts``;
every attempt is audited (``a2a.push.attempt``) and counted (``sajha_a2a_push_deliveries_total``).

**Durable retries** (``a2a.push.durable_retries``, on by default). The first attempt runs on the
thread pool; a retry is not a sleeping thread but a record in the state store
(``a2a:pushq:<delivery id>``: task, config id, body, the next attempt and when it is due), so it
survives the worker that queued it. Every worker runs a small sweeper (every
``a2a.push.sweep_seconds``) that claims due records with an atomic update on the record itself
(holder and lease, the lease ``a2a.push.timeout_seconds`` plus 30 s), so exactly one worker makes each
attempt; a worker that stops mid-attempt leaves a lease that expires, and another worker makes the
attempt again with the same ``X-Sajha-Delivery`` id (at-least-once: a receiver deduplicates on it). The
queue is bounded (``a2a.push.queue_max`` records; past it a retry is dropped and counted ``failed``)
and every record expires after ``a2a.push.queue_ttl_seconds``. The config is read again at each
attempt, so a config deleted meanwhile is not called. With durable retries off, a retry waits on its
thread, and a worker that stops while a delivery is waiting for its retry drops that retry.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import json
import logging
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from sajha.observability import metrics as _m

logger = logging.getLogger(__name__)

KEY = 'a2a:push:'
AGENT = 'sajha-a2a-push'
DELIVERIES = _m.Counter(_m.REGISTRY, 'sajha_a2a_push_deliveries_total',
                        'A2A push notifications, by outcome (delivered, failed: every attempt failed, '
                        'refused: the URL is not allowed).', ('outcome',))
ATTEMPTS = _m.Counter(_m.REGISTRY, 'sajha_a2a_push_attempts_total',
                      'A2A push notification HTTP attempts, by result (ok, retry, error).', ('result',))


class PushError(ValueError):
    pass


# ── settings (read live) ─────────────────────────────────────────────

def enabled() -> bool:
    from sajha.core.config import _bool
    return _bool('a2a.push.enabled', False)


def _int(key: str, default: int) -> int:
    from sajha.core.config import _int as gi
    return gi(key, default)


def _float(key: str, default: float) -> float:
    from sajha.core.config import _float as gf
    return gf(key, default)


def max_attempts() -> int:
    return max(1, _int('a2a.push.max_attempts', 4))


def backoff_seconds() -> float:
    return max(0.0, _float('a2a.push.backoff_seconds', 2.0))


def timeout_seconds() -> float:
    return max(1.0, _float('a2a.push.timeout_seconds', 10.0))


def max_configs() -> int:
    return max(1, _int('a2a.push.max_configs_per_task', 5))


def durable() -> bool:
    from sajha.core.config import _bool
    return _bool('a2a.push.durable_retries', True)


def queue_max() -> int:
    return max(1, _int('a2a.push.queue_max', 1000))


def queue_ttl() -> float:
    return max(60.0, _float('a2a.push.queue_ttl_seconds', 86400.0))


def sweep_seconds() -> float:
    return max(0.2, _float('a2a.push.sweep_seconds', 1.0))


def allow_private() -> bool:
    from sajha.core.config import _bool
    return _bool('a2a.push.allow_private_networks', False)


def _store():
    from sajha.core.state import get_state_store
    return get_state_store()


# ── URL check ───────────────────────────────────────────────────────

def check_url(url: Any) -> str:
    """The URL when SAJHA may POST to it, else PushError. The outbound guard's rules (loopback,
    metadata and reserved addresses always refused, ``tools.outbound.exempt_hosts`` exempt), and
    private addresses refused too unless ``a2a.push.allow_private_networks``."""
    from sajha.core import outbound
    if not isinstance(url, str) or not url.strip():
        raise PushError('pushNotificationConfig.url is required')
    url = url.strip()
    try:
        host, port, _ = outbound.vet(url)
    except (outbound.Refused, outbound.FetchError) as e:
        raise PushError(str(e))
    if allow_private():
        return url
    patterns, networks = outbound.exempt_entries()
    if any(fnmatch.fnmatchcase(host, p) for p in patterns):
        return url
    try:
        addrs = outbound.resolve(host, port)
    except outbound.FetchError as e:
        raise PushError(str(e))
    for a in addrs:
        ip = ipaddress.ip_address(a)
        if any(ip.version == n.version and ip in n for n in networks):
            continue
        if outbound.blocked_reason(ip, True):
            raise PushError(f'refused: {outbound.safe_url(url)} resolves to a private address; '
                            f'see a2a.push.allow_private_networks and tools.outbound.exempt_hosts')
    return url


# ── configs ─────────────────────────────────────────────────────────

def _public(task_id: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """A ``TaskPushNotificationConfig`` as returned to its owner (credentials are never echoed)."""
    pc = {'id': cfg['id'], 'url': cfg['url']}
    if cfg.get('token'):
        pc['token'] = cfg['token']
    auth = cfg.get('authentication')
    if isinstance(auth, dict):
        pc['authentication'] = {'schemes': list(auth.get('schemes') or [])}
    return {'taskId': task_id, 'pushNotificationConfig': pc}


def set_config(task_id: str, owner: str, config: Any) -> Dict[str, Any]:
    if not enabled():
        raise PushError('push notifications are switched off here (a2a.push.enabled)')
    if not isinstance(config, dict):
        raise PushError('pushNotificationConfig must be an object with a url')
    url = check_url(config.get('url'))
    token = config.get('token')
    if token is not None and not isinstance(token, str):
        raise PushError('pushNotificationConfig.token must be a string')
    auth = config.get('authentication')
    if auth is not None:
        if not isinstance(auth, dict) or not isinstance(auth.get('schemes'), list) \
                or not all(isinstance(s, str) for s in auth['schemes']):
            raise PushError('pushNotificationConfig.authentication needs schemes: [string]')
        if auth.get('credentials') is not None and not isinstance(auth['credentials'], str):
            raise PushError('pushNotificationConfig.authentication.credentials must be a string')
        auth = {'schemes': list(auth['schemes']), 'credentials': auth.get('credentials')}
    cid = config.get('id') if isinstance(config.get('id'), str) and config.get('id') else uuid.uuid4().hex
    rec = {'id': cid[:100], 'url': url, 'token': token or secrets.token_urlsafe(24), 'authentication': auth,
           'owner': owner, 'created': time.time()}
    limit = max_configs()

    def fn(cur):
        cur = dict(cur) if isinstance(cur, dict) else {}
        other = cur.get(rec['id'])
        if isinstance(other, dict) and other.get('owner') != owner:
            raise PushError('a push notification config with this id exists')
        if rec['id'] not in cur and len(cur) >= limit:
            raise PushError(f'a task takes at most {limit} push notification configs '
                            f'(a2a.push.max_configs_per_task)')
        cur[rec['id']] = rec
        return cur
    from sajha.a2a.tasks import EVENTS_TTL
    _store().update(KEY + task_id, fn, ttl=EVENTS_TTL)
    _audit('a2a.push.config.set', owner, task_id, rec['id'], 'success', url=_safe(url))
    return _public(task_id, rec)


def _configs(task_id: str) -> Dict[str, Dict[str, Any]]:
    cur = _store().get(KEY + task_id)
    return {k: v for k, v in cur.items() if isinstance(v, dict)} if isinstance(cur, dict) else {}


def list_configs(task_id: str, owner: str) -> List[Dict[str, Any]]:
    return [_public(task_id, c) for c in sorted(_configs(task_id).values(), key=lambda c: c.get('created') or 0)
            if c.get('owner') == owner]


def get_config(task_id: str, owner: str, config_id: Optional[str]) -> Dict[str, Any]:
    mine = [c for c in _configs(task_id).values() if c.get('owner') == owner]
    if config_id:
        mine = [c for c in mine if c['id'] == config_id]
    if not mine:
        raise PushError('no push notification config for this task')
    return _public(task_id, sorted(mine, key=lambda c: c.get('created') or 0)[0])


def delete_config(task_id: str, owner: str, config_id: Any) -> None:
    if not isinstance(config_id, str) or not config_id:
        raise PushError('pushNotificationConfigId is required')

    def fn(cur):
        cur = dict(cur) if isinstance(cur, dict) else {}
        c = cur.get(config_id)
        if not isinstance(c, dict) or c.get('owner') != owner:
            raise PushError('no push notification config with this id for this task')
        cur.pop(config_id)
        return cur
    _store().update(KEY + task_id, fn)
    _audit('a2a.push.config.delete', owner, task_id, config_id, 'success')


# ── delivery ────────────────────────────────────────────────────────

_pool: Optional[ThreadPoolExecutor] = None
_pool_lock = threading.Lock()


def _executor() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=max(1, _int('a2a.push.workers', 4)),
                                       thread_name_prefix='a2a-push')
        return _pool


def notify(task) -> int:
    """Queue a notification of ``task`` (its current Task) to each of its configs; the number queued."""
    if not enabled():
        return 0
    configs = list(_configs(task.id).values())
    if not configs:
        return 0
    from sajha.a2a.tasks import view
    body = json.dumps(view(task), default=str).encode('utf-8')
    for cfg in configs:
        _executor().submit(deliver_durable if durable() else deliver, task.id, cfg, body)
    return len(configs)


def sign(token: str, timestamp: str, body: bytes) -> str:
    from sajha.workflows.service import WorkflowService
    return WorkflowService.sign(token, timestamp, body)


def _headers(cfg: Dict[str, Any], body: bytes, delivery: str) -> Dict[str, str]:
    ts = str(int(time.time()))
    h = {'Content-Type': 'application/json', 'User-Agent': AGENT,
         'X-A2A-Notification-Token': cfg['token'], 'X-Sajha-Timestamp': ts,
         'X-Sajha-Signature': sign(cfg['token'], ts, body), 'X-Sajha-Delivery': delivery}
    auth = cfg.get('authentication') or {}
    schemes = [s.lower() for s in auth.get('schemes') or []]
    if auth.get('credentials'):
        if 'bearer' in schemes:
            h['Authorization'] = f'Bearer {auth["credentials"]}'
        elif 'basic' in schemes:
            h['Authorization'] = f'Basic {auth["credentials"]}'
    return h


def attempt(task_id: str, cfg: Dict[str, Any], body: bytes, delivery: str, n: int) -> str:
    """One POST of a notification: ``ok``, ``retry`` (a retryable failure and attempts remain),
    ``error`` (not retryable, or the last attempt) or ``refused`` (the URL is not allowed). Audited and
    counted; the final outcome (delivered, failed, refused) is the caller's to count."""
    from sajha.core import outbound
    try:
        url = check_url(cfg.get('url'))
    except PushError as e:
        _audit('a2a.push.attempt', cfg.get('owner'), task_id, cfg.get('id'), 'denied', attempt=n,
               url=_safe(cfg.get('url')), error=str(e)[:300], delivery=delivery)
        return 'refused'
    status, error = None, None
    try:
        r = outbound.request('POST', url, headers=_headers(cfg, body, delivery), data=body,
                             timeout=timeout_seconds(), max_bytes=64 * 1024)
        status = r.status_code
    except Exception as e:
        error = str(e)[:300]
    ok = status is not None and 200 <= status < 300
    retry = not ok and (status is None or status in (408, 429) or status >= 500) and n < max_attempts()
    ATTEMPTS.inc(('ok' if ok else 'retry' if retry else 'error',))
    _audit('a2a.push.attempt', cfg.get('owner'), task_id, cfg.get('id'), 'success' if ok else 'error',
           attempt=n, status=status, error=error, url=_safe(url), delivery=delivery)
    return 'ok' if ok else 'retry' if retry else 'error'


def _final(outcome: str, task_id: str, cfg: Dict[str, Any]) -> bool:
    if outcome == 'ok':
        DELIVERIES.inc(('delivered',))
        return True
    DELIVERIES.inc(('refused' if outcome == 'refused' else 'failed',))
    if outcome != 'refused':
        logger.warning(f'a2a push for task {task_id} to {_safe(cfg.get("url"))} failed')
    return False


def deliver(task_id: str, cfg: Dict[str, Any], body: bytes, sleep=time.sleep) -> bool:
    """POST one notification, retrying on this thread; True when delivered. Runs on the push thread
    pool when durable retries are off."""
    delivery = uuid.uuid4().hex
    n = 1
    while True:
        outcome = attempt(task_id, cfg, body, delivery, n)
        if outcome != 'retry':
            return _final(outcome, task_id, cfg)
        sleep(backoff_seconds() * (2 ** (n - 1)))
        n += 1


# ── durable retries (the queue in the state store) ─────────────────

QKEY = 'a2a:pushq:'


class _NotMine(Exception):
    pass


def _lease_seconds() -> float:
    return timeout_seconds() + 30.0


def deliver_durable(task_id: str, cfg: Dict[str, Any], body: bytes) -> Optional[bool]:
    """The first attempt now; a retry goes to the queue. True delivered, False failed, None queued."""
    delivery = uuid.uuid4().hex
    outcome = attempt(task_id, cfg, body, delivery, 1)
    if outcome != 'retry':
        return _final(outcome, task_id, cfg)
    return None if enqueue(task_id, cfg, body, delivery, 2) else _final('error', task_id, cfg)


def enqueue(task_id: str, cfg: Dict[str, Any], body: bytes, delivery: str, n: int,
            now: Optional[float] = None) -> bool:
    """Queue attempt ``n`` of a notification, due after its backoff; False when the queue is full."""
    store = _store()
    count = store.count(QKEY)
    if count is None:
        count = sum(1 for _ in store.scan(QKEY))
    if count >= queue_max():
        logger.warning(f'a2a push queue is full (a2a.push.queue_max); a retry for task {task_id} is dropped')
        return False
    now = time.time() if now is None else now
    rec = {'task_id': task_id, 'config_id': cfg.get('id'), 'owner': cfg.get('owner'),
           'body': body.decode('utf-8'), 'delivery': delivery, 'attempt': int(n),
           'due': now + backoff_seconds() * (2 ** (n - 2)), 'queued': now, 'holder': None, 'lease_until': 0}
    store.set(QKEY + delivery, rec, ttl=queue_ttl())
    ensure_sweeper()
    return True


def _claim(key: str, holder: str, now: float) -> Optional[Dict[str, Any]]:
    """Take a due record for one attempt (atomic: exactly one worker gets it); None when not due or held."""
    def fn(cur):
        if not isinstance(cur, dict):
            raise _NotMine()
        if float(cur.get('due') or 0) > now:
            raise _NotMine()
        if cur.get('holder') and float(cur.get('lease_until') or 0) > now:
            raise _NotMine()
        return dict(cur, holder=holder, lease_until=now + _lease_seconds())
    try:
        return _store().update(key, fn)
    except _NotMine:
        return None


def _settle(key: str, holder: str, outcome: str, rec: Dict[str, Any], now: float) -> None:
    """After an attempt: delete the record, or (a retry) schedule the next attempt; only while held."""
    nxt = int(rec.get('attempt') or 1) + 1

    def fn(cur):
        if not isinstance(cur, dict) or cur.get('holder') != holder:
            raise _NotMine()                    # the lease ran out and another worker took it
        if outcome != 'retry':
            return None
        return dict(cur, attempt=nxt, due=now + backoff_seconds() * (2 ** (nxt - 2)), holder=None, lease_until=0)
    try:
        _store().update(key, fn)
    except _NotMine:
        pass


def sweep(holder: Optional[str] = None, now: Optional[float] = None) -> int:
    """Make every due queued attempt this worker can claim; the number of attempts made."""
    if not enabled():
        return 0
    if holder is None:
        from sajha.core.state import WORKER_ID
        holder = WORKER_ID
    made = 0
    for key, rec in list(_store().scan(QKEY)):
        t = time.time() if now is None else now
        if not isinstance(rec, dict) or float(rec.get('due') or 0) > t:
            continue
        claimed = _claim(key, holder, t)
        if claimed is None:
            continue
        task_id = claimed.get('task_id') or ''
        cfg = _configs(task_id).get(claimed.get('config_id') or '')
        if cfg is None:                         # the config (or the task's configs) went away: nobody to call
            _settle(key, holder, 'gone', claimed, t)
            continue
        outcome = attempt(task_id, cfg, str(claimed.get('body') or '').encode('utf-8'),
                          claimed.get('delivery') or uuid.uuid4().hex, int(claimed.get('attempt') or 2))
        made += 1
        _settle(key, holder, outcome, claimed, time.time() if now is None else now)
        if outcome != 'retry':
            _final(outcome, task_id, cfg)
    return made


def queued() -> List[Dict[str, Any]]:
    """The queued retries (without their bodies), for tests and the console."""
    return [{k: v for k, v in rec.items() if k != 'body'} for _, rec in _store().scan(QKEY) if isinstance(rec, dict)]


_sweeper: Optional[threading.Thread] = None
_sweeper_stop = threading.Event()


def ensure_sweeper() -> bool:
    """Start this worker's sweeper thread (idempotent); True when it runs."""
    global _sweeper
    if not (enabled() and durable()):
        return False
    with _pool_lock:
        if _sweeper is not None and _sweeper.is_alive():
            return True
        _sweeper_stop.clear()
        _sweeper = threading.Thread(target=_sweep_loop, name='a2a-push-retries', daemon=True)
        _sweeper.start()
    return True


def _sweep_loop() -> None:
    while not _sweeper_stop.wait(sweep_seconds()):
        try:
            sweep()
        except Exception as e:
            logger.warning(f'a2a push retries: {e}')


def shutdown() -> None:
    """Stop this worker's sweeper (queued retries stay in the store for the other workers)."""
    global _sweeper
    _sweeper_stop.set()
    t = _sweeper
    if t is not None:
        t.join(timeout=5)
    _sweeper = None


def _safe(url: Any) -> str:
    try:
        p = urlsplit(str(url or ''))
        return f'{p.scheme}://{p.netloc.rsplit("@", 1)[-1]}{p.path}'
    except ValueError:
        return '<url>'


def _audit(event: str, owner: Optional[str], task_id: str, config_id: Optional[str], outcome: str,
           **details) -> None:
    try:
        from sajha import audit
        audit.record(event, actor={'user': owner or ''},
                     resource={'type': 'a2a_task', 'id': task_id, 'push_config': config_id},
                     outcome=outcome, details=details)
    except Exception as e:
        logger.debug(f'a2a push audit: {e}')
