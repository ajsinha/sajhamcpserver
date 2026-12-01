"""
SAJHA MCP Server — the ``poll`` source: any request/response tool as a stream, with no code change.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

It calls an existing tool by name through the normal execution path
(``BaseMCPTool.execute_with_tracking``: policy, outbound guard, credentials, breaker, rate limit
and audit all apply) every ``interval_seconds`` (never more often than
``streams.sources.poll.min_interval_seconds``), takes the list at ``items`` from the result, and
emits each item whose ``id`` it has not seen. The wrapped tool is not modified and does not know.

Settings (``stream.source``)::

    {"type": "poll", "tool": "<tool name>", "interval_seconds": 60,
     "items": "$.events",          # where the list is in the result ("$" when the result is the list)
     "id": "$.id",                 # an item's identity (default: a hash of the item)
     "time": "$.time",             # an item's source time (optional)
     "arguments": {...}}           # fixed arguments; the topic's key arguments are added

The call runs as the service identity ``service:streams`` allowed to run that one tool only.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Dict, List

from sajha.streams import paths
from sajha.streams.sources import register_source_kind
from sajha.streams.sources.base import StreamSource

SEEN_LIMIT = 5000
SERVICE_USER = 'service:streams'


def _ident(item: Any, id_path: str) -> str:
    v = paths.get(item, id_path) if id_path else paths.MISSING
    if v is paths.MISSING or v is None:
        v = hashlib.sha256(json.dumps(item, sort_keys=True, default=str).encode('utf-8')).hexdigest()[:24]
    return str(v)


def _remote(tool) -> bool:
    """A proxy of another server's tool: a SAJHA Net remote tool or a proxied MCP server's tool."""
    try:
        from sajha.net.integration.catalogs import NetProxyTool
        if isinstance(tool, NetProxyTool):
            return True
    except Exception:
        pass
    try:
        from sajha.federation.tool import FederatedTool
        if isinstance(tool, FederatedTool):
            return True
    except Exception:
        pass
    return False


class PollSource(StreamSource):
    kind = 'poll'
    SUMMARY = 'An existing tool of this server, called on an interval; new items in its result become events.'
    FORM = [
        {'name': 'tool', 'label': 'Tool to poll', 'type': 'tool', 'required': True,
         'help': "One of this server's own tools you may call (not a proxied server's)."},
        {'name': 'arguments', 'label': 'Fixed arguments', 'type': 'arguments', 'of': 'tool',
         'help': 'Sent on every call; arguments callers may set per stream are chosen under Key arguments.'},
        {'name': 'interval_seconds', 'label': 'Interval (seconds)', 'type': 'integer', 'default': 60,
         'min_setting': 'sources.poll.min_interval_seconds',
         'help': 'Never polled more often than streams.sources.poll.min_interval_seconds.'},
        {'name': 'items', 'label': 'Where the list is', 'type': 'path', 'of': 'tool', 'paths': 'lists',
         'help': '$ when the result is the list.'},
        {'name': 'id', 'label': "An item's id", 'type': 'path', 'of': 'tool', 'paths': 'fields',
         'help': 'Default: a hash of the item.'},
        {'name': 'time', 'label': "An item's time", 'type': 'path', 'of': 'tool', 'paths': 'fields'},
    ]

    @classmethod
    def validate(cls, settings: Dict[str, Any]) -> List[str]:
        out = []
        if not settings.get('tool'):
            out.append('stream.source.tool (the tool to poll) is required')
        for key in ('items', 'id', 'time'):
            if settings.get(key):
                try:
                    paths.parse(settings[key])
                except ValueError as e:
                    out.append(f'stream.source.{key}: {e}')
        try:
            if float(settings.get('interval_seconds', 60)) <= 0:
                out.append('stream.source.interval_seconds must be positive')
        except (TypeError, ValueError):
            out.append('stream.source.interval_seconds must be a number')
        return out

    def _registry(self):
        reg = getattr(self, 'registry', None)
        if reg is None:
            from sajha.tools.tools_registry import get_tools_registry
            reg = get_tools_registry()
        return reg

    def interval(self) -> float:
        from sajha.streams import settings as st
        want = float(self.settings.get('interval_seconds', 60) or 60)
        return max(want, float(st.get('sources.poll.min_interval_seconds')))

    def tick(self, now: float) -> None:
        if now - float(self.state.get('last_poll') or 0) >= self.interval():
            self.poll()

    def prime(self) -> None:
        if not self.state.get('last_poll'):
            self.poll()

    def arguments(self) -> Dict[str, Any]:
        args = dict(self.settings.get('arguments') or {})
        tool = self._registry().get_tool(self.settings['tool'])
        props = ((tool.input_schema if tool else {}) or {}).get('properties') or {}
        for k, v in (self.topic.args or {}).items():
            if k in props:
                args[k] = v
        return args

    def call(self) -> Any:
        from sajha.observability.caller import Caller, reset, set_caller
        name = self.settings['tool']
        tool = self._registry().get_tool(name)
        if tool is None or not tool.enabled:
            raise RuntimeError(f'the polled tool {name} is not available')
        if _remote(tool):
            raise RuntimeError(f'{name} is a tool of another server (a proxy); a poll source reads only this '
                               "server's own tools, so remote data never reaches every subscriber under the "
                               'service identity')
        token = set_caller(Caller(SERVICE_USER, roles=('service',), auth_type='service',
                                  access=lambda n: n == name))
        try:
            return tool.execute_with_tracking(self.arguments())
        finally:
            reset(token)

    def poll(self) -> None:
        self.state['last_poll'] = time.time()
        try:
            result = self.call()
        except Exception as e:
            self._fail(e)
            return
        if isinstance(result, dict) and isinstance(result.get('structuredContent'), (dict, list)):
            result = result['structuredContent']
        items = paths.get(result, self.settings.get('items') or '$', [])
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            self._fail(f'the polled result has no list at {self.settings.get("items") or "$"}')
            return
        seen = list(self.state.get('seen') or [])
        known = set(seen)
        new: List[Dict[str, Any]] = []
        id_path, time_path = self.settings.get('id') or '', self.settings.get('time') or ''
        for item in items:
            ident = _ident(item, id_path)
            if ident in known:
                continue
            known.add(ident)
            seen.append(ident)
            t = paths.get(item, time_path, None) if time_path else None
            new.append({'id': ident, 'time': t, 'data': item})
        self.state['seen'] = seen[-SEEN_LIMIT:]
        self._ok()
        if new:
            self.emit(new)


register_source_kind('poll', PollSource)
