"""
Tasks extension ``io.modelcontextprotocol/tasks`` (SEP-2663) for the MCP 2026-07-28 path.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A task-supporting tool called by a client that declares the extension (in the
per-request ``_meta["io.modelcontextprotocol/clientCapabilities"].extensions``)
answers with a flat ``CreateTaskResult`` (``resultType: "task"`` + the task
fields) and keeps running here.  The client then uses

    tasks/get     -> DetailedTask: status (+ inlined result / error / inputRequests)
    tasks/update  -> deliver inputResponses to an ``input_required`` task (ack)
    tasks/cancel  -> cancel (ack; idempotent on terminal tasks)

Status notifications: every change of a task record is announced on the change
bus (``TASK``); a ``subscriptions/listen`` stream that named the task in
``notifications.taskIds`` reads the record and sends ``notifications/tasks``
with the DetailedTask (sajha.core.mcp_modern).  Optional in SEP-2663; polling
``tasks/get`` works the same with or without it.

There is no tasks/list or tasks/result on this surface (both -32601), and the
legacy 2025-11-25 core ``tasks/*`` (sajha.core.mcp_2025_11_25) are untouched.

Store: task *records* (status, result, error, pending input, answers, tool
state, owner, the worker running it) live in the task record store
(sajha.core.state.get_task_record_store): process memory with the default
``state.backend: memory``; the database when ``state.tasks.durable`` is on
(default with the redis and database backends), so records are visible to
every worker and survive a restart.  The running coroutine stays in the event
loop of the worker that started it.  Records are scoped to the caller (a task
is invisible to other users).

Across workers: ``tasks/get`` reads the record anywhere; ``tasks/cancel`` marks
the record and relays the cancel to the running worker over pub/sub;
``tasks/update`` may be answered on any worker, which rebuilds the runner from
the stored call spec (tool, arguments, caller) and runs the next round itself.
A ``working`` task whose worker stopped heart-beating is failed on read
("orphaned"): tools are not assumed idempotent, so it is never re-run.

Remote tasks: a runner may hand its work to a task held by another server
(SAJHA Net host-side tasks, docs/architecture/SAJHA Net.md section 9) by
raising :class:`RemoteTask`. The record then keeps ``remote`` (``kind`` names a
handler registered with :func:`register_remote_handler`) and no local runner:
``tasks/get`` refreshes the record from the remote task through the handler,
``tasks/update`` and ``tasks/cancel`` are relayed to it, and such a record is
never reaped as orphaned, so it survives a restart of this server (with a
durable task record store) and is not bounded by this server's call deadline.

The store also runs outside an event loop (a SAJHA Net host serves forwarded
calls in worker threads): a task is then started on a background loop thread.
Several stores share one record store under different key prefixes.

It is *not* the /admin/async-tasks executor (sajha.core.async_executor): that
one is a fire-and-forget worker pool that delivers results to
webhooks/Kafka/files, cannot pause for client input and cannot cancel a
running job — the opposite of what SEP-2663 needs.

Input during a task (MRTR on tasks): when the tool raises ``InputRequired`` the
task parks as ``input_required`` with the pending ``inputRequests``;
``tasks/update`` may answer them one at a time, and once every pending key is
answered the tool is run again with all answers gathered so far.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from sajha.core.mcp_mrtr import InputRequired

logger = logging.getLogger(__name__)

TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
TERMINAL_STATUSES = ("completed", "failed", "cancelled")

# Tool-level declaration (tools/list ``execution.taskSupport``)
TASK_SUPPORT_VALUES = ("forbidden", "optional", "required")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def client_declares_tasks(client_capabilities: Dict[str, Any]) -> bool:
    ext = (client_capabilities or {}).get("extensions")
    return isinstance(ext, dict) and TASKS_EXTENSION in ext


def required_capability() -> Dict[str, Any]:
    return {"extensions": {TASKS_EXTENSION: {}}}


_KEY = "mcp:task:"
_CHANNEL = "mcp.tasks"
ORPHANED_MESSAGE = "The worker running this task stopped before it finished"

# record fields persisted in the task record store
_RECORD_FIELDS = ("task_id", "owner", "ttl_ms", "poll_interval_ms", "status", "status_message",
                  "created_at", "updated_at", "result", "error", "pending", "responses", "state",
                  "worker", "spec", "remote")


class RemoteTask(Exception):
    """Raised by a runner whose work continues in a task held by another server. ``remote`` is a JSON
    object with ``kind`` (a handler registered with :func:`register_remote_handler`), the remote task's
    first ``status`` and whatever the handler needs to reach it."""

    def __init__(self, remote: Dict[str, Any]):
        super().__init__(f"continued as a remote task ({remote.get('kind')})")
        self.remote = dict(remote)


#: kind -> handler with refresh(record) -> fields | None, update(record, responses), cancel(record)
_REMOTE_HANDLERS: Dict[str, Any] = {}


def register_remote_handler(kind: str, handler: Any) -> None:
    """Install the handler that follows remote tasks of ``kind`` (None removes it)."""
    if handler is None:
        _REMOTE_HANDLERS.pop(kind, None)
    else:
        _REMOTE_HANDLERS[kind] = handler


def _remote_handler(rec: Dict[str, Any]) -> Any:
    remote = rec.get("remote") if isinstance(rec.get("remote"), dict) else None
    return _REMOTE_HANDLERS.get(str(remote.get("kind"))) if remote else None


_bg_loop: Optional[asyncio.AbstractEventLoop] = None
_bg_lock = threading.Lock()


def _background_loop() -> asyncio.AbstractEventLoop:
    """One event loop on a daemon thread, for stores used outside an event loop."""
    global _bg_loop
    with _bg_lock:
        if _bg_loop is None or _bg_loop.is_closed():
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, name="sajha-tasks-loop", daemon=True).start()
            _bg_loop = loop
        return _bg_loop


@dataclass
class McpTask:
    task_id: str
    owner: Optional[str]
    runner: Optional[Callable[["McpTask"], Awaitable[Dict[str, Any]]]]
    ttl_ms: int
    poll_interval_ms: int
    status: str = "working"
    status_message: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    result: Optional[Dict[str, Any]] = None
    error: Optional[Dict[str, Any]] = None
    pending: Dict[str, Dict[str, Any]] = field(default_factory=dict)   # inputRequests still unanswered
    responses: Dict[str, Any] = field(default_factory=dict)            # every answer gathered so far
    state: Dict[str, Any] = field(default_factory=dict)                # tool state across input rounds
    worker: Optional[str] = None                                       # worker running / that ran it
    spec: Optional[Dict[str, Any]] = None                              # how to rebuild the runner elsewhere
    remote: Optional[Dict[str, Any]] = None                            # a task held by another server
    context: Any = None                                                # the running ModernToolContext
    _job: Optional[asyncio.Task] = None

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def touch(self, status: Optional[str] = None, message: Optional[str] = None) -> None:
        if status:
            self.status = status
        self.status_message = message
        self.updated_at = time.time()

    def record(self) -> Dict[str, Any]:
        return {f: getattr(self, f) for f in _RECORD_FIELDS}

    def absorb(self, rec: Dict[str, Any]) -> "McpTask":
        for f in _RECORD_FIELDS:
            if f in rec:
                setattr(self, f, rec[f])
        return self

    @classmethod
    def from_record(cls, rec: Dict[str, Any]) -> "McpTask":
        return cls(task_id=rec["task_id"], owner=rec.get("owner"), runner=None,
                   ttl_ms=rec["ttl_ms"], poll_interval_ms=rec["poll_interval_ms"]).absorb(rec)

    def envelope(self) -> Dict[str, Any]:
        """The Task fields shared by CreateTaskResult and DetailedTask."""
        out = {
            "taskId": self.task_id,
            "status": self.status,
            "createdAt": _iso(self.created_at),
            "lastUpdatedAt": _iso(self.updated_at),
            "ttlMs": self.ttl_ms,
            "pollIntervalMs": self.poll_interval_ms,
        }
        if self.status_message:
            out["statusMessage"] = self.status_message
        return out

    def detailed(self) -> Dict[str, Any]:
        """DetailedTask for tasks/get: result / error / inputRequests inlined by status."""
        out = self.envelope()
        if self.status == "completed" and self.result is not None:
            out["result"] = self.result
        elif self.status == "failed" and self.error is not None:
            out["error"] = self.error
        elif self.status == "input_required":
            out["inputRequests"] = dict(self.pending)
        return out


class TaskNotFound(LookupError):
    pass


#: rebuilds a runner from a stored spec (registered by the 2026-07-28 server); None = cannot
Resumer = Callable[[Dict[str, Any]], Optional[Callable[[McpTask], Awaitable[Dict[str, Any]]]]]


class TaskStore:
    def __init__(self, records=None, prefix: str = _KEY, channel: str = _CHANNEL):
        self._records = records                    # StateStore; None = sajha.core.state's task store
        self._prefix = prefix                      # several stores share one record store
        self._channel = channel
        self._live: Dict[str, McpTask] = {}        # tasks whose runner lives in this process
        self._lock = threading.Lock()
        self._resumer: Optional[Resumer] = None
        self._relay = None                         # shared StateStore carrying cancels
        self._unsubscribe = None

    @property
    def records(self):
        if self._records is not None:
            return self._records
        from sajha.core.state import get_task_record_store
        return get_task_record_store()

    # -- config ---------------------------------------------------------

    @staticmethod
    def _cfg():
        from sajha.core.config import _int
        return (max(1000, _int("mcp.tasks.ttl_ms", 3600000)),
                max(1, _int("mcp.tasks.poll_interval_ms", 500)),
                max(1, _int("mcp.tasks.max_tasks", 1000)))

    def set_resumer(self, resumer: Optional[Resumer]) -> None:
        self._resumer = resumer

    def attach(self) -> None:
        """Listen for cancels relayed from other workers (shared state store only)."""
        from sajha.core.state import get_state_store
        relay = get_state_store()
        if not relay.shared or self._relay is relay:
            return
        if self._unsubscribe:
            self._unsubscribe()
        self._relay = relay
        self._unsubscribe = relay.subscribe(self._channel, self._on_message)

    def _on_message(self, message: Dict[str, Any]) -> None:
        if message.get("op") != "cancel":
            return
        with self._lock:
            task = self._live.get(message.get("task_id"))
        if task is not None:
            self._cancel_local(task, threadsafe=True)

    # -- records ----------------------------------------------------------

    def _save(self, task: McpTask) -> None:
        self.records.set(self._prefix + task.task_id, task.record(), ttl=task.ttl_ms / 1000.0)
        _announce(task.task_id)

    def _write(self, task_id: str, fn: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
               ttl_ms: int) -> Optional[Dict[str, Any]]:
        """Atomic change of a record; ``fn`` returns the changed record or None to leave it.
        A change is announced on the change bus (``notifications/tasks`` on listen streams)."""
        changed: List[bool] = []

        def apply(cur):
            changed.clear()
            if cur is None:
                return None
            new = fn(dict(cur))
            if new is None:
                return cur
            changed.append(True)
            return new
        rec = self.records.update(self._prefix + task_id, apply, ttl=ttl_ms / 1000.0)
        if changed and rec is not None:
            _announce(task_id)
        return rec

    # -- lifecycle ------------------------------------------------------

    def create(self, owner: Optional[str], runner: Callable[[McpTask], Awaitable[Dict[str, Any]]],
               *, responses: Optional[Dict[str, Any]] = None, state: Optional[Dict[str, Any]] = None,
               spec: Optional[Dict[str, Any]] = None) -> McpTask:
        """Register the task (so tasks/get resolves at once), then start it."""
        from sajha.core.state import WORKER_ID
        ttl_ms, poll_ms, max_tasks = self._cfg()
        self._purge(max_tasks - 1)
        task = McpTask(task_id=uuid.uuid4().hex, owner=owner, runner=runner,
                       ttl_ms=ttl_ms, poll_interval_ms=poll_ms,
                       responses=dict(responses or {}), state=dict(state or {}),
                       worker=WORKER_ID, spec=_jsonable(spec))
        with self._lock:
            if self._size_locked() >= max_tasks:
                raise OverflowError("too many active tasks; retry later")
            self._live[task.task_id] = task
        self._save(task)
        if self.records.shared:
            self.attach()
        self._start(task)
        return task

    def _start(self, task: McpTask) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            task._job = loop.create_task(self._drive(task))
            return

        async def spawn():
            task._job = asyncio.get_running_loop().create_task(self._drive(task))
        asyncio.run_coroutine_threadsafe(spawn(), _background_loop()).result(timeout=10)

    async def _drive(self, task: McpTask) -> None:
        from sajha.core.mcp_2025_11_25 import MCPError
        try:
            result = await task.runner(task)
        except RemoteTask as rt:
            remote = _jsonable(rt.remote) or {}
            status = remote.pop("status", None)
            status = status if status in ("working", "input_required") else "working"
            self._settle(task, status, remote.pop("status_message", None), remote=remote)
            with self._lock:                 # no local runner from here: the remote server runs it
                self._live.pop(task.task_id, None)
            if task.terminal:
                # cancelled while the runner was handing over: the cancel won the record, so the work
                # the runner started elsewhere (a held task, an armed watch) is cancelled too, not orphaned
                handler = _REMOTE_HANDLERS.get(str(remote.get("kind")))
                if handler is not None:
                    try:
                        handler.cancel({"task_id": task.task_id, "owner": task.owner, "remote": remote})
                    except Exception as e:
                        logger.warning(f"Task {task.task_id}: the remote work of a cancelled task "
                                       f"could not be cancelled: {e}")
            return
        except InputRequired as ir:
            pending = {k: v for k, v in ir.requests.items() if k not in task.responses}
            self._settle(task, "input_required", "Waiting for client input (tasks/update)",
                         pending=pending, state={**task.state, **ir.state})
            return
        except asyncio.CancelledError:
            self._settle(task, "cancelled", "Cancelled")
            return
        except MCPError as e:
            self._settle(task, "failed", e.message, error=_error_object(e.code, e.message, e.data))
            return
        except Exception as e:
            code = getattr(e, "code", None)
            if isinstance(code, int):
                error = _error_object(code, getattr(e, "message", str(e)), getattr(e, "data", None))
            else:
                logger.error(f"Task {task.task_id} failed: {e}", exc_info=True)
                error = _error_object(-32603, "Internal error")
            self._settle(task, "failed", error["message"], error=error)
            return
        self._settle(task, "completed", None, result=result)

    def _settle(self, task: McpTask, status: str, message: Optional[str], **fields) -> None:
        """Record the outcome of a run, unless the task was cancelled meanwhile (the cancel wins)."""
        def fn(rec):
            if rec.get("status") in TERMINAL_STATUSES:
                return None
            rec.update(fields, status=status, status_message=message, updated_at=time.time())
            return rec
        try:
            rec = self._write(task.task_id, fn, task.ttl_ms)
        except Exception as e:
            logger.error(f"Task {task.task_id}: could not record {status}: {e}")
            rec = None
        if rec is None:                      # cancelled meanwhile, or the record expired
            try:
                rec = self.records.get(self._prefix + task.task_id)
            except Exception:
                rec = None
        if rec is not None:
            task.absorb(rec)
        else:
            for k, v in fields.items():
                setattr(task, k, v)
            task.touch(status, message)
        if task.terminal:
            with self._lock:
                self._live.pop(task.task_id, None)

    def get(self, task_id: Any, owner: Optional[str]) -> McpTask:
        self._purge()
        rec = self.records.get(self._prefix + task_id) if isinstance(task_id, str) else None
        if rec is None or rec.get("owner") != owner:
            raise TaskNotFound(task_id)
        rec = self._reap_orphan(rec)
        rec = self._refresh_remote(rec)
        with self._lock:
            live = self._live.get(task_id)
        if live is not None:
            return live.absorb(rec)
        return McpTask.from_record(rec)

    def _refresh_remote(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        """A task held by another server: its current state, through the handler of its kind."""
        if not rec.get("remote") or rec.get("status") in TERMINAL_STATUSES:
            return rec
        handler = _remote_handler(rec)
        if handler is None:
            return rec
        try:
            fields = handler.refresh(dict(rec))
        except Exception as e:
            logger.warning(f"Task {rec.get('task_id')}: the remote task could not be read: {e}")
            return rec
        if not fields:
            return rec

        def fn(cur):
            if cur.get("status") in TERMINAL_STATUSES:
                return None
            new = dict(cur, **fields)
            new["updated_at"] = time.time()
            return new if any(cur.get(k) != new.get(k) for k in fields) else None
        return self._write(rec["task_id"], fn, rec["ttl_ms"]) or self.records.get(self._prefix + rec["task_id"]) or rec

    def _reap_orphan(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        """A working task whose worker is gone will never finish: fail it (a remote task is not ours to reap)."""
        from sajha.core.state import worker_alive
        if rec.get("remote") or rec.get("status") != "working" or worker_alive(rec.get("worker"), self.records):
            return rec
        worker = rec.get("worker")

        def fn(cur):
            if cur.get("status") != "working" or cur.get("worker") != worker:
                return None
            cur.update(status="failed", status_message=ORPHANED_MESSAGE, updated_at=time.time(),
                       error=_error_object(-32603, ORPHANED_MESSAGE))
            return cur
        logger.warning(f"Task {rec['task_id']}: worker {worker} is gone; marking it failed")
        return self._write(rec["task_id"], fn, rec["ttl_ms"]) or rec

    def update(self, task_id: Any, owner: Optional[str], input_responses: Dict[str, Any]) -> None:
        from sajha.core.state import WORKER_ID
        task = self.get(task_id, owner)
        if task.status != "input_required":
            return                                       # nothing pending: ack, ignore
        answered = [k for k in input_responses if k in task.pending]
        if not answered:
            return
        if task.remote:
            handler = _remote_handler(task.record())
            if handler is None:
                return
            handler.update(task.record(), {k: input_responses[k] for k in answered})

            def sent(rec):
                if rec.get("status") != "input_required":
                    return None
                pending = {k: v for k, v in (rec.get("pending") or {}).items() if k not in answered}
                rec.update(pending=pending, updated_at=time.time())
                if not pending:
                    rec.update(status="working", status_message=None)
                return rec
            self._write(task.task_id, sent, task.ttl_ms)
            return
        claimed: List[bool] = []

        def fn(rec):
            claimed.clear()
            if rec.get("status") != "input_required":
                return None
            pending = dict(rec.get("pending") or {})
            responses = dict(rec.get("responses") or {})
            for key in input_responses:
                if key in pending:
                    responses[key] = input_responses[key]
                    pending.pop(key, None)
            rec.update(pending=pending, responses=responses, updated_at=time.time())
            if pending:
                rec.update(status="input_required", status_message="Waiting for client input (tasks/update)")
            else:
                rec.update(status="working", status_message=None, worker=WORKER_ID)
                claimed.append(True)
            return rec

        rec = self._write(task.task_id, fn, task.ttl_ms)
        if not claimed or rec is None:
            return
        with self._lock:
            live = self._live.get(task.task_id)
        if live is None:
            runner = self._resumer(rec["spec"]) if (self._resumer and rec.get("spec")) else None
            if runner is None:
                self._settle(McpTask.from_record(rec), "failed", "This task cannot be resumed on this worker",
                             error=_error_object(-32603, "This task cannot be resumed on this worker"))
                return
            live = McpTask.from_record(rec)
            live.runner = runner
            with self._lock:
                self._live[live.task_id] = live
        live.absorb(rec)
        self._start(live)

    def cancel(self, task_id: Any, owner: Optional[str]) -> None:
        task = self.get(task_id, owner)
        if task.terminal:
            return                                       # idempotent

        if task.remote:
            handler = _remote_handler(task.record())
            if handler is not None:
                try:
                    handler.cancel(task.record())
                except Exception as e:      # cancelled here all the same; the remote task's TTL ends it
                    logger.warning(f"Task {task.task_id}: the cancel did not reach the remote task: {e}")

        def fn(rec):
            if rec.get("status") in TERMINAL_STATUSES:
                return None
            rec.update(status="cancelled", status_message="Cancelled by client", updated_at=time.time())
            return rec
        rec = self._write(task.task_id, fn, task.ttl_ms)
        with self._lock:
            live = self._live.get(task.task_id)
        if live is not None:
            if rec is not None:
                live.absorb(rec)
            self._cancel_local(live)
        elif self._relay is not None:
            self._relay.publish(self._channel, {"op": "cancel", "task_id": task.task_id})

    def _cancel_local(self, task: McpTask, threadsafe: bool = False) -> None:
        if task.context is not None:
            try:
                task.context.cancel()
            except Exception:
                pass
        job = task._job
        if job is not None and not job.done():
            if not threadsafe:
                try:
                    threadsafe = job.get_loop() is not asyncio.get_running_loop()
                except RuntimeError:
                    threadsafe = True            # not on any loop: hand the cancel to the job's loop
            if threadsafe:
                try:
                    job.get_loop().call_soon_threadsafe(job.cancel)
                except RuntimeError:
                    pass
            else:
                job.cancel()
        if not (job is not None and not job.done()):
            with self._lock:
                self._live.pop(task.task_id, None)

    # -- housekeeping ---------------------------------------------------

    def _size_locked(self) -> int:
        n = self.records.count(self._prefix)
        return n if n is not None else len(self._live)

    def _purge(self, keep: Optional[int] = None) -> None:
        """Drop expired records (the store's TTL does that) and, over ``keep``, the oldest finished ones."""
        store = self.records
        if keep is not None and store.count(self._prefix) is not None and store.count(self._prefix) > keep:
            done = sorted((rec for _, rec in store.scan(self._prefix) if rec.get("status") in TERMINAL_STATUSES),
                          key=lambda r: r.get("updated_at", 0))
            for rec in done[:store.count(self._prefix) - keep]:
                store.delete(self._prefix + rec["task_id"])
        if keep is None:
            return
        # forget (and stop) local runners whose record has expired
        with self._lock:
            live = list(self._live.values())
        gone = [t for t in live if store.get(self._prefix + t.task_id) is None]
        with self._lock:
            for t in gone:
                self._live.pop(t.task_id, None)
        for t in gone:
            if t._job is not None and not t._job.done():
                t._job.cancel()

    def __len__(self) -> int:
        with self._lock:
            return self._size_locked()


def _announce(task_id: str) -> None:
    """Tell listen streams (every worker's, with a shared state store) that this task changed."""
    try:
        from sajha.core.change_bus import get_change_bus
        get_change_bus().task_changed(task_id)
    except Exception as e:          # notifications are optional: never fail the task over one
        logger.debug(f"Task {task_id}: change not announced: {e}")


def _jsonable(spec: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if spec is None:
        return None
    try:
        return json.loads(json.dumps(spec))
    except (TypeError, ValueError):
        return None          # cannot be stored: the task only resumes on the worker that created it


def _error_object(code: int, message: str, data: Any = None) -> Dict[str, Any]:
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return err


_store = TaskStore()


def get_task_store() -> TaskStore:
    return _store
