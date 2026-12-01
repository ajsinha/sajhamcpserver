"""
SAJHA MCP Server — stream watches: "wake me when" over a stream (docs/architecture/Streaming Tools.md §6).
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A watch names a streaming tool and its arguments, a condition and what to do when it fires. It is a
durable record ``stream:watch:<id>`` with a TTL in the state store, so it survives the caller, the
connection and a worker restart. It keeps its topic alive (its source runs while the watch is
armed) and is evaluated on the worker that holds the topic's source lease, as events arrive.

Conditions (the policy condition grammar, sajha/policy/model.py, over a value):

* ``{"on": "event", "match": {...}}``    fires on an event whose data satisfies ``match``
* ``{"on": "digest", "window_seconds": W, "field": "$.x", "aggregate": "max", "match": {...}}``
  fires when the aggregate over the last W seconds satisfies ``match`` (``{"value": {...}}``)
* ``hold_seconds``: the condition must keep holding this long before it fires (digest only)

On a fire (each action optional, idempotent per fire): record the fire (bounded history), publish a
stream hint for the watch's resource ``sajha://streams/watches/<id>``, and, when
``streams.watches.workflow_handoff`` is on, start a workflow run as the watch's owner with an
idempotency key; a watch armed through ``/a2a`` also finishes its A2A task (sajha/a2a/watches.py).
``max_fires`` defaults to one; above one a cooldown of at least
``streams.watches.min_cooldown_seconds`` is required. A watch is a standing side effect, so its
tool (``sajha_stream_watch``) is not read-only.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from typing import Any, Dict, List, Optional

from sajha.streams import digest as digests
from sajha.streams import paths, settings

logger = logging.getLogger(__name__)

URI = 'sajha://streams/watches/'
STATES = ('armed', 'paused', 'fired', 'expired')


def _now() -> float:
    return time.time()


def K(wid: str = '') -> str:
    return f'stream:watch:{wid}'


def KF(wid: str) -> str:
    return f'stream:watchfires:{wid}'


class WatchService:
    def __init__(self, streams: Any):
        self.streams = streams
        self.store = streams.store
        self._lock = threading.Lock()
        self._held: Dict[str, float] = {}             # watch id -> since when its condition holds
        streams.event_listeners.append(self._on_events)
        streams.active_hooks.append(self._active_topics)

    # ── create / list / act ──────────────────────────────────────────

    def _caller(self):
        from sajha.observability.caller import current
        return current()

    def _parse_condition(self, cond: Any) -> Dict[str, Any]:
        from sajha.policy.model import parse_conditions
        from sajha.streams.service import StreamError
        if not isinstance(cond, dict):
            raise StreamError('condition: {on: event|digest, match: {...}} is required')
        on = cond.get('on') or 'event'
        if on not in ('event', 'digest'):
            raise StreamError("condition.on must be 'event' or 'digest'")
        try:
            parse_conditions(cond.get('match') or {}, 'condition.match')
        except Exception as e:
            raise StreamError(f'condition.match: {e}')
        if not cond.get('match'):
            raise StreamError('condition.match is required (e.g. {"magnitude": {"min": 6}})')
        out = {'on': on, 'match': cond['match']}
        if on == 'digest':
            agg = cond.get('aggregate') or 'max'
            if agg not in ('count', 'min', 'max', 'mean', 'sum', 'change', 'last', 'first', 'distinct'):
                raise StreamError(f'condition.aggregate {agg!r} is not supported')
            if agg != 'count' and not cond.get('field'):
                raise StreamError('condition.field is required for a digest condition')
            out.update(aggregate=agg, field=cond.get('field'),
                       window_seconds=max(1, int(cond.get('window_seconds') or 300)),
                       hold_seconds=max(0, int(cond.get('hold_seconds') or 0)))
        return out

    def create(self, args: Dict[str, Any]) -> Dict[str, Any]:
        from sajha.streams import gate, topics
        from sajha.streams.service import StreamError, topic_for
        if not gate.is_on() or not settings.get('watches.enabled'):
            raise StreamError('watches are switched off here (streams.watches.enabled)')
        caller = self._caller()
        tool_name = args.get('tool')
        tool = self.streams._tool(tool_name) if isinstance(tool_name, str) else None
        if tool is None:
            raise StreamError('tool: a streaming tool you can use is required (sajha_stream_list_sources)')
        block = self.streams.block_of(tool.name)
        why = self.streams._check_access(tool, block)
        if why:
            raise StreamError(why)
        targs = dict(args.get('arguments') or {})
        topic = topic_for(tool.name, block, targs)
        if not topics.enabled(topic.base):
            raise StreamError(f'the topic {topic.base} is not enabled')
        cond = self._parse_condition(args.get('condition'))
        owner = self.streams.owner()          # across a net: the net binding (sajha/net/integration/streams.py)
        mine = [w for w in self._all() if w.get('owner') == owner and w.get('state') in ('armed', 'paused')]
        if len(mine) >= settings.get('watches.max_per_user'):
            raise StreamError(f'you have {len(mine)} watches, the most allowed (streams.watches.max_per_user)')
        max_fires = max(1, int(args.get('max_fires') or 1))
        cooldown = int(args.get('cooldown_seconds') or 0)
        if max_fires > 1 and cooldown < settings.get('watches.min_cooldown_seconds'):
            raise StreamError(f'a watch that fires more than once needs cooldown_seconds of at least '
                              f'{settings.get("watches.min_cooldown_seconds")}')
        ttl = min(int(args.get('ttl_seconds') or settings.get('watches.max_ttl_seconds')),
                  settings.get('watches.max_ttl_seconds'))
        workflow = args.get('workflow')
        if workflow:
            if not settings.get('watches.workflow_handoff'):
                raise StreamError('starting a workflow from a watch is switched off (streams.watches.workflow_handoff)')
            if not isinstance(workflow, dict) or not workflow.get('name'):
                raise StreamError('workflow: {name, input?} is required to start a workflow')
            from sajha.workflows.service import get_service as _wf
            wsvc = _wf()
            wf = wsvc.store.get_workflow(workflow['name']) if wsvc is not None else None
            if not wf:
                raise StreamError(f'no workflow named {workflow["name"]!r}')
            if wf.get('owner') != caller.user_id and not caller.is_admin:
                raise StreamError('a watch may start only a workflow you own (or, as an administrator, any)')
        now = _now()
        wid = 'sw_' + secrets.token_urlsafe(10)
        rec = {'id': wid, 'owner': owner, 'roles': list(caller.roles or ()), 'tool': tool.name,
               'topic': topic.name, 'base': topic.base, 'args': topic.args, 'condition': cond,
               'state': 'armed', 'created': now, 'expires': now + ttl, 'fires': 0, 'max_fires': max_fires,
               'cooldown_seconds': cooldown, 'last_fire': None,
               'workflow': workflow or None, 'label': str(args.get('label') or '')[:200]}
        from sajha.streams.service import net_binding
        nb = net_binding()
        if nb:
            rec['net'] = dict(nb.get('record') or {})
        self.streams._touch_topic(topic)
        self.store.set(K(wid), rec, ttl=ttl + 3600)
        self.streams._audit('stream.watch.create', owner, {'id': wid, 'topic': topic.name, 'tool': tool.name},
                            'success', condition=cond, max_fires=max_fires, workflow=(workflow or {}).get('name'))
        self.streams.ensure_source(topic)
        out = {'watch_id': wid, 'state': 'armed', 'expires_at': int(now + ttl), 'resource': URI + wid,
               'how': 'Poll with sajha_stream_watch {action: "get", watch_id}; or subscribe to the resource.'}
        # Called as an MCP task (tasks extension): the task follows this watch's durable record until it
        # first fires, expires or is deleted (WatchTaskHandler below), on any worker and across restarts
        try:
            from sajha.core.mcp_tool_context import current_context
            tctx = current_context()
        except Exception:
            tctx = None
        a2a_task = getattr(tctx, 'a2a_task_id', None) if tctx is not None else None
        if a2a_task:
            # Called through /a2a: the A2A task stays working until the watch first fires
            # (sajha/a2a/watches.py), and tasks/cancel on it deletes the watch
            from sajha.a2a.watches import fire_mode
            mode = fire_mode()
            self.store.update(K(wid), lambda c: dict(c, a2a_task_id=a2a_task, a2a_fire_mode=mode)
                              if isinstance(c, dict) else None)
            tctx.a2a_watch_id = wid
            tctx.a2a_fire_mode = mode
            out['how'] = ('The A2A task completes when the watch first fires (tasks/get, tasks/resubscribe or a '
                          'push notification); tasks/cancel deletes the watch.') if mode == 'first' else \
                ('Each fire is an artifact of the A2A task (tasks/resubscribe or push notifications); it completes '
                 'at max_fires or when the watch expires; tasks/cancel deletes the watch.')
        elif tctx is not None and getattr(tctx, 'task_id', None):
            tctx.remote_task = {'kind': TASK_KIND, 'watch_id': wid, 'status': 'working',
                                'status_message': 'Watch armed; the task completes when it first fires'}
            out['how'] = 'Follow the task (tasks/get or notifications/tasks); tasks/cancel deletes the watch.'
            # the task may have been cancelled while this call ran (its coroutine is cancelled, this
            # thread is not): the watch remembers its task, and goes with it (here and in _active_topics)
            self.store.update(K(wid), lambda c: dict(c, task_id=tctx.task_id) if isinstance(c, dict) else None)
            if _task_cancelled(tctx.task_id):
                self._act(dict(rec, task_id=tctx.task_id), 'delete', rec['owner'])
        return out

    def _all(self) -> List[Dict[str, Any]]:
        return [w for _, w in self.store.scan(K()) if isinstance(w, dict) and 'id' in w]

    def _get_own(self, wid: Any) -> Dict[str, Any]:
        from sajha.streams.service import StreamError
        w = self.store.get(K(wid)) if isinstance(wid, str) and wid.startswith('sw_') else None
        if not isinstance(w, dict) or w.get('owner') != self.streams.owner():
            raise StreamError('unknown watch_id')
        return w

    def view(self, w: Dict[str, Any]) -> Dict[str, Any]:
        out = {k: w.get(k) for k in ('id', 'tool', 'topic', 'label', 'state', 'condition', 'fires', 'max_fires',
                                      'last_fire', 'created', 'expires', 'cooldown_seconds')}
        out['workflow'] = (w.get('workflow') or {}).get('name')
        if w.get('state') == 'armed' and _now() > float(w.get('expires') or 0):
            out['state'] = 'expired'
        return out

    def tool_call(self, args: Dict[str, Any]) -> Dict[str, Any]:
        self.streams.refuse_net()
        from sajha.streams.service import StreamError, net_binding
        nb = net_binding()
        if nb is not None and not nb.get('watches'):
            raise StreamError('watches are not offered across SAJHA Net here')
        action = args.get('action') or 'create'
        if action == 'create':
            return self.create(args)
        if action == 'list':
            me = self.streams.owner()
            if nb is not None:                 # the home follows its watches with this call: their recent fires too
                return {'watches': [dict(self.view(w), recent_fires=self.fires(w['id'])[-5:])
                                    for w in self._all() if w.get('owner') == me]}
            return {'watches': [self.view(w) for w in self._all() if w.get('owner') == me]}
        w = self._get_own(args.get('watch_id'))
        if action == 'get':
            return dict(self.view(w), recent_fires=self.fires(w['id'])[-5:])
        if action in ('pause', 'resume', 'delete'):
            return self._act(w, action, w['owner'])
        from sajha.streams.service import StreamError
        raise StreamError("action must be create, list, get, pause, resume or delete")

    def _act(self, w: Dict[str, Any], action: str, actor: str) -> Dict[str, Any]:
        wid = w['id']
        if action == 'delete':
            self.store.delete(K(wid))
            self.store.delete(KF(wid))
        else:
            new_state = 'paused' if action == 'pause' else 'armed'

            def fn(cur):
                if not isinstance(cur, dict):
                    return None
                if cur.get('state') in ('fired', 'expired') and new_state == 'armed':
                    return cur
                return dict(cur, state=new_state)
            self.store.update(K(wid), fn)
        self.streams._audit(f'stream.watch.{action}', actor, {'id': wid, 'topic': w.get('topic'), 'tool': w.get('tool')},
                            'success')
        return {'watch_id': wid, 'action': action, 'done': True}

    # administrators
    def admin_list(self) -> List[Dict[str, Any]]:
        return sorted((dict(self.view(w), owner=w.get('owner'), net=w.get('net')) for w in self._all()),
                      key=lambda w: w.get('created') or 0)

    def admin_action(self, wid: str, action: str, actor: str) -> Dict[str, Any]:
        w = self.store.get(K(wid))
        if not isinstance(w, dict):
            raise ValueError('no such watch')
        return self._act(w, action, actor)

    def fires(self, wid: str) -> List[Dict[str, Any]]:
        h = self.store.get(KF(wid))
        return list(h or []) if isinstance(h, list) else []

    # ── evaluation (on the source-lease holder) ──────────────────────

    def _active_topics(self):
        from sajha.streams.service import Topic
        now = _now()
        out = []
        for w in self._all():
            if w.get('task_id') and w.get('state') in ('armed', 'paused') and _task_cancelled(w['task_id']):
                self._act(w, 'delete', w.get('owner'))      # its MCP task was cancelled: the watch goes too
                continue
            if w.get('state') == 'armed' and now <= float(w.get('expires') or 0):
                out.append(Topic(w['topic'], w.get('base') or w['topic'], w['tool'], w.get('args') or {}))
        return out

    def _on_events(self, topic: Any, events: List[Dict[str, Any]]) -> None:
        now = _now()
        for w in self._all():
            if w.get('topic') != topic.name or w.get('state') != 'armed':
                continue
            if now > float(w.get('expires') or 0):
                self.store.update(K(w['id']), lambda c: dict(c, state='expired') if isinstance(c, dict) else None)
                if w.get('a2a_task_id'):
                    try:
                        from sajha.a2a.watches import on_expired
                        on_expired(dict(w, state='expired'))
                    except Exception as e:
                        logger.warning(f'watch {w["id"]}: A2A task {w["a2a_task_id"]} not finished: {e}')
                continue
            if w.get('last_fire') and now - float(w['last_fire']) < int(w.get('cooldown_seconds') or 0):
                continue
            try:
                hit = self._evaluate(w, topic, events)
            except Exception as e:
                logger.warning(f'watch {w["id"]}: {e}')
                continue
            if hit is not None:
                self._fire(w, hit)

    def _evaluate(self, w: Dict[str, Any], topic: Any, events: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        from sajha.policy.model import parse_conditions
        cond = w['condition']
        conds = parse_conditions(cond['match'], 'condition.match')

        def holds(target: Any) -> bool:
            t = target if isinstance(target, dict) else {'value': target}
            return all(c.failure(t, absent_ok=False) is None for c in conds)
        if cond['on'] == 'event':
            for ev in events:
                if holds(ev.get('data')):
                    return {'seq': ev.get('seq'), 'event': ev.get('data')}
            return None
        from sajha.streams import topics
        from sajha.streams.service import K as SK
        ret = topics.retention(topic.base, self.streams.block_of(topic.tool))
        since = _now() - cond['window_seconds']
        recent = [dict(e, seq=s) for s, at, e in self.store.log_read(SK.log(topic.name), 0, 10000,
                                                                     max_age=min(ret['max_age_seconds'],
                                                                                 cond['window_seconds']))
                  if at >= since]
        field = cond.get('field') or '$'
        agg = cond['aggregate']
        d = digests.digest(recent, {field: [agg]} if agg != 'count' else {field: ['count']})
        value = len(recent) if agg == 'count' else ((d.get('fields') or {}).get(field) or {}).get(agg)
        if value is None or not holds({'value': value}):
            self._held.pop(w['id'], None)
            return None
        hold = int(cond.get('hold_seconds') or 0)
        if hold:
            since_held = self._held.setdefault(w['id'], _now())
            if _now() - since_held < hold:
                return None
        self._held.pop(w['id'], None)
        return {'value': value, 'aggregate': agg, 'field': field, 'window_seconds': cond['window_seconds'],
                'events': len(recent), 'seq_range': d.get('seq_range')}

    def _fire(self, w: Dict[str, Any], hit: Dict[str, Any]) -> None:
        now = _now()
        fired = {}

        def fn(cur):
            if not isinstance(cur, dict) or cur.get('state') != 'armed':
                raise _Skip()
            if cur.get('last_fire') and now - float(cur['last_fire']) < int(cur.get('cooldown_seconds') or 0):
                raise _Skip()
            n = int(cur.get('fires') or 0) + 1
            new = dict(cur, fires=n, last_fire=now, state='fired' if n >= int(cur.get('max_fires') or 1) else 'armed')
            fired['n'] = n
            return new
        try:
            rec = self.store.update(K(w['id']), fn)
        except _Skip:
            return
        n = fired['n']
        entry = {'n': n, 'at': now, 'hit': _small(hit)}
        if rec.get('workflow') and settings.get('watches.workflow_handoff'):
            entry['workflow'] = self._start_workflow(rec, n, hit)
        hist = settings.get('watches.fire_history')
        self.store.update(KF(w['id']), lambda cur: ((cur if isinstance(cur, list) else []) + [entry])[-hist:],
                          ttl=float(rec.get('expires', now) - now) + 3600)
        from sajha.streams import metrics as M
        M.WATCH_FIRES.inc((rec.get('tool'),))
        self.streams._audit('stream.watch.fire', rec.get('owner'), {'id': rec['id'], 'topic': rec.get('topic'),
                                                                    'tool': rec.get('tool')}, 'success',
                            fire=n, workflow=entry.get('workflow'))
        if rec.get('a2a_task_id'):
            try:
                from sajha.a2a.watches import on_fire
                on_fire(rec, entry)
            except Exception as e:
                logger.warning(f'watch {rec["id"]}: A2A task {rec["a2a_task_id"]} not updated: {e}')
        if settings.get('hints.enabled'):
            try:
                from sajha.core.change_bus import RESOURCE_UPDATED, get_change_bus
                get_change_bus().publish(RESOURCE_UPDATED, URI + rec['id'])
            except Exception as e:
                logger.debug(f'watch hint: {e}')

    def _start_workflow(self, rec: Dict[str, Any], n: int, hit: Dict[str, Any]) -> Dict[str, Any]:
        try:
            from sajha.workflows.service import get_service as _wf
            svc = _wf()
            if svc is None:
                raise RuntimeError('workflows are not running here')
            wf = rec['workflow']
            payload = dict(wf.get('input') or {}, watch={'id': rec['id'], 'fire': n, 'topic': rec.get('topic'),
                                                          'hit': _small(hit)})
            run = svc.start_run(wf['name'], payload, trigger_type='event', trigger_id=rec['id'],
                                trigger_detail={'stream_watch': rec['id'], 'fire': n}, started_by=rec.get('owner'),
                                idempotency_key=f'stream-watch:{rec["id"]}:{n}')
            rid = run.get('id') if isinstance(run, dict) else getattr(run, 'id', None)
            return {'name': wf['name'], 'run_id': rid}
        except Exception as e:
            logger.warning(f'watch {rec["id"]}: workflow not started: {e}')
            return {'name': (rec.get('workflow') or {}).get('name'), 'error': str(e)[:300]}


class _Skip(Exception):
    pass


TASK_KIND = 'stream_watch'


def _task_cancelled(task_id: str) -> bool:
    """True when the MCP task of this id is recorded as cancelled (any worker's record)."""
    try:
        from sajha.core.mcp_tasks import get_task_store
        store = get_task_store()
        rec = store.records.get(store._prefix + task_id)
        return isinstance(rec, dict) and rec.get('status') == 'cancelled'
    except Exception:
        return False


def _call_result(payload: Dict[str, Any]) -> Dict[str, Any]:
    import json
    return {'content': [{'type': 'text', 'text': json.dumps(payload, default=str)}],
            'structuredContent': payload, 'isError': False}


class WatchTaskHandler:
    """Follows an MCP task that stands for a watch (``sajha/core/mcp_tasks.py`` remote handler, kind
    ``stream_watch``): the task is ``working`` while the watch is armed or paused, ``completed`` with the
    fire when it first fires (or with ``fired: false`` when it expires or reaches its end without one),
    and ``cancelled`` when the watch is deleted. ``tasks/cancel`` deletes the watch."""

    def _store(self):
        from sajha.core.state import get_state_store
        return get_state_store()

    def refresh(self, rec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        wid = (rec.get('remote') or {}).get('watch_id')
        w = self._store().get(K(wid)) if wid else None
        if not isinstance(w, dict):
            return {'status': 'cancelled', 'status_message': 'The watch was deleted'}
        fires = self._store().get(KF(wid)) or []
        if int(w.get('fires') or 0) >= 1 and fires:
            first = fires[0]
            return {'status': 'completed', 'status_message': 'The watch fired',
                    'result': _call_result({'watch_id': wid, 'fired': True, 'fire': first,
                                            'fires': int(w.get('fires') or 0), 'state': w.get('state')})}
        if w.get('state') == 'expired' or _now() > float(w.get('expires') or 0):
            return {'status': 'completed', 'status_message': 'The watch expired without firing',
                    'result': _call_result({'watch_id': wid, 'fired': False, 'state': 'expired'})}
        msg = 'Watch paused' if w.get('state') == 'paused' else 'Watch armed; waiting for its condition'
        return {'status': 'working', 'status_message': msg}

    def update(self, rec: Dict[str, Any], responses: Dict[str, Any]) -> None:
        raise ValueError('a watch task takes no input')

    def cancel(self, rec: Dict[str, Any]) -> None:
        wid = (rec.get('remote') or {}).get('watch_id')
        store = self._store()
        w = store.get(K(wid)) if wid else None
        store.delete(K(wid))
        store.delete(KF(wid))
        try:
            from sajha.streams.service import get_service
            get_service()._audit('stream.watch.delete', (w or {}).get('owner') or rec.get('owner'),
                                 {'id': wid, 'topic': (w or {}).get('topic'), 'tool': (w or {}).get('tool')},
                                 'success', via='tasks/cancel')
        except Exception:
            pass


def register_task_handler() -> None:
    from sajha.core.mcp_tasks import register_remote_handler
    register_remote_handler(TASK_KIND, WatchTaskHandler())


def _small(v: Any, limit: int = 2000) -> Any:
    import json
    text = json.dumps(v, default=str)
    return v if len(text) <= limit else {'_truncated': True, 'preview': text[:limit]}


_watch: Optional[WatchService] = None
_wlock = threading.Lock()


def get_watch_service() -> WatchService:
    global _watch
    register_task_handler()
    from sajha.streams.service import get_service
    svc = get_service()
    with _wlock:
        if _watch is None or _watch.streams is not svc:
            _watch = WatchService(svc)
    return _watch
