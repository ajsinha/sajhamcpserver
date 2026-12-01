"""
SAJHA MCP Server — Streams admin: the console pages and their JSON API (administrators only).
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

  GET    /admin/streams                          overview: state (or why off), backend, live topics
  GET    /admin/streams/topics                   topics: enable, retention, TTL, materialize, purge
  GET    /admin/streams/subscriptions            open subscriptions; force-close
  GET    /admin/streams/watches                  watches: pause, resume, delete, fire history
  GET    /admin/streams/settings                 every streams.* key: configured, override, effective

  GET    /api/streams/overview
  GET    /api/streams/topics                     POST /api/streams/topics/{topic}   (enabled, retention, ttl, materialized)
  POST   /api/streams/topics/{topic}/purge
  GET    /api/streams/subscriptions              POST /api/streams/subscriptions/{id}/close {reason}
  GET    /api/streams/watches                    POST /api/streams/watches/{id}/pause | /resume
  DELETE /api/streams/watches/{id}               GET  /api/streams/watches/{id}/fires
  GET    /api/streams/settings                   POST /api/streams/settings {changes: {key: value|null}}

Every change is audited; session callers send the page's CSRF token (``X-CSRF-Token``).
Design: docs/architecture/Streaming Tools.md §11.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from sajha.app import render
from sajha.auth import AuthContext, require_admin

logger = logging.getLogger(__name__)
router = APIRouter(tags=['streams'])


def _csrf(request: Request, auth: AuthContext) -> Optional[JSONResponse]:
    from sajha.routes.policy_routes import _csrf_ok
    if _csrf_ok(request, auth, request.headers.get('X-CSRF-Token')):
        return None
    return JSONResponse({'success': False, 'error': 'missing or invalid X-CSRF-Token (reload the page)'},
                        status_code=403)


async def _body(request: Request) -> Dict[str, Any]:
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _audit(auth: AuthContext, what: str, details: Any = None) -> None:
    try:
        from sajha.core.audit import AuditLogger
        AuditLogger().config_changed(f'streams.{what}', by_user=auth.user_id,
                                     details=json.dumps(details, default=str)[:2000] if details else None)
    except Exception as e:
        logger.debug(f'streams audit: {e}')


async def _run(fn, *args) -> JSONResponse:
    try:
        result = await run_in_threadpool(fn, *args)
    except ValueError as e:
        return JSONResponse({'success': False, 'error': str(e)}, status_code=400)
    except Exception as e:
        logger.error(f'streams admin: {e}', exc_info=True)
        return JSONResponse({'success': False, 'error': f'{e.__class__.__name__}: {e}'}, status_code=500)
    return JSONResponse(dict({'success': True}, **result) if isinstance(result, dict) else
                        {'success': True, 'items': result})


def _svc():
    """The stream service when streams are on here; None otherwise (pages show why)."""
    from sajha.streams import gate
    if not gate.is_on():
        return None
    from sajha.streams.service import get_service
    from sajha.app import tools_registry
    svc = get_service()
    if svc.registry is None:
        svc.registry = tools_registry
    return svc


# ── views ─────────────────────────────────────────────────────────────

def overview() -> Dict[str, Any]:
    from sajha.streams import gate, settings
    st = gate.status()
    out: Dict[str, Any] = {'state': st['state'], 'reason': st['reason'], 'backend': st.get('backend'),
                           'per_process': st.get('per_process'), 'notice': st.get('notice'),
                           'enabled_config': settings.enabled(), 'topics': [], 'counts': {}}
    try:
        from sajha.core.state import WORKER_ID, configured_backend
        out['worker'] = WORKER_ID
        out['backend'] = out['backend'] or configured_backend()
    except Exception:
        pass
    svc = _svc()
    if svc is None:
        return out
    subs = svc.admin_subscriptions()
    per_topic: Dict[str, int] = {}
    for s in subs:
        per_topic[s.get('topic') or ''] = per_topic.get(s.get('topic') or '', 0) + 1
    now = time.time()
    for t in svc.live_topics():
        tool = svc._tool(t.get('tool') or '')
        kind = (((tool.config or {}).get('stream') or {}).get('source') or {}).get('type') if tool else None
        out['topics'].append(dict(t, kind=kind, subscribers=per_topic.get(t['name'], 0),
                                  lag_seconds=round(now - t['last_event'], 1) if t.get('last_event') else None))
    watches = _watch_service()
    out['counts'] = {'topics': len(out['topics']), 'subscriptions': len(subs),
                     'sources_here': len(svc._running), 'streaming_tools': len(svc.streaming_tools()),
                     'watches': len(watches.admin_list()) if watches else 0}
    try:
        from sajha import notices
        out['notices'] = notices.list_notices(source='streams')
    except Exception:
        out['notices'] = []
    return out


def topics_view() -> Dict[str, Any]:
    from sajha.streams import gate, settings, topics
    records = topics.all_records()
    rows: Dict[str, Dict[str, Any]] = {}
    families: List[Dict[str, Any]] = []
    svc = _svc()
    if svc is not None:
        for tool in svc.streaming_tools():
            block = tool.config.get('stream') or {}
            base = str(block.get('topic') or tool.name)
            kind = (block.get('source') or {}).get('type')
            if '{' in base:
                families.append({'tool': tool.name, 'template': base, 'kind': kind,
                                 'connection': (block.get('source') or {}).get('connection')})
            else:
                rows.setdefault(base, {'base': base, 'tool': tool.name, 'kind': kind})
        for t in svc.live_topics():
            r = rows.setdefault(t['base'], {'base': t['base'], 'tool': t.get('tool')})
            r['instances'] = r.get('instances', 0) + 1
            h = t.get('health') or {}            # a broker source run here: its decoders, lag, selector, depth
            if h.get('decoders'):
                r['decoders'] = h['decoders']
            if h.get('lag') is not None:
                r['lag'] = h['lag']
            for k in ('selector', 'depth'):    # a selector pushed to the broker; a browsed queue's depth
                if h.get(k) is not None:
                    r[k] = h[k]
            r['size'] = r.get('size', 0) + int(t.get('size') or 0)
            r['last_event'] = max(r.get('last_event') or 0, t.get('last_event') or 0) or None
            r['oldest'] = t.get('oldest') if not r.get('oldest') else min(r['oldest'], t.get('oldest') or r['oldest'])
    for base, rec in records.items():
        rows.setdefault(base, {'base': base, 'tool': rec.get('tool')})
    try:
        from sajha.streams.decoders import failures
        decode_failures = failures()
    except Exception:
        decode_failures = {}
    for base, r in rows.items():
        if decode_failures.get(base):
            r['decode_failures'] = decode_failures[base]
        rec = records.get(base)
        r['record'] = rec
        r['enabled'] = topics.enabled(base)
        r['materialized'] = topics.materialized(base)
        r['retention'] = topics.retention(base)
        r['idle_ttl'] = topics.idle_ttl(base)
    return {'state': gate.status()['state'], 'reason': gate.status()['reason'],
            'topics': sorted(rows.values(), key=lambda r: r['base']), 'families': families,
            'ceilings': {'max_events': settings.get('retention.max_events_limit'),
                         'max_age_seconds': settings.get('retention.max_age_limit_seconds'),
                         'topic_idle_seconds': settings.get('ttl.topic_idle_seconds')},
            'default_enabled': settings.get('topics.default_enabled'),
            'allow_materialize': settings.get('topics.allow_materialize')}


def _watch_service():
    try:
        from sajha.streams import gate
        if not gate.is_on():
            return None
        from sajha.streams.watches import get_watch_service
        return get_watch_service()
    except Exception:
        return None


def _user(auth: AuthContext) -> Dict[str, Any]:
    return {'user_id': auth.user_id, 'user_name': auth.user_name, 'roles': auth.roles}


async def _page(request: Request, auth: AuthContext, template: str, here: str, view: Dict[str, Any]):
    from sajha.routes.policy_routes import csrf_token
    return render(request, template, {'user': _user(auth), 'is_admin': True, 'csrf': csrf_token(request, auth),
                                      'st_here': here, 'view': view})


# ── pages ─────────────────────────────────────────────────────────────

@router.get('/admin/streams')
async def admin_streams_page(request: Request, auth: AuthContext = Depends(require_admin)):
    return await _page(request, auth, 'admin/streams_overview.html', '/admin/streams',
                       await run_in_threadpool(overview))


@router.get('/admin/streams/topics')
async def admin_streams_topics_page(request: Request, auth: AuthContext = Depends(require_admin)):
    view = await run_in_threadpool(topics_view)
    view['filter'] = request.query_params.get('connection') or ''
    return await _page(request, auth, 'admin/streams_topics.html', '/admin/streams/topics', view)


@router.get('/admin/streams/subscriptions')
async def admin_streams_subscriptions_page(request: Request, auth: AuthContext = Depends(require_admin)):
    from sajha.streams import gate
    svc = await run_in_threadpool(_svc)
    subs = await run_in_threadpool(svc.admin_subscriptions) if svc else []
    remote = await run_in_threadpool(_remote_handles)
    return await _page(request, auth, 'admin/streams_subscriptions.html', '/admin/streams/subscriptions',
                       {'state': gate.status()['state'], 'reason': gate.status()['reason'], 'subscriptions': subs,
                        'remote': remote, 'now': time.time()})


def _remote_handles() -> List[Dict[str, Any]]:
    """Streams this server's users hold at other instances of a SAJHA Net (Streaming Tools.md §15)."""
    try:
        from sajha.net.integration.streams import admin_remote
        return admin_remote()
    except Exception as e:
        logger.debug(f'streams: remote handles: {e}')
        return []


@router.get('/admin/streams/watches')
async def admin_streams_watches_page(request: Request, auth: AuthContext = Depends(require_admin)):
    from sajha.streams import gate, settings
    ws = await run_in_threadpool(_watch_service)
    items = await run_in_threadpool(ws.admin_list) if ws else []
    return await _page(request, auth, 'admin/streams_watches.html', '/admin/streams/watches',
                       {'state': gate.status()['state'], 'reason': gate.status()['reason'],
                        'watches_enabled': settings.get('watches.enabled'), 'watches': items, 'now': time.time()})


@router.get('/admin/streams/settings')
async def admin_streams_settings_page(request: Request, auth: AuthContext = Depends(require_admin)):
    from sajha.streams import gate, settings
    return await _page(request, auth, 'admin/streams_settings.html', '/admin/streams/settings',
                       {'state': gate.status()['state'], 'reason': gate.status()['reason'],
                        'settings': settings.describe_all(), 'meta': settings.overrides_meta()})


# ── API ───────────────────────────────────────────────────────────────

@router.get('/api/streams/overview')
async def streams_overview(auth: AuthContext = Depends(require_admin)):
    return await _run(overview)


@router.get('/api/streams/topics')
async def streams_topics(auth: AuthContext = Depends(require_admin)):
    return await _run(topics_view)


@router.post('/api/streams/topics/{topic:path}/purge')
async def streams_topic_purge(topic: str, request: Request, auth: AuthContext = Depends(require_admin)):
    bad = _csrf(request, auth)
    if bad:
        return bad
    svc = _svc()
    if svc is None:
        return JSONResponse({'success': False, 'error': 'streams are not on here'}, status_code=409)
    _audit(auth, 'topic.purge', {'topic': topic})
    return await _run(lambda: {'topic': topic, 'instances': svc.purge(topic, auth.user_id)})


@router.post('/api/streams/topics/{topic:path}')
async def streams_topic_update(topic: str, request: Request, auth: AuthContext = Depends(require_admin)):
    bad = _csrf(request, auth)
    if bad:
        return bad
    from sajha.streams import topics
    body = await _body(request)
    changes = {k: v for k, v in body.items() if k in ('enabled', 'materialized', 'retention', 'ttl')}
    _audit(auth, 'topic.update', {'topic': topic, 'changes': changes})
    return await _run(lambda: {'topic': topic, 'record': topics.save(topic, changes, auth.user_id)})


@router.get('/api/streams/subscriptions')
async def streams_subscriptions(auth: AuthContext = Depends(require_admin)):
    svc = _svc()
    return await _run(lambda: {'subscriptions': svc.admin_subscriptions() if svc else [],
                               'remote': _remote_handles()})


@router.post('/api/streams/subscriptions/{sid}/close')
async def streams_subscription_close(sid: str, request: Request, auth: AuthContext = Depends(require_admin)):
    bad = _csrf(request, auth)
    if bad:
        return bad
    svc = _svc()
    if svc is None:
        return JSONResponse({'success': False, 'error': 'streams are not on here'}, status_code=409)
    reason = str((await _body(request)).get('reason') or '')[:200]
    _audit(auth, 'subscription.close', {'id': sid, 'reason': reason})

    def go():
        if not svc.admin_close(sid, reason, auth.user_id):
            raise ValueError('no such subscription (it may have closed already)')
        return {'id': sid, 'closed': True}
    return await _run(go)


@router.get('/api/streams/watches')
async def streams_watches(auth: AuthContext = Depends(require_admin)):
    ws = _watch_service()
    return await _run(lambda: {'watches': ws.admin_list() if ws else []})


@router.get('/api/streams/watches/{wid}/fires')
async def streams_watch_fires(wid: str, auth: AuthContext = Depends(require_admin)):
    ws = _watch_service()
    return await _run(lambda: {'id': wid, 'fires': ws.fires(wid) if ws else []})


async def _watch_action(wid: str, action: str, request: Request, auth: AuthContext):
    bad = _csrf(request, auth)
    if bad:
        return bad
    ws = _watch_service()
    if ws is None:
        return JSONResponse({'success': False, 'error': 'watches are not on here'}, status_code=409)
    _audit(auth, f'watch.{action}', {'id': wid})
    return await _run(lambda: ws.admin_action(wid, action, auth.user_id))


@router.post('/api/streams/watches/{wid}/pause')
async def streams_watch_pause(wid: str, request: Request, auth: AuthContext = Depends(require_admin)):
    return await _watch_action(wid, 'pause', request, auth)


@router.post('/api/streams/watches/{wid}/resume')
async def streams_watch_resume(wid: str, request: Request, auth: AuthContext = Depends(require_admin)):
    return await _watch_action(wid, 'resume', request, auth)


@router.delete('/api/streams/watches/{wid}')
async def streams_watch_delete(wid: str, request: Request, auth: AuthContext = Depends(require_admin)):
    return await _watch_action(wid, 'delete', request, auth)


@router.get('/api/streams/settings')
async def streams_settings(auth: AuthContext = Depends(require_admin)):
    from sajha.streams import settings
    return await _run(lambda: {'settings': settings.describe_all(), 'meta': settings.overrides_meta()})


@router.post('/api/streams/settings')
async def streams_settings_update(request: Request, auth: AuthContext = Depends(require_admin)):
    bad = _csrf(request, auth)
    if bad:
        return bad
    from sajha.streams import settings
    changes = (await _body(request)).get('changes')
    if not isinstance(changes, dict) or not changes:
        return JSONResponse({'success': False, 'error': 'changes: {key: value, or null to restore}'}, status_code=400)
    changes = {str(k).removeprefix('streams.'): v for k, v in changes.items()}
    _audit(auth, 'settings.update', {'changes': changes})

    def go():
        new = settings.save_overrides(changes, auth.user_id)
        from sajha.streams.runtime import apply
        apply()
        return {'overrides': new}
    return await _run(go)
