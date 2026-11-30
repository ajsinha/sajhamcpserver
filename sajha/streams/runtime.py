"""
SAJHA MCP Server — streaming at start-up, on settings changes and at shutdown.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

:func:`init_streams` runs once at start-up after the tool registry is loaded. With
``streams.enabled`` false it does nothing (no thread, no service). Otherwise it raises or clears the
"off with a reason" notices, starts the service when streams can work here, and re-applies the
gate to the registry whenever the settings change on any worker.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from sajha.streams import gate, settings

logger = logging.getLogger(__name__)

_registry: Any = None


def _notices(st: Dict[str, Any]) -> None:
    try:
        from sajha import notices
        for nid in (gate.NOTICE_BACKEND, gate.NOTICE_SECRET):
            if st.get('notice') != nid:
                notices.clear_notice(nid)
        if st.get('notice'):
            title = ('Streaming tools are off: the state backend has no event log'
                     if st['notice'] == gate.NOTICE_BACKEND else 'Streaming tools are off: no cursor secret')
            notices.raise_notice(st['notice'], severity='warning', source='streams', title=title,
                                 detail=st['reason'], link='/admin/streams', ttl_minutes=0)
    except Exception as e:
        logger.debug(f'streams notices: {e}')


def apply() -> Dict[str, Any]:
    """Re-apply the settings: notices, the registry gate, the service."""
    st = gate.status()
    _notices(st)
    if _registry is not None:
        try:
            _registry.refresh_stream_gate()
        except Exception as e:
            logger.warning(f'streams: registry gate not refreshed: {e}')
    if st['state'] == 'on':
        from sajha.streams.service import get_service
        svc = get_service()
        if svc.registry is None:
            svc.registry = _registry
        if settings.get('watches.enabled'):
            from sajha.streams.watches import get_watch_service
            get_watch_service()             # evaluates armed watches on the topics this worker sources
    return st


def init_streams(registry: Any) -> Dict[str, Any]:
    global _registry
    _registry = registry
    if not settings.enabled():
        return gate.status()
    st = apply()
    settings.add_listener(apply)
    if st['state'] == 'on':
        from sajha.streams import topics
        if st.get('per_process'):
            logger.info('  Streams: state.backend is memory, so streams are per process (one worker)')
        try:
            from sajha.core.state import get_state_store
            get_state_store().subscribe(topics.CHANNEL, lambda m: topics.invalidate())
        except Exception:
            pass
    return st


def health() -> Dict[str, Any]:
    st = gate.status()
    out = {'state': 'off' if st['state'] == 'off' else ('available' if st['state'] == 'on' else 'unavailable')}
    if st['state'] != 'on' and st['state'] != 'off':
        out['reason'] = st['reason']
    if st['state'] == 'on':
        out['per_process'] = bool(st.get('per_process'))
        try:
            from sajha.streams.service import peek_service
            svc = peek_service()
            if svc is not None:
                out['sources_here'] = len(svc._running)
        except Exception:
            pass
    return out


def shutdown_streams() -> None:
    try:
        from sajha.streams.service import peek_service, set_service
        if peek_service() is not None:
            set_service(None)
    except Exception as e:
        logger.debug(f'streams shutdown: {e}')
