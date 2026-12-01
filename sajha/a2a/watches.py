"""
SAJHA MCP Server — stream watches that back A2A tasks.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

An A2A caller arms a watch by running ``sajha_stream_watch`` (action ``create``) through ``/a2a``. The
watch records the A2A task (``a2a_task_id``) and the task records the watch (``metadata.watch_id``);
the task stays ``working`` while the watch is armed or paused, as an MCP task that stands for a watch
does (sajha/streams/watches.py ``WatchTaskHandler``):

* the first fire adds an artifact carrying the fire record and completes the task (the streaming
  events and the push notification go out with it, sajha/a2a/tasks.py ``change``);
* a watch that expired without firing completes the task with ``fired: false``; one deleted another
  way cancels it (both found when the task is read: ``tasks/get``, ``tasks/resubscribe``);
* ``tasks/cancel`` on the A2A task deletes the watch.

A fire is evaluated on whichever worker holds the topic's source lease; the task row is in the
database and its events and push configs in the state store, so that worker can finish it.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


def bound_task(ctx: Any) -> Optional[str]:
    """The A2A task id a tool call runs for (set by the /a2a route on the tool context), or None."""
    return getattr(ctx, 'a2a_task_id', None) if ctx is not None else None


def fire_artifact(wid: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    from sajha.a2a.tasks import data_part
    return {'artifactId': f'watch-{wid}-fire-{entry.get("n")}', 'name': 'watch fire',
            'description': f'Stream watch {wid} fired',
            'parts': [data_part({'watch_id': wid, 'fired': True, 'fire': entry})]}


def on_fire(rec: Dict[str, Any], entry: Dict[str, Any]) -> None:
    """A watch bound to an A2A task fired (called by WatchService._fire on the evaluating worker)."""
    tid = rec.get('a2a_task_id')
    if not tid:
        return
    from sajha.a2a import tasks
    tasks.change(tid, state='completed', artifact=fire_artifact(rec['id'], entry),
                 message='The watch fired', only_if_active=True)


def reconcile(task) -> Any:
    """A working task bound to a watch that expired or went away: finish it. Returns the task as it is now."""
    from sajha.a2a import tasks
    if task is None or task.state in tasks.TERMINAL:
        return task
    wid = tasks._meta(task).get('watch_id')
    if not wid:
        return task
    from sajha.core.state import get_state_store
    from sajha.streams.watches import K, KF, _now
    store = get_state_store()
    w = store.get(K(wid))
    if not isinstance(w, dict):
        return tasks.change(task.id, state='cancelled', error='The watch was deleted', only_if_active=True) or task
    fires = store.get(KF(wid)) or []
    if int(w.get('fires') or 0) >= 1 and fires:     # fired, but the fire's update did not land (a crash)
        return tasks.change(task.id, state='completed', artifact=fire_artifact(wid, fires[0]),
                            message='The watch fired', only_if_active=True) or task
    if w.get('state') == 'expired' or _now() > float(w.get('expires') or 0):
        from sajha.a2a.tasks import data_part
        art = {'artifactId': f'watch-{wid}-expired', 'name': 'watch expired',
               'parts': [data_part({'watch_id': wid, 'fired': False, 'state': 'expired'})]}
        return tasks.change(task.id, state='completed', artifact=art, message='The watch expired without firing',
                            only_if_active=True) or task
    return task


def delete_for(task, actor: str) -> None:
    """``tasks/cancel`` on a task bound to a watch: the watch goes too."""
    from sajha.a2a import tasks
    wid = tasks._meta(task).get('watch_id')
    if wid:
        delete_watch(wid, actor)


def delete_watch(wid: str, actor: str) -> None:
    try:
        from sajha.core.state import get_state_store
        from sajha.streams.watches import K, get_watch_service
        w = get_state_store().get(K(wid))
        if isinstance(w, dict):
            get_watch_service()._act(w, 'delete', actor)
    except Exception as e:
        logger.warning(f'watch {wid} not deleted: {e}')
