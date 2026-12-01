"""
SAJHA MCP Server — the ``change_feed`` source: a table (or query) of a Data Connectors SQL
connection as a stream of its new and changed rows.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Settings (``stream.source``)::

    {"type": "change_feed", "connection": "<sql connection id>",
     "table": "schema.table",            # or "query": "SELECT ... " (one read-only SELECT)
     "watermark": "updated_at",           # a monotonic id or an updated-at timestamp column
     "key": "id",                         # the row's identity (the state view's key); optional
     "columns": ["id", "status", ...],    # optional; default every column the connection shows
     "interval_seconds": 30, "batch": 200,
     "start": "now"}                      # now (only rows after the newest one) | beginning

Every poll is one ``SELECT ... WHERE <watermark> > :hwm ORDER BY <watermark>, <key>`` through the
connection's own path (sajha/connectors/engine.py ``change_feed``): the table allowlist, the read-only
statement guard, the connection's row, byte and time caps, its masking, its audit record and metrics.
With a key the condition is keyset-style (``wm > :hwm OR (wm = :hwm AND key > :hkey)``), so rows that
share a watermark value across a batch boundary are not skipped. No triggers, no DDL, no writes: a
change feed sees inserts and updates that move the watermark forward; a delete is not seen (a
soft-delete column is, as a changed row).

The high-water mark (``hwm``, ``hkey``) is the source's position, which the stream service keeps in the
state store, so a new lease holder resumes where the last one stopped. A full batch is followed by the
next poll at once (catching up); otherwise the source waits ``interval_seconds`` (never less than
``streams.sources.change_feed.min_interval_seconds``).
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any, Dict, List

from sajha.streams.sources import register_source_kind
from sajha.streams.sources.base import SourceError, StreamSource

_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_$]{0,127}$')
_ISOISH = re.compile(r'^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?)?(Z|[+-]\d{2}:?\d{2})?$')
MAX_BATCH = 1000


class ChangeFeedSource(StreamSource):
    kind = 'change_feed'
    SUMMARY = ('A table of a SQL connection in Data Connectors, polled by a high-water-mark column; '
               'new and changed rows become events (read-only: no triggers, no writes).')
    FORM = [
        {'name': 'connection', 'label': 'Connection', 'type': 'connection', 'connector_kind': 'sql',
         'required': True, 'help': 'A SQL connection in Data Connectors.'},
        {'name': 'table', 'label': 'Table', 'type': 'table', 'of': 'connection', 'required': True,
         'help': "From the connection's allowlist (schema.table or table)."},
        {'name': 'watermark', 'label': 'High-water-mark column', 'type': 'text', 'required': True,
         'help': 'A column that only grows: an auto-increment id, or an updated-at timestamp set on every change.'},
        {'name': 'key', 'label': 'Key column', 'type': 'text',
         'help': "The row's identity (usually the primary key); the state view keeps the latest row per key."},
        {'name': 'interval_seconds', 'label': 'Interval (seconds)', 'type': 'integer', 'default': 30,
         'min_setting': 'sources.change_feed.min_interval_seconds',
         'help': 'Never polled more often than streams.sources.change_feed.min_interval_seconds.'},
        {'name': 'start', 'label': 'Start', 'type': 'choice', 'choices': ['now', 'beginning'], 'default': 'now',
         'help': 'now: only rows changed after the stream starts; beginning: the whole table first, in batches.'},
    ]
    EVENT_FIELDS: List[str] = []         # the table's columns ($.<column>)

    @classmethod
    def validate(cls, settings: Dict[str, Any]) -> List[str]:
        out = []
        if not settings.get('connection'):
            out.append('stream.source.connection (a SQL connection id) is required')
        has_table, has_query = bool(settings.get('table')), bool(settings.get('query'))
        if has_table == has_query:
            out.append('stream.source needs exactly one of table or query')
        if has_query and not isinstance(settings.get('query'), str):
            out.append('stream.source.query must be one SELECT statement')
        for name in ('watermark', 'key'):
            v = settings.get(name)
            if name == 'watermark' and not v:
                out.append('stream.source.watermark (the high-water-mark column) is required')
            elif v and not (isinstance(v, str) and _NAME.match(v)):
                out.append(f'stream.source.{name} must be one column name')
        cols = settings.get('columns')
        if cols is not None and not (isinstance(cols, list) and cols
                                     and all(isinstance(c, str) and _NAME.match(c) for c in cols)):
            out.append('stream.source.columns must be a list of column names')
        if settings.get('start', 'now') not in ('now', 'beginning'):
            out.append("stream.source.start must be 'now' or 'beginning'")
        for name, default in (('interval_seconds', 30), ('batch', 200)):
            try:
                if float(settings.get(name, default)) <= 0:
                    out.append(f'stream.source.{name} must be positive')
            except (TypeError, ValueError):
                out.append(f'stream.source.{name} must be a number')
        return out

    # -- the connection --------------------------------------------------------

    def _conn(self):
        from sajha.connectors import store
        conn, err = store.get(str(self.settings.get('connection') or ''))
        if conn is None:
            raise SourceError(err or f'connection {self.settings.get("connection")} is not available')
        if not conn.enabled:
            raise SourceError(f'connection {conn.id} is disabled')
        if conn.family != 'sql':
            raise SourceError(f'connection {conn.id} is not a SQL connection')
        return conn

    def interval(self) -> float:
        from sajha.streams import settings as st
        want = float(self.settings.get('interval_seconds', 30) or 30)
        try:
            least = float(st.get('sources.change_feed.min_interval_seconds'))
        except KeyError:
            least = 5.0
        return max(want, least)

    def batch(self) -> int:
        return max(1, min(MAX_BATCH, int(float(self.settings.get('batch', 200) or 200))))

    def _read(self, conn, latest: bool = False) -> Dict[str, Any]:
        from sajha.connectors import engine
        s = self.settings
        return engine.change_feed(conn, watermark=s['watermark'], key=s.get('key') or None,
                                  table=s.get('table') or None, query_sql=s.get('query') or None,
                                  columns=s.get('columns') or None, after=self.state.get('hwm'),
                                  after_key=self.state.get('hkey'), limit=self.batch(), latest=latest,
                                  tool=getattr(self.topic, 'tool', '') or '')

    # -- lifecycle -------------------------------------------------------------

    def tick(self, now: float) -> None:
        if self.state.get('more') or now - float(self.state.get('last_poll') or 0) >= self.interval():
            self.poll()

    def prime(self) -> None:
        if not self.state.get('last_poll'):
            self.poll()

    def poll(self) -> None:
        lock = self.__dict__.setdefault('_poll_lock', threading.Lock())
        with lock:                                     # one poll at a time (the loop and a prime may meet)
            self._poll()

    def _poll(self) -> None:
        self.state['last_poll'] = time.time()
        self.state['more'] = False
        try:
            conn = self._conn()
            if 'hwm' not in self.state:                # first run: where the feed begins
                if (self.settings.get('start') or 'now') == 'now':
                    res = self._read(conn, latest=True)
                    rows = res.get('rows') or []
                    wm, key = res.get('watermark'), res.get('key')
                    self.state['hwm'] = rows[0].get(wm) if rows else None
                    self.state['hkey'] = rows[0].get(key) if rows and key else None
                    self._ok()
                    return
                self.state['hwm'], self.state['hkey'] = None, None
            res = self._read(conn)
        except Exception as e:
            self._fail(e)
            return
        rows = res.get('rows') or []
        if not rows and res.get('truncated'):
            self._fail(f'the next row is larger than the connection\'s max_bytes; the feed cannot move past '
                       f'{self.settings.get("watermark")} = {self.state.get("hwm")!r} (choose fewer columns)')
            return
        wm, key = res.get('watermark'), res.get('key')
        new: List[Dict[str, Any]] = []
        for row in rows:
            w = row.get(wm)
            k = row.get(key) if key else None
            ident = f'{k}@{w}' if key else str(w)
            t = w if isinstance(w, str) and _ISOISH.match(w) else None
            new.append({'id': ident, 'time': t, 'data': row})
        if rows:
            last = rows[-1]
            self.state['hwm'] = last.get(wm)
            self.state['hkey'] = last.get(key) if key else None
        self.state['more'] = len(rows) >= self.batch() or bool(res.get('truncated'))
        self.state['rows'] = int(self.state.get('rows') or 0) + len(rows)
        self._ok()
        if new:
            self.emit(new)

    def health(self) -> Dict[str, Any]:
        out = super().health()
        out.update({'high_water_mark': self.state.get('hwm'), 'rows': int(self.state.get('rows') or 0)})
        return out


register_source_kind('change_feed', ChangeFeedSource)
