"""
SAJHA MCP Server — the ``kafka`` source: one topic of a broker connection in Data Connectors.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Settings (``stream.source``, written by the connection's generated ``<id>__stream`` tool)::

    {"type": "kafka", "connection": "<connection id>", "topic_argument": "topic"}
    {"type": "kafka", "connection": "<connection id>", "topic": "<broker topic>"}   # one fixed topic

The broker topic is the fixed ``topic`` when given (a tool over one topic, as Studio's Stream
creator writes), else the subscription's ``topic`` argument; either is checked against the
connection's allowlist. The source never changes the broker: it assigns partitions by hand (no consumer-group
membership), uses a throwaway group id, never commits, and keeps its offsets in the stream's
stored position so the next lease holder resumes where it stopped.

* **Peek** (a topic without the materialize mark): the source runs only while someone reads; on
  first start it reads the last messages of each partition (up to the topic's retention, at most
  500), then follows the head.
* **Materialized** (an administrator's mark on the Topics page): the stream service keeps the
  source running with no reader, from the earliest offset, so the state view, digests and watches
  cover the topic.

Masking (the connection's rules) is applied to every value before it enters the log.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

from sajha.streams.sources import register_source_kind
from sajha.streams.sources.base import SourceError, StreamSource

logger = logging.getLogger(__name__)

TAIL_LIMIT = 500
POLL_BATCH = 500
POLL_SECONDS = 0.8


class KafkaSource(StreamSource):
    kind = 'kafka'
    SUMMARY = 'One topic of a Kafka connection in Data Connectors (read-only: nothing is committed).'
    FORM = [
        {'name': 'connection', 'label': 'Connection', 'type': 'connection', 'connector_kind': 'kafka',
         'required': True},
        {'name': 'topic', 'label': 'Broker topic', 'type': 'broker_topic', 'of': 'connection', 'required': True,
         'help': "From the connection's topic allowlist."},
    ]
    EVENT_FIELDS = ['$.key', '$.partition', '$.offset', '$.timestamp']

    @classmethod
    def validate(cls, settings: Dict[str, Any]) -> List[str]:
        out = [] if settings.get('connection') else ['stream.source.connection (a kafka connection id) is required']
        if 'topic' in settings and not (isinstance(settings['topic'], str) and settings['topic'].strip()):
            out.append('stream.source.topic must name one broker topic')
        return out

    # -- the connection and topic --------------------------------------------

    def _conn(self):
        from sajha.connectors import store
        conn, err = store.get(str(self.settings.get('connection') or ''))
        if conn is None:
            raise SourceError(err or f'connection {self.settings.get("connection")} is not available')
        if not conn.enabled:
            raise SourceError(f'connection {conn.id} is disabled')
        if conn.kind != 'kafka':
            raise SourceError(f'connection {conn.id} is not a kafka connection')
        return conn

    def broker_topic(self) -> str:
        fixed = self.settings.get('topic')
        if isinstance(fixed, str) and fixed.strip():
            return fixed.strip()              # a tool over one topic (Studio's Stream creator writes these)
        t = (self.topic.args or {}).get(self.settings.get('topic_argument') or 'topic')
        if not isinstance(t, str) or not t:
            raise SourceError('no broker topic given (the "topic" argument)')
        return t

    def _consumer(self, conn):
        from sajha.connectors.broker import _driver, client_config
        return _driver().Consumer(client_config(conn))

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        super().start()
        self._c = None
        self._conn_obj = None

    def _ensure(self):
        if getattr(self, '_c', None) is not None:
            return self._c, self._conn_obj
        conn = self._conn()
        topic = self.broker_topic()
        if not conn.topic_allowed(topic):
            raise SourceError(f'topic {topic} is not in the allowlist of connection {conn.id}')
        from sajha.connectors.broker import _driver
        ck = _driver()
        consumer = self._consumer(conn)
        md = consumer.list_topics(topic=topic, timeout=10)
        t = md.topics.get(topic)
        if t is None or t.error is not None:
            consumer.close()
            raise SourceError(f'topic {topic} does not exist on the broker')
        offsets = {str(k): int(v) for k, v in (self.state.get('offsets') or {}).items()}
        materialized = bool(self.settings.get('_materialized'))
        assign = []
        for p in sorted(t.partitions):
            if str(p) in offsets:
                off = offsets[str(p)]
            else:
                lo, hi = consumer.get_watermark_offsets(ck.TopicPartition(topic, p), timeout=10, cached=False)
                if materialized:
                    off = lo
                else:                                     # peek: the tail, then the head
                    off = max(lo, hi - self._tail())
                offsets[str(p)] = off
            assign.append(ck.TopicPartition(topic, p, off))
        consumer.assign(assign)
        self.state['offsets'] = offsets
        self._c, self._conn_obj = consumer, conn
        return consumer, conn

    def _tail(self) -> int:
        try:
            from sajha.streams import topics
            tool = getattr(self, 'registry', None).get_tool(self.topic.tool) if getattr(self, 'registry', None) else None
            block = ((getattr(tool, 'config', None) or {}).get('stream') or {}) if tool else {}
            return max(1, min(TAIL_LIMIT, topics.retention(self.topic.base, block)['max_events']))
        except Exception:
            return 100

    def prime(self) -> None:
        self.tick(time.time())

    def tick(self, now: float) -> None:
        try:
            consumer, conn = self._ensure()
        except SourceError as e:
            self._fail(e)
            return
        except Exception as e:
            self._fail(f'{e.__class__.__name__}: {e}')
            self._close()
            return
        from sajha.connectors.broker import decode, mask_event, registry_for
        reg = registry_for(conn)
        items: List[Dict[str, Any]] = []
        deadline = time.time() + POLL_SECONDS
        try:
            while time.time() < deadline and len(items) < POLL_BATCH:
                msgs = consumer.consume(num_messages=min(100, POLL_BATCH - len(items)), timeout=0.2)
                if not msgs:
                    break
                for m in msgs:
                    if m.error():
                        if 'PARTITION_EOF' in str(m.error()):
                            continue
                        raise SourceError(str(m.error()))
                    ts_type, ts = m.timestamp()
                    value = mask_event(conn, decode(m.value(), registry=reg))
                    data = {'key': decode(m.key(), registry=reg), 'value': value, 'partition': m.partition(),
                            'offset': m.offset(), 'timestamp': ts / 1000.0 if ts and ts > 0 else None}
                    items.append({'id': f'{m.partition()}:{m.offset()}', 'time': data['timestamp'], 'data': data})
                    self.state.setdefault('offsets', {})[str(m.partition())] = m.offset() + 1
        except SourceError as e:
            self._fail(e)
        except Exception as e:
            self._fail(f'{e.__class__.__name__}: {e}')
            self._close()
        else:
            self._ok()
        if items:
            self.emit(items)

    def _close(self) -> None:
        c = getattr(self, '_c', None)
        self._c = None
        if c is not None:
            try:
                c.close()                     # nothing is committed: enable.auto.commit is off
            except Exception:
                pass

    def stop(self) -> None:
        self._close()


register_source_kind('kafka', KafkaSource)
