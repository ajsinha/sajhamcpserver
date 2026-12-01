"""
SAJHA MCP Server — A2A task records, their protocol shape and their event log.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

An A2A task is a row of ``a2a_tasks`` (sajha/db/models). Everything that changes one goes through
:func:`change`, which saves the row in its own short database session (any worker, any thread),
appends the A2A streaming events to the task's event log in the state store and, when the task's
state moved, hands the Task to push delivery (sajha/a2a/push.py).

The event log (``a2a:events:<task id>``) is a bounded list in the state store, so it works on every
backend and every worker; each append wakes the followers of the task through the change bus (a
``TASK`` event keyed ``a2a:<task id>``, relayed to other workers by a shared store). ``message/stream``
and ``tasks/resubscribe`` (sajha/routes/a2a_routes.py) follow it.

Shapes follow the A2A specification version in :data:`PROTOCOL_VERSION`. The legacy ``tasks/send``
fields (``sessionId``, a part's ``type``) are kept alongside for older clients.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = '0.3.0'
TERMINAL = ('completed', 'failed', 'cancelled', 'rejected')
EVENTS_KEY = 'a2a:events:'
MAX_EVENTS = 200
EVENTS_TTL = 24 * 3600


def wake_key(task_id: str) -> str:
    """The change-bus key that wakes the followers of a task's event log."""
    return 'a2a:' + task_id


def spec_state(state: str) -> str:
    """The stored state as the A2A ``TaskState`` (the specification spells it ``canceled``)."""
    return 'canceled' if state == 'cancelled' else (state or 'unknown')


def text_part(text: str) -> Dict[str, Any]:
    return {'kind': 'text', 'type': 'text', 'text': text}


def data_part(data: Any) -> Dict[str, Any]:
    return {'kind': 'data', 'type': 'data', 'data': data}


def _iso(dt: Optional[datetime]) -> str:
    dt = dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.isoformat() + 'Z'
    return dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat() + 'Z'


def _meta(task) -> Dict[str, Any]:
    try:
        m = json.loads(task.metadata_json or '{}')
        return m if isinstance(m, dict) else {}
    except (TypeError, ValueError):
        return {}


def _artifacts(task) -> List[Dict[str, Any]]:
    try:
        arts = json.loads(task.output_artifacts or '[]')
    except (TypeError, ValueError):
        return []
    out = []
    for i, a in enumerate(arts if isinstance(arts, list) else []):
        if isinstance(a, dict):
            a = dict(a)
            a.setdefault('artifactId', f'{task.id}-{i}')
            out.append(a)
    return out


def context_id(task) -> str:
    return task.session_id or task.id


def view(task) -> Dict[str, Any]:
    """The A2A ``Task`` of a record (also what a push notification carries)."""
    status: Dict[str, Any] = {'state': spec_state(task.state), 'timestamp': _iso(task.updated_at or task.created_at)}
    if task.error_message:
        status['message'] = {'kind': 'message', 'role': 'agent', 'messageId': f'{task.id}-status',
                             'taskId': task.id, 'contextId': context_id(task),
                             'parts': [text_part(task.error_message)]}
    out = {'kind': 'task', 'id': task.id, 'contextId': context_id(task), 'sessionId': task.session_id,
           'status': status}
    arts = _artifacts(task)
    if arts:
        out['artifacts'] = arts
    watch = _meta(task).get('watch_id')
    if watch:
        out['metadata'] = {'sajha.watch_id': watch}
    return out


def status_event(task, final: bool, message: Optional[str] = None) -> Dict[str, Any]:
    status = view(task)['status']
    if message:
        status = dict(status, message={'kind': 'message', 'role': 'agent', 'messageId': uuid.uuid4().hex,
                                       'taskId': task.id, 'contextId': context_id(task),
                                       'parts': [text_part(message)]})
    return {'kind': 'status-update', 'taskId': task.id, 'contextId': context_id(task), 'status': status,
            'final': bool(final)}


def artifact_event(task, artifact: Dict[str, Any]) -> Dict[str, Any]:
    return {'kind': 'artifact-update', 'taskId': task.id, 'contextId': context_id(task), 'artifact': artifact,
            'append': False, 'lastChunk': True}


# ── the event log ───────────────────────────────────────────────────

def _store():
    from sajha.core.state import get_state_store
    return get_state_store()


def append_events(task_id: str, events: List[Dict[str, Any]], state: Optional[str] = None) -> Tuple[int, Optional[str]]:
    """Append events to a task's log; returns (last sequence number, the state recorded before)."""
    before: Dict[str, Any] = {}

    def fn(cur):
        cur = cur if isinstance(cur, dict) else {'seq': 0, 'events': [], 'state': None}
        before['state'] = cur.get('state')
        seq = int(cur.get('seq') or 0)
        evs = list(cur.get('events') or [])
        for e in events:
            seq += 1
            evs.append([seq, e])
        return {'seq': seq, 'events': evs[-MAX_EVENTS:], 'state': state or cur.get('state')}
    rec = _store().update(EVENTS_KEY + task_id, fn, ttl=EVENTS_TTL)
    try:
        from sajha.core.change_bus import get_change_bus
        get_change_bus().task_changed(wake_key(task_id))
    except Exception as e:
        logger.debug(f'a2a wake: {e}')
    return int((rec or {}).get('seq') or 0), before.get('state')


def read_events(task_id: str, after: int) -> Tuple[List[Tuple[int, Dict[str, Any]]], int]:
    """Events after ``after`` (oldest first) and the log's last sequence number."""
    rec = _store().get(EVENTS_KEY + task_id)
    if not isinstance(rec, dict):
        return [], 0
    return [(int(s), e) for s, e in rec.get('events') or [] if int(s) > after], int(rec.get('seq') or 0)


# ── changing a task ─────────────────────────────────────────────────

def load(task_id: str):
    """The task row (detached), or None."""
    from sajha.db.dao import A2ATaskDAO
    from sajha.db.engine import session_scope
    with session_scope() as db:
        t = A2ATaskDAO(db).get_by_id(task_id)
        if t is not None:
            db.expunge(t)
        return t


def change(task_id: str, *, state: Optional[str] = None, artifact: Optional[Dict[str, Any]] = None,
           error: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None,
           message: Optional[str] = None, only_if_active: bool = False, final: Optional[bool] = None):
    """Change a task and announce it: save, append the streaming events, push on a state change.
    Returns the saved task (detached), or None when it does not exist (or, with ``only_if_active``,
    is already in a terminal state)."""
    from sajha.db.dao import A2ATaskDAO
    from sajha.db.engine import session_scope
    with session_scope(commit=True) as db:
        t = A2ATaskDAO(db).get_by_id(task_id)
        if t is None or (only_if_active and t.state in TERMINAL):
            return None
        if state:
            t.state = state
        if artifact is not None:
            arts = _artifacts(t)
            artifact = dict(artifact)
            artifact.setdefault('artifactId', f'{t.id}-{len(arts)}')
            arts.append(artifact)
            t.output_artifacts = json.dumps(arts, default=str)
        if error:
            t.error_message = error
        if metadata:
            t.metadata_json = json.dumps(dict(_meta(t), **metadata), default=str)
        t.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.flush()
        db.refresh(t)
        db.expunge(t)
    announce(t, artifact=artifact, message=message, final=final)
    return t


def announce(task, artifact: Optional[Dict[str, Any]] = None, message: Optional[str] = None,
             final: Optional[bool] = None) -> None:
    """Append the events for the task's current state and push when its state moved."""
    is_final = task.state in TERMINAL if final is None else final
    events = []
    if artifact is not None:
        events.append(artifact_event(task, artifact))
    events.append(status_event(task, is_final, message))
    _, before = append_events(task.id, events, state=task.state)
    if before != task.state:
        try:
            from sajha.a2a import push
            push.notify(task)
        except Exception as e:
            logger.warning(f'a2a push for task {task.id}: {e}')


def progress_message(progress: float, total: Optional[float], message: Optional[str]) -> str:
    p = f'{progress:g}' + (f'/{total:g}' if total is not None else '')
    return f'progress {p}' + (f': {message}' if message else '')


def now() -> float:
    return time.time()
