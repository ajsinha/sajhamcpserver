"""
SAJHA MCP Server — the one generic class behind every streaming tool, and the shared stream tools.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A streaming tool is an ordinary tool config naming ``sajha.streams.tool.StreamingTool`` with a
``stream`` block (docs/architecture/Streaming Tools.md §1A, §3). Calling it opens a subscription
and returns the handle, a cursor and a first result. The shared tools (``sajha_stream_read``,
``_close``, ``_list``, ``_list_sources``, ``_describe``) are config files in the ``sajha`` tool
folder naming :class:`SharedStreamTool` with ``"stream": {"shared": "<role>"}``; the registry
admits them only while streams are on (sajha/streams/gate.py).
"""

from __future__ import annotations

from typing import Any, Dict, List

from sajha.tools.base_mcp_tool import BaseMCPTool

#: arguments every streaming tool accepts besides its own (added to its inputSchema when absent)
COMMON_ARGS: Dict[str, Any] = {
    'mode': {'type': 'string', 'enum': ['state', 'digest', 'events'],
             'description': 'state: latest event per key; digest: a summary of the window; events: raw events. '
                            'Default: state for keyed streams, else digest.'},
    'start': {'description': "Where reading starts: 'now' (default), 'earliest', or {last: N}, {seconds_back: N}, "
                             '{time: <epoch seconds>}.',
              'anyOf': [{'type': 'string', 'enum': ['now', 'earliest']}, {'type': 'object'}]},
    'max_events': {'type': 'integer', 'minimum': 1, 'description': 'Most events in one result (events mode).'},
    'max_rows': {'type': 'integer', 'minimum': 1, 'description': 'Most rows in one result (state mode).'},
    'filter': {'type': 'object', 'description': 'Conditions on event fields, e.g. {"magnitude": {"min": 5}} '
                                                '(eq, ne, enum, not_in, min, max, gt, lt, pattern, ...).'},
    'fields': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Only these fields of each event.'},
    'order_by': {'type': 'string', 'description': 'State mode: a field to sort rows by; prefix - for descending.'},
    'window_seconds': {'type': 'number', 'minimum': 1, 'description': 'Digest mode: tumbling windows of this length.'},
}

READ_ONLY = {'readOnlyHint': True, 'idempotentHint': False, 'openWorldHint': True}


def validate_block(name: str, config: Dict[str, Any]) -> List[str]:
    """Problems that keep a streaming tool config from loading (checked when the registry loads it; the
    schema linter has no stream rule yet)."""
    block = config.get('stream')
    out: List[str] = []
    if not isinstance(block, dict):
        return ['stream block is missing']
    if config.get('cache_ttl'):
        out.append('a streaming tool must not set cache_ttl (no output cache)')
    ann = config.get('annotations') or {}
    if ann.get('readOnlyHint') is not True:
        out.append('a streaming tool must declare annotations.readOnlyHint: true (reading never changes the source)')
    if not isinstance(block.get('retention'), dict) or not block['retention']:
        out.append('stream.retention (max_events and/or max_age_seconds) is required')
    if not isinstance(block.get('read'), dict) or not block['read'].get('max_events') \
            or not block['read'].get('max_bytes'):
        out.append('stream.read.max_events and stream.read.max_bytes are required')
    src = block.get('source')
    if not isinstance(src, dict) or not (src.get('type') or src.get('implementation')):
        out.append('stream.source with a type (or implementation) is required')
    else:
        try:
            from sajha.streams.sources import source_class
            out.extend(source_class(src).validate(src))
        except Exception as e:
            out.append(f'stream.source: {e}')
    from sajha.streams.digest import validate as _vd
    out.extend(_vd((block.get('digest') or {}).get('fields')))
    conf = block.get('conflate')
    if conf is not None:
        if not isinstance(conf, dict) or not conf.get('key') or not isinstance(conf.get('interval_ms'), int) \
                or conf['interval_ms'] <= 0:
            out.append('stream.conflate must be {key: "$.path", interval_ms: <positive whole number>}')
        else:
            try:
                from sajha.streams import paths as _paths
                _paths.parse(conf['key'])
            except ValueError as e:
                out.append(f'stream.conflate.key: {e}')
    modes = block.get('modes')
    if modes is not None and (not isinstance(modes, list) or any(m not in ('state', 'digest', 'events') for m in modes)):
        out.append('stream.modes must be a list of state, digest, events')
    elif isinstance(modes, list) and not modes:
        out.append('stream.modes is empty: offer at least one of state, digest, events')
    if 'state' in (modes or []) and not block.get('key_field'):
        out.append('stream.modes includes state, which needs stream.key_field')
    dm = block.get('default_mode')
    if dm is not None:
        offered = modes if isinstance(modes, list) else ['digest', 'events']
        if dm not in ('state', 'digest', 'events') or dm not in offered:
            out.append(f'stream.default_mode must be one of the stream\'s modes ({", ".join(map(str, offered))})')
        elif dm == 'state' and not block.get('key_field'):
            out.append('stream.default_mode is state, which needs stream.key_field')
    return out


class StreamingTool(BaseMCPTool):
    """Every streaming tool: calling it opens a stream."""

    def __init__(self, config: Dict[str, Any] = None):
        super().__init__(config)
        # a broker connection's generated stream tool is named <connection>__stream, as its other tools
        self.namespaced_name = bool((self.config.get('connector') or {}).get('connection'))
        problems = validate_block(self.name, self.config)
        if problems:
            raise ValueError(f'streaming tool {self.name}: ' + '; '.join(problems))
        schema = dict(self._input_schema or {'type': 'object', 'properties': {}})
        props = dict(schema.get('properties') or {})
        for k, v in COMMON_ARGS.items():
            props.setdefault(k, v)
        schema['properties'] = props
        schema.setdefault('type', 'object')
        self._input_schema = schema

    def get_input_schema(self) -> Dict:
        return self._input_schema

    def get_output_schema(self) -> Dict:
        return self._output_schema or {}

    def execute(self, arguments: Dict[str, Any]) -> Any:
        from sajha.streams.service import get_service
        return get_service().open(self, arguments or {})


class SharedStreamTool(BaseMCPTool):
    """``sajha_stream_read`` and the other shared tools, by ``stream.shared`` role."""

    def __init__(self, config: Dict[str, Any] = None):
        super().__init__(config)
        self.role = ((self.config.get('stream') or {}).get('shared') or '').strip()
        if self.role not in ('read', 'close', 'list', 'list_sources', 'describe', 'watch', 'sql'):
            raise ValueError(f'{self.name}: stream.shared must be read, close, list, list_sources, describe, watch or sql')

    def get_input_schema(self) -> Dict:
        return self._input_schema or {'type': 'object', 'properties': {}}

    def get_output_schema(self) -> Dict:
        return self._output_schema or {}

    def execute(self, arguments: Dict[str, Any]) -> Any:
        from sajha.streams import gate
        args = arguments or {}
        if self.role in ('list_sources', 'describe') and not gate.is_on():
            st = gate.status()
            return {'available': False, 'reason': st['reason'], 'state': st['state']}
        remote = _remote(self.role, args)               # a stream held at another instance of a SAJHA Net
        if remote is not None:
            return remote
        from sajha.streams.service import get_service
        svc = get_service()
        if self.role == 'read':
            return svc.read(args)
        if self.role == 'close':
            return svc.close(args)
        if self.role == 'list':
            out = svc.list_mine()
            more = _remote_list('subscriptions')
            if more:
                out = dict(out, subscriptions=out['subscriptions'] + more, count=out['count'] + len(more))
            return out
        if self.role == 'watch':
            from sajha.streams.watches import get_watch_service
            out = get_watch_service().tool_call(args)
            if (args.get('action') or 'create') == 'list':
                more = _remote_list('watches')
                if more:
                    out = dict(out, watches=list(out.get('watches') or []) + more)
            return out
        if self.role == 'sql':
            return svc.sql(args)
        if self.role == 'list_sources':
            return list_sources(svc)
        return describe(svc, args.get('tool'))


def _net_streams():
    """SAJHA Net's streams across a net (sajha/net/integration/streams.py), when it is installed."""
    try:
        from sajha.net.integration import streams
        return streams
    except Exception:
        return None


def _remote(role: str, args: Dict[str, Any]) -> Any:
    """The answer for a remote handle (``sn_``), a remote watch (``wn_``) or a watch on another instance's
    streaming tool; None for a local call."""
    sid, wid = args.get('stream_id'), args.get('watch_id')
    if not ((isinstance(sid, str) and sid.startswith('sn_')) or (isinstance(wid, str) and wid.startswith('wn_'))
            or (role == 'watch' and (args.get('action') or 'create') == 'create')):
        return None
    ns = _net_streams()
    return ns.dispatch(role, args) if ns is not None else None


def _remote_list(what: str) -> List[Dict[str, Any]]:
    ns = _net_streams()
    if ns is None:
        return []
    try:
        return ns.remote_subscriptions() if what == 'subscriptions' else ns.remote_watches()
    except Exception:
        return []


def _callable(tool) -> bool:
    from sajha.observability.caller import current
    return current().can_execute(tool.name) is not False


def list_sources(svc) -> Dict[str, Any]:
    from sajha.streams import topics
    out = []
    for tool in svc.streaming_tools():
        if not _callable(tool):
            continue
        block = tool.config['stream']
        out.append({'tool': tool.name, 'title': tool.config.get('title') or '',
                    'summary': (tool.description or '').split('\n')[0][:240],
                    'source_kind': (block.get('source') or {}).get('type') or 'custom',
                    'key_arguments': block.get('key') or [], 'modes': svc.modes_for(block),
                    'topic': block.get('topic') or tool.name,
                    'topic_enabled': topics.enabled(block.get('topic') or tool.name)})
    return {'available': True, 'sources': sorted(out, key=lambda s: s['tool']), 'count': len(out),
            'next': 'sajha_stream_describe {"tool": ...}, then call the tool to open a stream'}


def describe(svc, name: Any) -> Dict[str, Any]:
    from sajha.streams import settings, topics
    from sajha.streams.service import StreamError
    if not isinstance(name, str) or not name:
        raise StreamError('tool (a streaming tool name from sajha_stream_list_sources) is required')
    tool = svc._tool(name)
    if tool is None or not _callable(tool):
        raise StreamError(f'{name} is not a streaming tool you can use')
    block = svc.block_of(name)
    declared = block.get('modes') or ['digest', 'events']
    refused = {}
    for m in ('state', 'digest', 'events'):
        if m in svc.modes_for(block):
            continue
        if m not in declared:
            refused[m] = 'not offered by this stream'
        elif m == 'state' and not block.get('key_field'):
            refused[m] = 'this stream has no key field'
        else:
            refused[m] = f'switched off (streams.modes.{m})'
    base = block.get('topic') or name
    live = [t for t in svc.live_topics() if t.get('base') == base]
    r = block.get('read') or {}
    return {'tool': name, 'description': tool.description, 'source_kind': (block.get('source') or {}).get('type'),
            'key_arguments': block.get('key') or [], 'key_field': block.get('key_field'),
            'event_schema': block.get('event_schema'), 'modes': svc.modes_for(block), 'modes_refused': refused,
            'default_mode': svc.default_mode(block) if svc.modes_for(block) else None,
            'retention': topics.retention(base, block), 'topic': base, 'topic_enabled': topics.enabled(base),
            'limits': {'max_events': min(int(r.get('max_events') or 10 ** 9), settings.get('limits.max_events_per_read')),
                       'max_bytes': min(int(r.get('max_bytes') or 10 ** 9), settings.get('limits.max_result_bytes')),
                       'max_wait_ms': (min(int(r.get('max_wait_ms') or 10 ** 9), settings.get('long_poll.max_wait_ms'))
                                       if settings.get('long_poll.enabled') else 0),
                       'max_state_rows': settings.get('limits.max_state_rows')},
            'freshness': {t['name']: {'last_event': t.get('last_event'), 'events': t.get('size')} for t in live[:20]},
            'how': 'Call the tool to open (returns stream_id and cursor); read more with sajha_stream_read '
                   '{stream_id, cursor, wait_ms}; close with sajha_stream_close.'}
