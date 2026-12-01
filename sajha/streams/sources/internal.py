"""
SAJHA MCP Server — the ``internal`` source: SAJHA's own events as a stream.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

It listens to the change bus (sajha/core/change_bus.py) on the lease holder, which hears the
events of every worker through the state store: tool and prompt catalog changes, resource updates
and task changes (MCP tasks and workflow runs). Settings (``stream.source``)::

    {"type": "internal", "kinds": ["task", "tools"], "uri_prefix": "..."}

``kinds`` narrows the event kinds (default: all); ``uri_prefix`` narrows by URI. Stream hints
themselves (``sajha://streams/...``) are never streamed, so a stream cannot feed on itself.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List

from sajha.streams.sources import register_source_kind
from sajha.streams.sources.base import StreamSource

KINDS = ('tools', 'prompts', 'resources', 'resource_updated', 'task')
OWN_URIS = 'sajha://streams/'


class InternalSource(StreamSource):
    kind = 'internal'
    SUMMARY = "SAJHA's own events: tool and prompt catalog changes, resource updates and task changes."
    FORM = [
        {'name': 'kinds', 'label': 'Event kinds', 'type': 'multichoice', 'choices': list(KINDS),
         'help': 'None ticked: every kind.'},
        {'name': 'uri_prefix', 'label': 'URI prefix', 'type': 'text', 'help': 'Only events whose URI starts so.'},
    ]
    EVENT_FIELDS = ['$.kind', '$.uri']

    @classmethod
    def validate(cls, settings: Dict[str, Any]) -> List[str]:
        bad = [k for k in (settings.get('kinds') or []) if k not in KINDS]
        return [f'stream.source.kinds: unknown kind {", ".join(bad)} (known: {", ".join(KINDS)})'] if bad else []

    def start(self) -> None:
        super().start()
        from sajha.core.change_bus import get_change_bus
        self._bus = get_change_bus()
        self._bus.add_listener(self._on_event, remote=True)
        self._ok()

    def stop(self) -> None:
        bus = getattr(self, '_bus', None)
        if bus is not None:
            bus.remove_listener(self._on_event)
            self._bus = None

    def _on_event(self, event: Any) -> None:
        kind = getattr(event, 'kind', '')
        uri = getattr(event, 'uri', None) or ''
        if uri.startswith(OWN_URIS):
            return
        wanted = self.settings.get('kinds') or KINDS
        if kind not in wanted:
            return
        prefix = self.settings.get('uri_prefix') or ''
        if prefix and not uri.startswith(prefix):
            return
        ident = getattr(event, 'id', None)
        self.emit([{'id': str(ident) if ident else None, 'time': time.time(),
                    'data': {'kind': kind, 'uri': uri or None}}])


register_source_kind('internal', InternalSource)
