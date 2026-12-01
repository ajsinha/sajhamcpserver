"""
SAJHA MCP Server — the ``federated`` source: a proxied MCP server's resource as a stream.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Settings (``stream.source``)::

    {"type": "federated", "uri": "sajha-federation://<upstream>/<encoded uri>",
     "interval_seconds": 300}            # also read this often, for upstreams that send no updates

The source subscribes SAJHA to the resource at its upstream (``FederationManager.watch``; the upstream
must offer ``resources.subscribe``) and listens on the change bus. On each
``notifications/resources/updated`` for the URI, and every ``interval_seconds``, it reads the resource
(``FederationManager.read_resource``, so only an approved resource is read) and appends an event when
the content changed: ``{"uri", "contents": [...]}`` with JSON text parsed. The upstream's identity is
the shared one configured for it (per-user credential modes are not offered: the topic is shared by
every reader). Federation must be on (``federation.enabled``).
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Dict, List

from sajha.streams.sources import register_source_kind
from sajha.streams.sources.base import SourceError, StreamSource

HOLDER = 'stream-source:'


def _manager():
    try:
        from sajha.federation.manager import get_federation
        return get_federation()
    except Exception:
        return None


class FederatedSource(StreamSource):
    kind = 'federated'
    SUMMARY = "An approved resource of a proxied MCP server, re-read on each update it announces."
    FORM = [
        {'name': 'uri', 'label': 'Proxied resource', 'type': 'resource', 'required': True,
         'help': 'An approved resource (sajha-federation://<upstream>/<uri>).'},
        {'name': 'interval_seconds', 'label': 'Also read every (seconds)', 'type': 'integer', 'default': 300,
         'help': 'For upstreams that send no updates.'},
    ]
    EVENT_FIELDS = ['$.uri']

    @classmethod
    def validate(cls, settings: Dict[str, Any]) -> List[str]:
        uri = settings.get('uri')
        if not isinstance(uri, str) or not uri.startswith('sajha-federation://'):
            return ['stream.source.uri must be a proxied resource URI (sajha-federation://<upstream>/<uri>)']
        return []

    def start(self) -> None:
        super().start()
        m = _manager()
        if m is None:
            self._fail('federation is off on this server (federation.enabled)')
            return
        uri = self.settings['uri']
        problem = m.subscribe_problem(uri)
        if problem:
            self.state['subscribed'] = False          # still read on the interval
        else:
            m.watch(HOLDER + self.topic.name, uri)
            self.state['subscribed'] = True
        from sajha.core.change_bus import get_change_bus
        self._bus = get_change_bus()
        self._bus.add_listener(self._on_event, remote=True)

    def stop(self) -> None:
        bus = getattr(self, '_bus', None)
        if bus is not None:
            bus.remove_listener(self._on_event)
            self._bus = None
        m = _manager()
        if m is not None:
            try:
                m.release(HOLDER + self.topic.name)
            except Exception:
                pass

    def _on_event(self, event: Any) -> None:
        if getattr(event, 'uri', None) == self.settings['uri']:
            self.state['due'] = True                  # read on the source's own thread, at the next tick

    def prime(self) -> None:
        self.read()

    def tick(self, now: float) -> None:
        every = max(5.0, float(self.settings.get('interval_seconds') or 300))
        if self.state.pop('due', False) or now - float(self.state.get('last_read') or 0) >= every:
            self.read()

    def read(self) -> None:
        self.state['last_read'] = time.time()
        m = _manager()
        if m is None:
            self._fail('federation is off on this server (federation.enabled)')
            return
        uri = self.settings['uri']
        try:
            res = m.read_resource(uri)
        except Exception as e:
            self._fail(SourceError(f'{uri}: {getattr(e, "message", None) or e}'))
            return
        contents = []
        for c in (res or {}).get('contents') or []:
            item = {k: c.get(k) for k in ('uri', 'mimeType') if c.get(k)}
            text = c.get('text')
            if isinstance(text, str):
                try:
                    item['data'] = json.loads(text) if (c.get('mimeType') or '').endswith('json') else text
                except ValueError:
                    item['data'] = text
            elif c.get('blob'):
                item['blob_bytes'] = len(c['blob'])
            contents.append(item)
        digest = hashlib.sha256(json.dumps(contents, sort_keys=True, default=str).encode()).hexdigest()[:24]
        self._ok()
        if digest == self.state.get('digest'):
            return
        self.state['digest'] = digest
        self.emit([{'id': digest, 'time': time.time(), 'data': {'uri': uri, 'contents': contents}}])


register_source_kind('federated', FederatedSource)
