"""
SAJHA MCP Server — Studio "Stream" creator: the page and its JSON endpoints.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Needs the ``studio:stream`` permission (or ``studio:*``; admins always), and exists only while streams
are on (``streams.enabled``) and ``streams.studio.enabled`` allows it; otherwise every route answers 404
(``sajha.auth.creator_off``).

  GET  /studio/stream                          the page
  GET  /api/studio/stream/options              source kinds (from the registry) and their forms, tools,
                                               connections, resources, modes, ceilings
  GET  /api/studio/stream/tools/{name}         a tool to poll: its input properties and output list paths
  GET  /api/studio/stream/topics?connection=   a broker connection's allowed topics
  GET  /api/studio/stream/tables?connection=   a SQL connection's allowed tables (a change feed)
  POST /admin/studio/stream/build              {form} -> {config, check, hash, policy}
  POST /admin/studio/stream/deploy             {form, hash, approve} -> written into the folder and loaded

Served through studio_routes.router. Guide: docs/studio/MCP Studio Stream Tool Creator Guide.md.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from sajha.app import render
from sajha.auth import AuthContext, require_creator

logger = logging.getLogger(__name__)

pages = APIRouter(prefix='/studio', tags=['studio'])
actions = APIRouter(prefix='/admin/studio/stream', tags=['studio'])
reads = APIRouter(prefix='/api/studio/stream', tags=['studio'])
STREAM = require_creator('stream')


async def _body(request: Request) -> Dict[str, Any]:
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


async def _run(fn, *args, **kwargs) -> JSONResponse:
    from sajha.studio.llm_tool_builder import BuildError
    try:
        result = await run_in_threadpool(fn, *args, **kwargs)
    except BuildError as e:
        return JSONResponse({'success': False, 'error': str(e), **e.extra}, status_code=e.status)
    except Exception as e:
        logger.error(f'Stream creator failed: {e}', exc_info=True)
        return JSONResponse({'success': False, 'error': f'{e.__class__.__name__}: {e}'}, status_code=500)
    return JSONResponse({'success': True, **result})


def _form(data: Dict[str, Any]) -> Dict[str, Any]:
    from sajha.studio.llm_tool_builder import BuildError
    if not isinstance(data.get('form'), dict):
        raise BuildError('send {"form": {...}}')
    return data['form']


@pages.get('/stream')
async def studio_stream(request: Request, auth: AuthContext = Depends(STREAM)):
    from sajha.routes.studio_routes import _domain_texts, _tool_folders
    from sajha.studio import stream_tool_builder as b
    return render(request, 'admin/studio/studio_stream.html', {
        'user': {'user_id': auth.user_id, 'user_name': auth.user_name, 'roles': auth.roles},
        'is_admin': auth.is_admin,
        'stream_options': await run_in_threadpool(b.options, auth),
        'tool_folders': await run_in_threadpool(_tool_folders),
        'tool_domain_texts': await run_in_threadpool(_domain_texts),
    })


@reads.get('/options')
async def stream_options(auth: AuthContext = Depends(STREAM)):
    from sajha.studio import stream_tool_builder as b
    return await _run(lambda: {'options': b.options(auth)})


@reads.get('/tools/{name}')
async def stream_tool(name: str, auth: AuthContext = Depends(STREAM)):
    from sajha.studio import stream_tool_builder as b
    return await _run(lambda: {'tool': b.tool_detail(name, auth)})


@reads.get('/topics')
async def stream_topics(request: Request, auth: AuthContext = Depends(STREAM)):
    from sajha.studio import stream_tool_builder as b
    cid = request.query_params.get('connection') or ''
    return await _run(lambda: b.broker_topics(cid, auth))


@reads.get('/tables')
async def stream_tables(request: Request, auth: AuthContext = Depends(STREAM)):
    from sajha.studio import stream_tool_builder as b
    cid = request.query_params.get('connection') or ''
    return await _run(lambda: b.sql_tables(cid, auth))


@actions.post('/build')
async def stream_build(request: Request, auth: AuthContext = Depends(STREAM)):
    from sajha.studio import stream_tool_builder as b
    data = await _body(request)
    return await _run(lambda: b.build(_form(data), auth))


@actions.post('/deploy')
async def stream_deploy(request: Request, auth: AuthContext = Depends(STREAM)):
    from sajha.studio import stream_tool_builder as b
    data = await _body(request)
    return await _run(lambda: b.deploy(_form(data), str(data.get('hash') or ''), data.get('approve') is True, auth))


router = APIRouter()
router.include_router(pages)
router.include_router(actions)
router.include_router(reads)
