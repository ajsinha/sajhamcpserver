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
A worker that stops while a delivery is waiting for its retry drops that retry.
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
        _executor().submit(deliver, task.id, cfg, body)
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


def deliver(task_id: str, cfg: Dict[str, Any], body: bytes, sleep=time.sleep) -> bool:
    """POST one notification, retrying; True when delivered. Runs on the push thread pool."""
    from sajha.core import outbound
    delivery = uuid.uuid4().hex
    attempts = max_attempts()
    try:
        url = check_url(cfg.get('url'))
    except PushError as e:
        DELIVERIES.inc(('refused',))
        _audit('a2a.push.attempt', cfg.get('owner'), task_id, cfg.get('id'), 'denied', attempt=1,
               url=_safe(cfg.get('url')), error=str(e)[:300], delivery=delivery)
        return False
    for n in range(1, attempts + 1):
        status, error = None, None
        try:
            r = outbound.request('POST', url, headers=_headers(cfg, body, delivery), data=body,
                                 timeout=timeout_seconds(), max_bytes=64 * 1024)
            status = r.status_code
        except Exception as e:
            error = str(e)[:300]
        ok = status is not None and 200 <= status < 300
        retry = not ok and (status is None or status in (408, 429) or status >= 500) and n < attempts
        ATTEMPTS.inc(('ok' if ok else 'retry' if retry else 'error',))
        _audit('a2a.push.attempt', cfg.get('owner'), task_id, cfg.get('id'), 'success' if ok else 'error',
               attempt=n, status=status, error=error, url=_safe(url), delivery=delivery)
        if ok:
            DELIVERIES.inc(('delivered',))
            return True
        if not retry:
            break
        sleep(backoff_seconds() * (2 ** (n - 1)))
    DELIVERIES.inc(('failed',))
    logger.warning(f'a2a push for task {task_id} to {_safe(url)} failed')
    return False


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
