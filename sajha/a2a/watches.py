"""
SAJHA MCP Server — stream watches that back A2A tasks.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

An A2A caller arms a watch by running ``sajha_stream_watch`` (action ``create``) through ``/a2a``. The
watch records the A2A task (``a2a_task_id``) and the task records the watch (``metadata.watch_id``);
the task stays ``working`` while the watch is armed or paused, as an MCP task that stands for a watch
does (sajha/streams/watches.py ``WatchTaskHandler``).

How fires reach the task is ``a2a.watches.fire_mode``, read when the watch is armed and kept on the
watch record (``a2a_fire_mode``), so a change applies to watches armed after it:

* ``first`` (the default): the first fire adds an artifact carrying the fire record and completes the
  task (the streaming events and the push notification go out with it, sajha/a2a/tasks.py ``change``);
  later fires of a ``max_fires`` > 1 watch stay on the watch (``sajha_stream_watch`` ``get``).
* ``each``: the task stays ``working``; every fire adds its own artifact (``watch-<id>-fire-<n>``) with
  an ``artifact-update`` event and a non-final ``status-update`` on the task's stream, and a push
  notification of the Task. The fire that reaches ``max_fires`` completes the task; a watch that
  expires completes it with ``fires: N`` (``fired: false`` when N is 0); ``tasks/cancel`` cancels it.
  This is the A2A 0.3.0 shape of a long-running task that produces several results: one task, many
  artifacts, a single final status.

Either way, a watch that expired completes the task, one deleted another way cancels it (found when
the task is read: ``tasks/get``, ``tasks/resubscribe``, or when an event reaches the expired watch), a
fire whose task update did not land (a crash) is added then, and ``tasks/cancel`` on the A2A task
deletes the watch.

A fire is evaluated on whichever worker holds the topic's source lease; the task row is in the
database and its events and push configs in the state store, so that worker can finish it.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


MODES = ('first', 'each')
#: a fire without its artifact this long after it fired was lost (its worker stopped); reconcile adds it
LOST_AFTER_SECONDS = 30.0


def fire_mode() -> str:
    """``a2a.watches.fire_mode`` (first | each), read when a watch is armed."""
    from sajha.core.config import _get
    v = str(_get('a2a.watches.fire_mode', 'first') or 'first').strip().lower()
    return v if v in MODES else 'first'


def mode_of(rec: Dict[str, Any]) -> str:
    v = (rec or {}).get('a2a_fire_mode')
    return v if v in MODES else 'first'


def armed_message(mode: str) -> str:
    if mode == 'each':
        return ('Watch armed; each fire is an artifact of this task, which completes at the last fire '
                '(max_fires) or when the watch expires')
    return 'Watch armed; the task completes when it first fires'


def bound_task(ctx: Any) -> Optional[str]:
    """The A2A task id a tool call runs for (set by the /a2a route on the tool context), or None."""
    return getattr(ctx, 'a2a_task_id', None) if ctx is not None else None


def fire_artifact(wid: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    from sajha.a2a.tasks import data_part
    return {'artifactId': f'watch-{wid}-fire-{entry.get("n")}', 'name': 'watch fire',
            'description': f'Stream watch {wid} fired',
            'parts': [data_part({'watch_id': wid, 'fired': True, 'fire': entry})]}


def on_fire(rec: Dict[str, Any], entry: Dict[str, Any]) -> None:
    """A watch bound to an A2A task fired (called by WatchService._fire on the evaluating worker).
    ``rec`` is the watch record after the fire."""
    tid = rec.get('a2a_task_id')
    if not tid:
        return
    from sajha.a2a import tasks
    if mode_of(rec) == 'first':
        tasks.change(tid, state='completed', artifact=fire_artifact(rec['id'], entry),
                     message='The watch fired', only_if_active=True)
        return
    n, most = int(entry.get('n') or 1), int(rec.get('max_fires') or 1)
    if n >= most or rec.get('state') == 'fired':
        tasks.change(tid, state='completed', artifact=fire_artifact(rec['id'], entry),
                     message=f'The watch fired ({n} of {most}); it is done', only_if_active=True)
        return
    t = tasks.change(tid, artifact=fire_artifact(rec['id'], entry), only_if_active=True, final=False,
                     message=f'The watch fired ({n} of {most}); still watching')
    if t is not None:                           # the state did not move, so change() pushed nothing
        try:
            from sajha.a2a import push
            push.notify(t)
        except Exception as e:
            logger.warning(f'a2a push for task {tid}: {e}')


def on_expired(rec: Dict[str, Any]) -> None:
    """A watch bound to an A2A task was found expired by its evaluator: finish the task now."""
    tid = rec.get('a2a_task_id')
    if not tid:
        return
    from sajha.a2a import tasks
    t = tasks.load(tid)
    if t is not None:
        reconcile(t)


def _missing(task, wid: str, fires: list) -> list:
    """Fire records that have no artifact on the task yet (an update lost to a crash)."""
    from sajha.a2a import tasks
    have = {a.get('artifactId') for a in tasks._artifacts(task)}
    return [f for f in fires if isinstance(f, dict) and fire_artifact(wid, f)['artifactId'] not in have]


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
    expired = w.get('state') == 'expired' or _now() > float(w.get('expires') or 0)
    if mode_of(w) == 'first':
        if int(w.get('fires') or 0) >= 1 and fires:     # fired, but the fire's update did not land (a crash)
            return tasks.change(task.id, state='completed', artifact=fire_artifact(wid, fires[0]),
                                message='The watch fired', only_if_active=True) or task
        if expired:
            return _expire(task, wid, 0)
        return task
    # each: add the fires whose update did not land (older than a grace period: a fire this young is
    # still being delivered by the evaluating worker), then finish when the watch is done
    missing = _missing(task, wid, fires)
    lost = [f for f in missing if float(f.get('at') or 0) < _now() - LOST_AFTER_SECONDS]
    if len(lost) < len(missing):
        return task
    done = w.get('state') == 'fired'
    for i, f in enumerate(lost):
        last = done and i == len(lost) - 1
        task = tasks.change(task.id, state='completed' if last else None, artifact=fire_artifact(wid, f),
                            message='The watch fired' + ('; it is done' if last else ''), only_if_active=True,
                            final=last or None) or task
        if task.state in tasks.TERMINAL:
            return task
    if done:
        return tasks.change(task.id, state='completed', message='The watch is done', only_if_active=True) or task
    if expired:
        return _expire(task, wid, int(w.get('fires') or 0))
    return task


def _expire(task, wid: str, fired: int):
    from sajha.a2a import tasks
    from sajha.a2a.tasks import data_part
    art = {'artifactId': f'watch-{wid}-expired', 'name': 'watch expired',
           'parts': [data_part({'watch_id': wid, 'fired': fired > 0, 'fires': fired, 'state': 'expired'})]}
    msg = f'The watch expired after {fired} fire(s)' if fired else 'The watch expired without firing'
    return tasks.change(task.id, state='completed', artifact=art, message=msg, only_if_active=True) or task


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
