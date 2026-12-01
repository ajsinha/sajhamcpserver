"""
SAJHA MCP Server — SQL over a stream's window (``sajha_stream_sql``; docs/architecture/Streaming Tools.md §9).
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

One read-only ``SELECT`` over a subscription's retained events and its state view, as two tables:

* ``events``: ``seq``, ``ingest`` (epoch seconds), ``event_time``, ``event_id``, one column per
  top-level scalar field of the events (numbers as DOUBLE, anything else as VARCHAR), and ``data``
  (the whole event as JSON text);
* ``state``: ``key``, ``seq``, ``ingest``, the same field columns and ``data``, one row per key.

It runs in a fresh in-memory DuckDB with external access off and the configuration locked, behind the
Data Connectors statement guard (``sajha/connectors/guard.py``: one statement, no DDL or DML, no file,
network or system functions), with a row cap (``streams.sql.max_rows``), a byte cap
(``streams.limits.max_result_bytes``) and a time limit (``streams.sql.timeout_seconds``). Events were
masked before they were stored, so masked values stay masked. It is a query over a bounded snapshot,
not continuous stream processing. Off by default (``streams.sql.enabled``).
"""

from __future__ import annotations

import json
import re
import threading
from typing import Any, Dict, List, Tuple

from sajha.streams import settings

_MAX_EVENTS = 10000            # the most retained events loaded for one query
_MAX_FIELDS = 50               # the most field columns
_SAFE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,62}$')
_RESERVED = {'seq', 'ingest', 'event_time', 'event_id', 'data', 'key'}


def _fields(rows: List[Dict[str, Any]]) -> Dict[str, str]:
    """Top-level scalar fields of the first rows' data -> 'DOUBLE' or 'VARCHAR'."""
    kinds: Dict[str, str] = {}
    for r in rows[:200]:
        d = r.get('data')
        if not isinstance(d, dict):
            continue
        for k, v in d.items():
            if not isinstance(k, str) or not _SAFE.match(k) or k.lower() in _RESERVED or isinstance(v, (dict, list)):
                continue
            num = isinstance(v, (int, float)) and not isinstance(v, bool)
            if k not in kinds:
                if len(kinds) >= _MAX_FIELDS:
                    continue
                kinds[k] = 'DOUBLE' if num else 'VARCHAR'
            elif kinds[k] == 'DOUBLE' and not num and v is not None:
                kinds[k] = 'VARCHAR'
    return kinds


def _cell(v: Any, kind: str) -> Any:
    if v is None:
        return None
    if kind == 'DOUBLE':
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    return v if isinstance(v, str) else json.dumps(v, default=str)


def _load(conn, name: str, head: List[Tuple[str, str]], fields: Dict[str, str], rows: List[Dict[str, Any]],
          base: Any) -> None:
    cols = head + [(f, t) for f, t in fields.items()] + [('data', 'VARCHAR')]
    conn.execute(f'CREATE TABLE {name} (' + ', '.join(f'"{c}" {t}' for c, t in cols) + ')')
    if not rows:
        return
    marks = ', '.join('?' for _ in cols)
    values = []
    for r in rows:
        d = r.get('data') if isinstance(r.get('data'), dict) else {}
        values.append(tuple(base(r)) + tuple(_cell(d.get(f), t) for f, t in fields.items())
                      + (json.dumps(r.get('data'), default=str),))
    conn.executemany(f'INSERT INTO {name} VALUES ({marks})', values)


def run(svc: Any, sub: Dict[str, Any], sql: Any, max_rows: Any = None) -> Dict[str, Any]:
    from sajha.connectors import guard
    from sajha.connectors.model import Connection
    from sajha.core.paths import duckdb_connect
    from sajha.streams.service import K, StreamError, _size

    cap = settings.get('sql.max_rows')
    limit = max(1, min(int(max_rows or cap), cap))
    conn_spec = Connection(id='stream_sql', kind='duckdb')

    def resolve(cat: str, schema: str, name: str):
        if (cat or '') == '' and (schema or '').lower() in ('', 'main') and (name or '').lower() in ('events', 'state'):
            return ('main', name.lower())
        return None
    try:
        checked = guard.check(sql, conn_spec, resolve, limit=limit + 1)
    except guard.GuardError as e:
        raise StreamError(f'refused: {e}')

    events = [dict(e, seq=s, _at=at) for s, at, e in svc.store.log_read(K.log(sub['topic']), 0, _MAX_EVENTS)]
    state = [e for _, e in svc.store.scan(K.sv(sub['topic'])) if isinstance(e, dict)]
    fields = _fields(events or state)

    db = duckdb_connect(':memory:')
    try:
        _load(db, 'events', [('seq', 'BIGINT'), ('ingest', 'DOUBLE'), ('event_time', 'VARCHAR'), ('event_id', 'VARCHAR')],
              fields, events, lambda r: (r['seq'], r.get('ingest') or r.get('_at'),
                                         None if r.get('time') is None else str(r.get('time')),
                                         None if r.get('id') is None else str(r.get('id'))))
        _load(db, 'state', [('key', 'VARCHAR'), ('seq', 'BIGINT'), ('ingest', 'DOUBLE')], fields, state,
              lambda r: (str(r.get('key')), r.get('seq'), r.get('ingest')))
        db.execute('SET enable_external_access = false')
        db.execute('SET lock_configuration = true')

        box: Dict[str, Any] = {}

        def go():
            try:
                cur = db.execute(checked.sql)
                box['cols'] = [d[0] for d in cur.description or []]
                box['rows'] = cur.fetchmany(limit + 1)
            except Exception as e:                 # noqa: BLE001 (reported to the caller)
                box['error'] = e
        t = threading.Thread(target=go, name='sajha-stream-sql', daemon=True)
        t.start()
        t.join(settings.get('sql.timeout_seconds'))
        if t.is_alive():
            try:
                db.interrupt()
            except Exception:
                pass
            t.join(2)
            raise StreamError(f'the query ran past {settings.get("sql.timeout_seconds")} seconds and was stopped')
        if 'error' in box:
            raise StreamError(f'query failed: {str(box["error"]).splitlines()[0][:300]}')
    finally:
        try:
            db.close()
        except Exception:
            pass

    cols, raw = box['cols'], box['rows']
    truncated = len(raw) > limit
    raw = raw[:limit]
    max_bytes = settings.get('limits.max_result_bytes')
    out_rows, used, stop = [], 200, 'max_rows' if truncated else 'complete'
    for r in raw:
        row = {c: (v if isinstance(v, (int, float, str, bool)) or v is None else str(v)) for c, v in zip(cols, r)}
        n = _size(row)
        if used + n > max_bytes:
            stop = 'max_bytes'
            break
        out_rows.append(row)
        used += n
    return {'columns': cols, 'rows': out_rows, 'row_count': len(out_rows), 'stop_reason': stop,
            'window': {'events': len(events), 'state_keys': len(state),
                       'seq_range': [events[0]['seq'], events[-1]['seq']] if events else None},
            'fields': fields, 'note': 'a query over the retained window, not continuous processing'}
