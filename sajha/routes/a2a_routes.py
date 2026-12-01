"""
SAJHA MCP Server v3 — A2A (Agent-to-Agent) Protocol Routes
Copyright All rights Reserved 2025-2030, Ashutosh Sinha

Implements the A2A protocol (JSON-RPC binding) for inter-agent communication, at the specification
version the agent card declares (``protocolVersion``, sajha/a2a/tasks.py ``PROTOCOL_VERSION``).
See: https://a2a-protocol.org/

Endpoints:
    GET  /.well-known/agent.json  — Agent Card (discovery)
    POST /a2a                     — Task lifecycle (JSON-RPC 2.0); message/stream and
                                    tasks/resubscribe answer with an SSE stream
"""

import asyncio
import json
import logging
import time
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Request, Depends
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from sajha.a2a import push, tasks as a2a_tasks
from sajha.db.engine import get_db, release_session, session_scope
from sajha.db.models import A2ATask
from sajha.db.dao import A2ATaskDAO
from sajha.auth import get_current_user, AuthContext
from sajha.core.config import get_settings

logger = logging.getLogger(__name__)
router = APIRouter(tags=['a2a'])

# JSON-RPC and A2A error codes (A2A specification §8)
INVALID_PARAMS = -32602
METHOD_NOT_FOUND = -32601
TASK_NOT_FOUND = -32001
TASK_NOT_CANCELABLE = -32002
PUSH_NOT_SUPPORTED = -32003


class A2AError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


# ── settings (read live) ─────────────────────────────────────────

def streaming_enabled() -> bool:
    from sajha.core.config import _bool
    return _bool('a2a.streaming.enabled', True)


def _keepalive_seconds() -> float:
    from sajha.core.config import _float
    return max(0.05, _float('a2a.streaming.keepalive_seconds', 15.0))


def _max_stream_seconds() -> float:
    from sajha.core.config import _float
    return max(1.0, _float('a2a.streaming.max_stream_seconds', 900.0))


# ── Agent Card ───────────────────────────────────────────────────

@router.get('/.well-known/agent.json')
async def agent_card(auth: AuthContext = Depends(get_current_user)):
    """
    A2A Agent Card — tells other agents what this server can do.

    The skills are the tools the caller may see (the tools/list policy,
    sajha/auth/access.py). A credential-less caller gets the anonymous policy
    (``mcp.anonymous.*``, by default nothing): a generic card with no tool inventory.
    """
    settings = get_settings()
    from sajha.app import tools_registry
    from sajha.auth.access import policy_for

    policy = policy_for(auth)

    # Build skills from the tools this caller may see
    skills = []
    if tools_registry:
        visible = [(n, t) for n, t in list(tools_registry.tools.items()) if policy.can_see(n)]
        for tool_name, tool in visible[:50]:
            tool_data = tool.to_mcp_format()
            skills.append({
                'id': tool_name,
                'name': tool_data.get('name', tool_name),
                'description': tool_data.get('description', ''),
                'tags': tool_data.get('tags', []),
                'examples': [],
            })

    return JSONResponse({
        'protocolVersion': a2a_tasks.PROTOCOL_VERSION,
        'name': settings.app_name,
        'description': settings.app_description,
        'url': f'http://{settings.server_host}:{settings.server_port}/a2a',
        'preferredTransport': 'JSONRPC',
        'version': settings.app_version,
        'capabilities': {
            'streaming': streaming_enabled(),
            'pushNotifications': push.enabled(),
            'stateTransitionHistory': True,
        },
        'authentication': {
            'schemes': ['bearer', 'apikey'],
        },
        'skills': skills,
        'defaultInputModes': ['text', 'application/json'],
        'defaultOutputModes': ['text', 'application/json'],
    })


# ── A2A Task Endpoint ────────────────────────────────────────────

def _error(req_id, code: int, message: str, status: int = 200, headers=None) -> JSONResponse:
    return JSONResponse({'jsonrpc': '2.0', 'id': req_id, 'error': {'code': code, 'message': message}},
                        status_code=status, headers=headers)


@router.post('/a2a')
async def a2a_endpoint(
    request: Request,
    auth: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    A2A JSON-RPC 2.0 endpoint:
        message/send, tasks/send (legacy name)   — submit a message; answers with the Task
        message/stream                           — the same, answered with an SSE stream of events
        tasks/get, tasks/cancel                  — read or cancel a task
        tasks/resubscribe                        — re-attach to a task's event stream (SSE)
        tasks/pushNotificationConfig/set|get|list|delete — push notification configs

    Callers authenticate like the REST API (Bearer JWT, X-API-Key, session cookie).
    Without credentials the anonymous policy applies (mcp.anonymous.*), or 401 when
    mcp.anonymous.enabled is false.  A tool runs only if the caller may execute it
    (sajha/auth/access.py), and tasks are visible only to the caller that created them.
    """
    from sajha.auth.access import anonymous_enabled
    from sajha.auth.oauth.resource_server import presented_credentials
    release_session(db)         # authentication is done: no connection held across the awaits below
    if not auth.authenticated and presented_credentials(request):
        # credentials were sent but did not authenticate: refuse, never run as anonymous
        return _error(None, -32001, 'Invalid or expired credentials', 401,
                      {'WWW-Authenticate': 'Bearer realm="sajha", error="invalid_token"'})
    if not auth.authenticated and not anonymous_enabled():
        return _error(None, -32001, 'Authentication required', 401, {'WWW-Authenticate': 'Bearer realm="sajha"'})
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({'jsonrpc': '2.0', 'error': {'code': -32700, 'message': 'Parse error'}},
                            status_code=400)
    if not isinstance(body, dict):
        return _error(None, -32600, 'Invalid Request')

    method = body.get('method', '')
    params = body.get('params') or {}
    req_id = body.get('id')
    if not isinstance(params, dict):
        return _error(req_id, INVALID_PARAMS, 'params must be an object')

    if method in _STREAM_METHODS and not streaming_enabled():
        return _error(req_id, METHOD_NOT_FOUND, f'Unknown method: {method} (a2a.streaming.enabled is off)')
    handler = _A2A_METHODS.get(method)
    if not handler:
        return _error(req_id, METHOD_NOT_FOUND, f'Unknown method: {method}')

    try:
        if method in _STREAM_METHODS:
            return await handler(req_id, params, auth)
        if handler is _message_send:    # runs a tool: its database parts go to the thread pool inside
            result = await _message_send(params, auth)
        else:                           # database and state-store work only: in the thread pool
            result = await run_in_threadpool(handler, params, auth)
        return JSONResponse({'jsonrpc': '2.0', 'id': req_id, 'result': result})
    except A2AError as e:
        return _error(req_id, e.code, str(e))
    except push.PushError as e:
        return _error(req_id, INVALID_PARAMS, str(e))
    except Exception as e:
        logger.error(f'A2A error in {method}: {e}', exc_info=True)
        return _error(req_id, -32000, str(e))


# ── sending a message (message/send, message/stream) ─────────────

def _bind_caller(auth: AuthContext) -> None:
    # who is calling, and through what, for the usage ledger and the policy engine
    from sajha.observability.caller import from_auth, set_caller
    from sajha.policy.context import set_source
    from sajha.auth.presented_key import bind as _bind_key
    set_caller(from_auth(auth))
    _bind_key(auth)
    set_source('a2a')


def _parse_message(params: dict) -> Tuple[dict, str, Optional[dict]]:
    """(the message, its text, its first data part's object)."""
    message = params.get('message')
    if not isinstance(message, dict):
        raise A2AError(INVALID_PARAMS, 'params.message is required')
    text, data = '', None
    for part in message.get('parts') or []:
        if not isinstance(part, dict):
            continue
        kind = part.get('kind') or part.get('type')
        if kind == 'text':
            text += str(part.get('text') or '')
        elif kind == 'data' and isinstance(part.get('data'), dict) and data is None:
            data = part['data']
    if not text and data is None:
        raise A2AError(INVALID_PARAMS, 'No text content in message')
    return message, text, data


def _match_tool(text: str, data: Optional[dict]) -> Tuple[Optional[str], Dict[str, Any]]:
    """The tool to run and its arguments. A data part ``{"skill": <tool>, "arguments": {...}}`` names
    both; otherwise the first tool whose name is in the text, with a data part as its arguments."""
    from sajha.app import tools_registry
    names = list(tools_registry.tools.keys()) if tools_registry else []
    if isinstance(data, dict) and isinstance(data.get('skill'), str):
        args = data.get('arguments')
        if args is not None and not isinstance(args, dict):
            raise A2AError(INVALID_PARAMS, 'data part: arguments must be an object')
        return (data['skill'] if data['skill'] in names else None), dict(args or {})
    for name in names:
        if name.lower() in text.lower():
            return name, dict(data or {})
    return None, {}


async def _begin(params: dict, auth: AuthContext):
    """Create the task (state submitted); returns (task, the run coroutine)."""
    from sajha.auth.access import policy_for
    _bind_caller(auth)
    message, text, data = _parse_message(params)
    tool_name, args = _match_tool(text, data)
    if isinstance(data, dict) and isinstance(data.get('skill'), str) and tool_name is None:
        raise A2AError(INVALID_PARAMS, f'Unknown skill: {data["skill"]}')
    config = params.get('configuration') if isinstance(params.get('configuration'), dict) else {}
    push_cfg = config.get('pushNotificationConfig')
    if push_cfg is not None:
        if not push.enabled():
            raise A2AError(PUSH_NOT_SUPPORTED, 'Push Notification is not supported (a2a.push.enabled is off)')
        push.check_url((push_cfg or {}).get('url') if isinstance(push_cfg, dict) else None)
    context = params.get('sessionId') or message.get('contextId')
    owner = _caller(auth)

    def create():
        pol = policy_for(auth)
        with session_scope() as db:
            task = A2ATaskDAO(db).create(A2ATask(session_id=str(context)[:100] if context else None,
                                                 state='submitted', input_message=json.dumps(message),
                                                 caller_agent=owner))
            db.expunge(task)
        if push_cfg is not None:
            push.set_config(task.id, owner, push_cfg)
        return task, pol
    task, policy = await run_in_threadpool(create)
    return task, _run(task.id, tool_name, args, policy)


async def _run(task_id: str, tool_name: Optional[str], args: Dict[str, Any], policy) -> None:
    """Run the message's tool for the task, announcing each step (sajha/a2a/tasks.py ``change``)."""
    from sajha.app import tools_registry
    from sajha.core.mcp_tool_context import ModernToolContext
    working = await run_in_threadpool(a2a_tasks.change, task_id, state='working', only_if_active=True)
    if working is None:
        return

    def finish(**kw):
        return run_in_threadpool(lambda: a2a_tasks.change(task_id, only_if_active=True, **kw))

    def text_artifact(text: str, data: Any = None) -> Dict[str, Any]:
        parts = [a2a_tasks.text_part(text)]
        if isinstance(data, (dict, list)):
            parts.append(a2a_tasks.data_part(data))
        return {'name': tool_name or 'answer', 'parts': parts}

    if tool_name and tools_registry and not policy.can_execute(tool_name):
        msg = f'Access denied to tool: {tool_name}'
        await finish(state='failed', error=msg, artifact=text_artifact(msg))
        return
    tool = tools_registry.get_tool(tool_name) if (tool_name and tools_registry) else None
    if tool is None:
        # No specific tool matched — return the capabilities this caller may use
        runnable = [n for n in (tools_registry.tools.keys() if tools_registry else []) if policy.can_execute(n)]
        msg = (f"I'm {get_settings().app_name} with {len(runnable)} tools available to you. "
               f"Please specify a tool name to execute. Available tools include: " + ', '.join(runnable[:20]))
        await finish(state='completed', artifact=text_artifact(msg))
        return

    def on_progress(message: Dict[str, Any]) -> None:
        # a tool's progress (sajha/core/mcp_tool_context.py report_progress) -> a working status update
        p = message.get('params') or {}
        try:
            text = a2a_tasks.progress_message(float(p.get('progress') or 0),
                                              float(p['total']) if p.get('total') is not None else None,
                                              p.get('message'))
            a2a_tasks.append_events(task_id, [a2a_tasks.status_event(working, False, text)], state='working')
        except Exception as e:
            logger.debug(f'a2a progress: {e}')

    ctx = ModernToolContext(progress_token='a2a', emit=on_progress)
    ctx.a2a_task_id = task_id
    ctx.a2a_watch_id = None

    def work():
        token = ctx.activate()
        try:
            return tool.execute_with_tracking(args)
        finally:
            ModernToolContext.deactivate(token)
    _running[task_id] = ctx                     # tasks/cancel on this worker: the tool sees is_cancelled()
    try:
        result = await run_in_threadpool(work)
    except Exception as e:
        await finish(state='failed', error=str(e), artifact=text_artifact(f'Tool execution failed: {e}'))
        return
    finally:
        _running.pop(task_id, None)
    text = json.dumps(result, default=str) if isinstance(result, (dict, list)) else str(result)
    if ctx.a2a_watch_id:
        # a watch armed for this task: it stays working until the watch first fires (sajha/a2a/watches.py)
        from sajha.a2a.watches import armed_message
        saved = await finish(state='working', artifact=text_artifact(text, result),
                             metadata={'watch_id': ctx.a2a_watch_id},
                             message=armed_message(getattr(ctx, 'a2a_fire_mode', 'first')), final=False)
        if saved is None:                 # cancelled while the watch was being armed: it goes too
            from sajha.a2a.watches import delete_watch
            await run_in_threadpool(delete_watch, ctx.a2a_watch_id, working.caller_agent)
        return
    await finish(state='completed', artifact=text_artifact(text, result))


async def _message_send(params: dict, auth: AuthContext) -> dict:
    """message/send (and the legacy tasks/send): run the message and answer with the Task."""
    task, run = await _begin(params, auth)
    await run
    t = await run_in_threadpool(a2a_tasks.load, task.id)
    return a2a_tasks.view(t or task)


_background: set = set()           # running message/stream jobs (a reference keeps each alive)
_running: Dict[str, Any] = {}      # task id -> the tool context of its call running on this worker


def _check_stream_room() -> None:
    from sajha.core.change_bus import get_change_bus
    from sajha.core.config import _int
    if get_change_bus().subscriber_count >= max(1, _int('mcp.subscriptions.max_streams', 1000)):
        raise A2AError(-32000, 'Too many open streams; retry later (mcp.subscriptions.max_streams)')


async def _message_stream(req_id, params: dict, auth: AuthContext):
    """message/stream: the Task first, then its status and artifact updates, the last one final."""
    _check_stream_room()
    task, run = await _begin(params, auth)
    stream = _follow(req_id, task.id, 0, [a2a_tasks.view(task)])
    job = asyncio.ensure_future(run)            # the task runs on, whether or not the client stays
    _background.add(job)
    job.add_done_callback(_background.discard)
    return stream


async def _tasks_resubscribe(req_id, params: dict, auth: AuthContext):
    """tasks/resubscribe: the Task as it is now, then its events from here on (the final one if it is over)."""
    _check_stream_room()

    def snapshot():
        task = _own_task(params, auth)
        from sajha.a2a.watches import reconcile
        task = reconcile(task)
        _, last = a2a_tasks.read_events(task.id, 0)
        return task, last
    task, last = await run_in_threadpool(snapshot)
    first = [a2a_tasks.view(task)]
    if task.state in a2a_tasks.TERMINAL:
        first.append(a2a_tasks.status_event(task, True))
    return _follow(req_id, task.id, last, first)


def _follow(req_id, task_id: str, after: int, first: list) -> StreamingResponse:
    """An SSE stream of JSON-RPC responses: ``first``, then the task's events after ``after`` until a
    final status update, the stream's lifetime (``a2a.streaming.max_stream_seconds``) or shutdown;
    a comment line every ``a2a.streaming.keepalive_seconds`` while idle."""
    from sajha.core.change_bus import TASK, get_change_bus

    def frame(result: Dict[str, Any]) -> str:
        return 'data: ' + json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': result}, default=str) + '\n\n'

    async def gen():
        sub = get_change_bus().subscribe([TASK], task_ids=[a2a_tasks.wake_key(task_id)])
        try:
            for item in first:
                yield frame(item)
            if first and first[-1].get('kind') == 'status-update' and first[-1].get('final'):
                return
            cursor = after
            deadline = time.monotonic() + _max_stream_seconds()
            keepalive = _keepalive_seconds()
            while True:
                events, _ = await run_in_threadpool(a2a_tasks.read_events, task_id, cursor)
                for seq, ev in events:
                    cursor = seq
                    yield frame(ev)
                    if ev.get('kind') == 'status-update' and ev.get('final'):
                        return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                try:
                    woke = await asyncio.wait_for(sub.get(), timeout=min(keepalive, remaining))
                except asyncio.TimeoutError:
                    yield ': keep-alive\n\n'
                    continue
                if woke is None:                # the server is shutting down
                    return
        finally:
            sub.close()

    return StreamingResponse(gen(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


# ── Method Handlers ──────────────────────────────────────────────

def _own_task(params: dict, auth: AuthContext):
    task_id = params.get('id') or params.get('taskId')
    if not task_id or not isinstance(task_id, str):
        raise A2AError(INVALID_PARAMS, 'Task ID required')
    task = a2a_tasks.load(task_id)
    if task is None or not _owns(auth, task):
        raise A2AError(TASK_NOT_FOUND, f'Task {task_id} not found')
    return task


def _tasks_get(params: dict, auth: AuthContext) -> dict:
    """Get task status by ID."""
    from sajha.a2a.watches import reconcile
    return a2a_tasks.view(reconcile(_own_task(params, auth)))


def _tasks_cancel(params: dict, auth: AuthContext) -> dict:
    """Cancel a running task (a watch bound to it is deleted)."""
    task = _own_task(params, auth)
    if task.state in a2a_tasks.TERMINAL:
        raise A2AError(TASK_NOT_CANCELABLE, f'Task already in terminal state: {a2a_tasks.spec_state(task.state)}')
    done = a2a_tasks.change(task.id, state='cancelled', only_if_active=True)
    if done is None:
        raise A2AError(TASK_NOT_CANCELABLE, 'Task cannot be canceled')
    running = _running.get(task.id)
    if running is not None:
        running.cancel()
    from sajha.a2a.watches import delete_for
    delete_for(done, _caller(auth))
    return a2a_tasks.view(done)


def _push_task(params: dict, auth: AuthContext, key: str = 'id'):
    if not push.enabled():
        raise A2AError(PUSH_NOT_SUPPORTED, 'Push Notification is not supported (a2a.push.enabled is off)')
    return _own_task({'id': params.get(key)}, auth)


def _push_set(params: dict, auth: AuthContext) -> dict:
    task = _push_task(params, auth, 'taskId')
    return push.set_config(task.id, _caller(auth), params.get('pushNotificationConfig'))


def _push_get(params: dict, auth: AuthContext) -> dict:
    task = _push_task(params, auth)
    try:
        return push.get_config(task.id, _caller(auth), params.get('pushNotificationConfigId'))
    except push.PushError as e:
        raise A2AError(TASK_NOT_FOUND, str(e))


def _push_list(params: dict, auth: AuthContext) -> list:
    task = _push_task(params, auth)
    return push.list_configs(task.id, _caller(auth))


def _push_delete(params: dict, auth: AuthContext) -> None:
    task = _push_task(params, auth)
    push.delete_config(task.id, _caller(auth), params.get('pushNotificationConfigId'))
    return None


def _caller(auth: AuthContext) -> str:
    return (auth.user_id if auth.authenticated else None) or 'anonymous'


def _owns(auth: AuthContext, task: A2ATask) -> bool:
    """Admins see every task; anyone else only the tasks they submitted."""
    return bool(auth.authenticated and auth.is_admin) or task.caller_agent == _caller(auth)


def _task_to_response(task: A2ATask) -> dict:
    """Convert A2ATask to A2A protocol response format (sajha/a2a/tasks.py ``view``)."""
    return a2a_tasks.view(task)


_STREAM_METHODS = ('message/stream', 'tasks/resubscribe')

_A2A_METHODS = {
    'message/send': _message_send,
    'tasks/send': _message_send,                # the name before A2A 0.2
    'message/stream': _message_stream,
    'tasks/resubscribe': _tasks_resubscribe,
    'tasks/get': _tasks_get,
    'tasks/cancel': _tasks_cancel,
    'tasks/pushNotificationConfig/set': _push_set,
    'tasks/pushNotificationConfig/get': _push_get,
    'tasks/pushNotificationConfig/list': _push_list,
    'tasks/pushNotificationConfig/delete': _push_delete,
}


# ═══════════════════════════════════════════════════
# OAuth discovery
# ═══════════════════════════════════════════════════
# /.well-known/openid-configuration, /.well-known/oauth-protected-resource and
# /.well-known/oauth-client/{id} are intentionally NOT served: SAJHA does not
# run an OAuth authorization server, and the documents previously served here
# advertised /oauth/* endpoints that never existed.  /mcp authenticates with
# SAJHA JWTs or API keys (Authorization: Bearer / X-API-Key); MCP clients
# treat a 404 on the protected-resource metadata URL as "no OAuth".
