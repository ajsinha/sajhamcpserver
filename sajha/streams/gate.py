"""
SAJHA MCP Server — whether streaming is on, and which streaming tool configs the registry admits.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A streaming tool is an ordinary tool config with a ``stream`` block (docs/architecture/Streaming
Tools.md §1A). The tool registry asks :func:`refusal` before it registers such a config; a
refused config is held back with the reason and re-offered by
:meth:`ToolsRegistry.refresh_stream_gate` whenever the settings change. Nothing here imports the
streaming service.

States (:func:`status`):

* ``off``          ``streams.enabled`` is false: no streaming tool, no shared stream tool.
* ``unavailable``  enabled, but it cannot work here (a state backend without an event log, such
                   as ``database`` on PostgreSQL before the operator applied the log tables, or a
                   shared backend without ``streams.cursor_secret``): only the two discovery tools
                   are registered and they answer with the reason; a system notice says why.
* ``on``           everything its feature switches allow.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from sajha.streams import settings

#: shared tools by role (``stream.shared`` in their configs)
DISCOVERY_ROLES = ('list_sources', 'describe')
SHARED_ROLES = ('read', 'close', 'list', 'list_sources', 'describe', 'watch', 'sql')

NOTICE_BACKEND = 'streams.backend_unsupported'
NOTICE_SECRET = 'streams.cursor_secret_missing'


def status() -> Dict[str, Any]:
    """``{state, reason, notice, backend, per_process}`` (see the module docstring)."""
    if not settings.enabled():
        return {'state': 'off', 'reason': 'streams.enabled is false', 'notice': None,
                'backend': None, 'per_process': None}
    try:
        from sajha.core.state import get_state_store
        store = get_state_store()
        backend, supports = store.backend, bool(getattr(store, 'supports_log', False))
    except Exception as e:
        return {'state': 'unavailable', 'reason': f'the state store is not available: {e}',
                'notice': NOTICE_BACKEND, 'backend': None, 'per_process': None}
    if not supports:
        why = getattr(store, 'log_unavailable_reason', '') or 'it has no stream event log'
        return {'state': 'unavailable', 'notice': NOTICE_BACKEND, 'backend': backend, 'per_process': None,
                'reason': f'state.backend is {backend!r}: {why}'}
    if backend != 'memory' and not settings.configured('cursor_secret'):
        return {'state': 'unavailable', 'notice': NOTICE_SECRET, 'backend': backend, 'per_process': False,
                'reason': (f'state.backend is {backend!r} but streams.cursor_secret is not set; every worker '
                           'must sign cursors with the same secret (set SAJHA_STREAMS_CURSOR_SECRET)')}
    return {'state': 'on', 'reason': '', 'notice': None, 'backend': backend, 'per_process': backend == 'memory'}


def is_on() -> bool:
    return status()['state'] == 'on'


def refusal(config: Dict[str, Any]) -> Optional[str]:
    """Why the registry must not register this config now (None: admit it). Only configs with a
    ``stream`` block are asked."""
    block = config.get('stream') if isinstance(config, dict) else None
    if not isinstance(block, dict):
        return None
    st = status()
    shared = block.get('shared')
    if st['state'] == 'off':
        return st['reason']
    if shared:
        if shared not in SHARED_ROLES:
            return f'unknown shared stream tool role {shared!r}'
        if st['state'] != 'on' and shared not in DISCOVERY_ROLES:
            return st['reason']
        if shared == 'watch' and not settings.get('watches.enabled'):
            return 'streams.watches.enabled is off'
        if shared == 'sql' and not settings.get('sql.enabled'):
            return 'streams.sql.enabled is off'
        return None
    if st['state'] != 'on':
        return st['reason']
    source = block.get('source')
    if not isinstance(source, dict):
        return 'stream.source is missing'
    kind = str(source.get('type') or ('custom' if source.get('implementation') else '')).strip()
    if not kind:
        return 'stream.source.type is missing'
    if not settings.source_kind_enabled(kind):
        return f'streams.sources.{kind}.enabled is off'
    return None
