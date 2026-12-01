"""
SAJHA MCP Server — the generic broker source: one destination of a broker connection in Data Connectors.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

:class:`BrokerSource` drives any :class:`~sajha.streams.brokers.base.BrokerReader` (docs/architecture/
Streaming Tools.md §16.4): it resolves the connection and the destination (checked against the
connection's allowlist), opens the driver's reader inside a :class:`~sajha.streams.brokers.base.Reconnecting`
wrapper, and on each tick polls, decodes keys and values through their decoder chains, masks values
and headers by the connection's rules, marks tombstones, emits, and stores the reader's position so
the next lease holder resumes. Each broker kind is a subclass with ``kind`` set; registering a driver
registers one (``register_broker_source``) unless a source kind of that name exists, as ``kafka``'s does
(sajha/streams/sources/kafka.py).

Settings (``stream.source``)::

    {"type": "<kind>", "connection": "<id>", "topic_argument": "topic"}      # the subscription's argument
    {"type": "<kind>", "connection": "<id>", "topic": "<destination>"}       # one fixed destination
    optional: "start" (now | earliest | last:N | seconds:S | time:T), "value_decoders", "key_decoders",
              "json_lines", "protobuf_message_type", "protobuf_key_message_type", "selector",
              "key_from" (header:<name> | field:<path>; default the message key); "selector" only for a
              driver with server_side_filter, checked against its grammar when the tool is loaded
"""

from __future__ import annotations

import base64
import logging
import time
from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

from sajha.streams.sources import register_source_kind
from sajha.streams.sources.base import SourceError, StreamSource

logger = logging.getLogger(__name__)

TAIL_LIMIT = 500
POLL_BATCH = 500
POLL_SECONDS = 0.8
CHUNK = 100
CHUNK_SECONDS = 0.2


def _switch(key: str) -> bool:
    try:
        from sajha.streams import settings
        return bool(settings.get(key))
    except Exception:
        return True


def header_text(headers: List[Tuple[str, Optional[bytes]]]) -> Dict[str, Any]:
    """Headers as JSON: text when a value is UTF-8, else a size-marked stub; a repeated name is a list."""
    out: Dict[str, Any] = {}
    for k, v in headers or []:
        if v is None:
            val: Any = None
        else:
            try:
                val = v.decode('utf-8') if isinstance(v, (bytes, bytearray)) else str(v)
            except UnicodeDecodeError:
                val = {'_binary': True, 'bytes': len(v), 'preview_base64': base64.b64encode(bytes(v[:48])).decode('ascii')}
        name = str(k)
        if name in out:
            out[name] = (out[name] if isinstance(out[name], list) else [out[name]]) + [val]
        else:
            out[name] = val
    return out


class BrokerSource(StreamSource):
    kind = ''
    SUMMARY = 'One destination of a broker connection in Data Connectors (read-only: nothing is acknowledged).'
    EVENT_FIELDS = ['$.key', '$.timestamp']

    @classmethod
    def form(cls):
        if cls.FORM is not None:
            return [dict(f) for f in cls.FORM]
        return [{'name': 'connection', 'label': 'Connection', 'type': 'connection', 'connector_kind': cls.kind,
                 'required': True},
                {'name': 'topic', 'label': 'Destination', 'type': 'broker_topic', 'of': 'connection', 'required': True,
                 'help': "From the connection's allowlist."}]

    @classmethod
    def validate(cls, settings: Dict[str, Any]) -> List[str]:
        out = [] if settings.get('connection') else [
            f'stream.source.connection (a {cls.kind or "broker"} connection id) is required']
        if 'topic' in settings and not (isinstance(settings['topic'], str) and settings['topic'].strip()):
            out.append('stream.source.topic must name one broker topic')
        if settings.get('start'):
            from sajha.streams.brokers.base import parse_start
            try:
                parse_start(settings['start'])
            except ValueError as e:
                out.append(f'stream.source.start: {e}')
        kf = settings.get('key_from')
        if kf and not (isinstance(kf, str) and kf.split(':', 1)[0] in ('key', 'header', 'field')):
            out.append('stream.source.key_from: key, header:<name> or field:<path>')
        if settings.get('selector') not in (None, ''):
            out += cls.check_selector(settings['selector'])
        overrides = {k: settings[k] for k in ('value_decoders', 'key_decoders') if settings.get(k)}
        if overrides:
            from sajha.streams.decoders import check_chain
            for k, spec in overrides.items():
                out += [p for p in check_chain(spec, {}, 'key' if k == 'key_decoders' else 'value',
                                               f'stream.source.{k}') if 'unknown decoder' in p or 'chain' in p]
        return out

    @classmethod
    def check_selector(cls, selector: Any) -> List[str]:
        """A selector is configuration (never a tool argument): checked here, when the tool is loaded or
        saved, against the driver's grammar; only a driver with ``server_side_filter`` takes one."""
        try:
            from sajha.streams.brokers import driver_class
            drv = driver_class(cls.kind)
        except Exception:
            drv = None
        if drv is None or not drv.CAPABILITIES.server_side_filter:
            return [f'stream.source.selector: a {cls.kind or "broker"} source has no selectors']
        if not isinstance(selector, str):
            return ['stream.source.selector: a selector is text']
        _, problems = drv.check_selector(selector)
        return [f'stream.source.selector: {p}' for p in problems]

    # -- the connection and destination ----------------------------------------

    def _conn(self):
        from sajha.connectors import store
        conn, err = store.get(str(self.settings.get('connection') or ''))
        if conn is None:
            raise SourceError(err or f'connection {self.settings.get("connection")} is not available')
        if not conn.enabled:
            raise SourceError(f'connection {conn.id} is disabled')
        if conn.kind != self.kind:
            raise SourceError(f'connection {conn.id} is not a {self.kind} connection')
        return conn

    def broker_topic(self) -> str:
        fixed = self.settings.get('topic')
        if isinstance(fixed, str) and fixed.strip():
            return fixed.strip()              # a tool over one topic (Studio's Stream creator writes these)
        t = (self.topic.args or {}).get(self.settings.get('topic_argument') or 'topic')
        if not isinstance(t, str) or not t:
            raise SourceError('no broker topic given (the "topic" argument)')
        return t

    def _driver(self):
        from sajha.streams.brokers import driver
        return driver(self.kind)

    def _tail(self) -> int:
        try:
            from sajha.streams import topics
            tool = getattr(self, 'registry', None).get_tool(self.topic.tool) if getattr(self, 'registry', None) else None
            block = ((getattr(tool, 'config', None) or {}).get('stream') or {}) if tool else {}
            return max(1, min(TAIL_LIMIT, topics.retention(self.topic.base, block)['max_events']))
        except Exception:
            return 100

    def _start(self, drv: Any, conn: Any):
        from sajha.streams.brokers.base import Start, parse_start
        spec = self.settings.get('start') or drv.option(conn, 'start') if hasattr(drv, 'option') else None
        if spec:
            try:
                return parse_start(spec)
            except ValueError as e:
                raise SourceError(str(e))
        if self.settings.get('_materialized'):
            return Start('earliest')
        return Start('last', self._tail())                # peek: the tail, then the head

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        super().start()
        self._reader = None
        self._conn_obj = None

    def _ensure(self):
        if getattr(self, '_reader', None) is not None:
            return self._reader, self._conn_obj
        conn = self._conn()
        drv = self._driver()
        try:
            dest = drv.destination(self.broker_topic())
        except ValueError as e:
            raise SourceError(str(e))
        allow_name = drv.allowlist_name(dest)
        if not conn.topic_allowed(allow_name):
            raise SourceError(f'topic {allow_name} is not in the allowlist of connection {conn.id}')
        from sajha.streams.brokers.base import Reconnecting, Subscription
        from sajha.streams.brokers.decoding import decoding_for
        from sajha.streams.decoders import Chain
        from sajha.streams.decoders.registry import registry_for
        value_spec, key_spec, dec_opts = decoding_for(conn.options, allow_name, self.settings)
        try:
            self._vchain, self._kchain = Chain(value_spec, dec_opts), Chain(key_spec, dec_opts)
        except ValueError as e:
            raise SourceError(f'decoders: {e}')
        self._dec_opts, self._registry = dec_opts, registry_for(conn)
        caps = drv.CAPABILITIES
        self._keys_on = caps.keys
        self._headers_on = caps.headers and _switch('brokers.headers') and _opt_bool(drv, conn, 'headers', True)
        self._tombstones_on = caps.tombstones and _switch('brokers.tombstones') and _opt_bool(drv, conn, 'tombstones', True)
        sub = Subscription(destination=dest, start=self._start(drv, conn), position=dict(self.state),
                           selector=str(self.settings.get('selector') or ''),
                           materialized=bool(self.settings.get('_materialized')))
        self._dest, self._allow_name = dest, allow_name
        self._reader = Reconnecting(lambda pos: drv.open(conn, replace(sub, position=pos)), position=dict(self.state))
        self._conn_obj = conn
        return self._reader, conn

    def prime(self) -> None:
        self.tick(time.time())

    def tick(self, now: float) -> None:
        try:
            reader, conn = self._ensure()
        except SourceError as e:
            self._fail(e)
            return
        except Exception as e:
            self._fail(f'{e.__class__.__name__}: {e}')
            self._close()
            return
        from sajha.streams.brokers.base import BrokerError, ReaderError
        items: List[Dict[str, Any]] = []
        deadline = time.time() + POLL_SECONDS
        try:
            while time.time() < deadline and len(items) < POLL_BATCH:
                try:
                    msgs = reader.poll(min(CHUNK, POLL_BATCH - len(items)), CHUNK_SECONDS)
                except ReaderError as e:
                    items += [self._item(conn, m) for m in e.messages]
                    raise
                if not msgs:
                    break
                items += [self._item(conn, m) for m in msgs]
        except (SourceError, BrokerError) as e:
            self._fail(e)
        except Exception as e:
            self._fail(f'{e.__class__.__name__}: {e}')
        else:
            self._ok()
        self.state.update(reader.position())
        if items:
            self.emit(items)

    def _item(self, conn: Any, m: Any) -> Dict[str, Any]:
        from sajha.connectors.broker import mask_event
        from sajha.streams.decoders import PLAIN, DecodeContext
        hdrs = header_text(m.headers) if m.headers else {}
        low = {k.lower(): (v if isinstance(v, str) else '') for k, v in hdrs.items()}
        base = dict(topic=self.topic.base, destination=m.destination, headers=low, content_type=m.content_type,
                    registry=self._registry, options=self._dec_opts)
        v = self._vchain.decode(m.value, DecodeContext(part='value', **base))
        k = self._kchain.decode(m.key, DecodeContext(part='key', **base))
        key = k.value
        kf = str(self.settings.get('key_from') or '')
        if kf.startswith('header:'):
            key = hdrs.get(kf[7:])
        elif kf.startswith('field:'):
            from sajha.streams import paths
            key = paths.get(v.value, kf[6:], None)
        elif m.key is None and not getattr(self, '_keys_on', True):
            key = m.message_id or None             # a broker without keys (ActiveMQ): the message id
        data: Dict[str, Any] = {'key': key, 'value': mask_event(conn, v.value)}
        if m.partition is not None:
            data['partition'], data['offset'] = m.partition, m.offset
        else:
            data['message_id'] = m.message_id
        if m.destination and m.destination != getattr(self, '_allow_name', m.destination) \
                and m.destination != getattr(getattr(self, '_dest', None), 'name', m.destination):
            data['destination'] = m.destination      # a wildcard subscription: where this one came from
        data['timestamp'] = m.timestamp
        if hdrs and self._headers_on:
            data['headers'] = mask_event(conn, hdrs)
        marks = {part: d.by for part, d in (('value', v), ('key', k)) if d.by and d.by not in PLAIN}
        if marks:
            data['_decoded_by'] = marks
        item = {'id': m.event_id, 'time': data['timestamp'], 'data': data}
        if m.value is None and self._tombstones_on:
            data['tombstone'] = True
            item['tombstone'] = True
        return item

    def health(self) -> Dict[str, Any]:
        out = super().health()
        r = getattr(self, '_reader', None)
        if r is not None:
            rh = r.health()
            out['reader'] = rh
            if rh.get('lag') is not None:
                out['lag'] = rh['lag']
            out['decoders'] = {'value': list(self._vchain.names), 'key': list(self._kchain.names)}
            out['destination'] = str(self._dest)
            for k in ('selector', 'depth'):          # a selector pushed to the broker; a browsed queue's depth
                if rh.get(k) is not None:
                    out[k] = rh[k]
        from sajha.streams.decoders import failures
        f = failures(self.topic.base)
        if f:
            out['decode_failures'] = f
        return out

    def _close(self) -> None:
        r = getattr(self, '_reader', None)
        self._reader = None
        if r is not None:
            try:
                r.close()                     # nothing is committed or acknowledged
            except Exception:
                pass

    def stop(self) -> None:
        self._close()


def _opt_bool(drv: Any, conn: Any, name: str, default: bool) -> bool:
    from sajha.streams.brokers.base import as_bool
    try:
        v = drv.option(conn, name)
    except Exception:
        return default
    return default if v is None else as_bool(v)


def register_broker_source(kind: str) -> None:
    """A source kind ``kind`` over the broker driver of that name, unless a source kind of that name exists."""
    from sajha.streams import sources
    with sources._lock:
        if kind in sources._KINDS:
            return
    cls = type(f'{kind.capitalize()}BrokerSource', (BrokerSource,), {'kind': kind})
    register_source_kind(kind, cls)
