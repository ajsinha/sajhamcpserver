"""
SAJHA MCP Server — window digests: what a model reads instead of raw events.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A digest summarises a run of events: always the count, the sequence range and the first and last
times; per configured field (``stream.digest.fields``: ``{"$.path" or "name": [aggregates]}``)
any of ``count``, ``first``, ``last``, ``min``, ``max``, ``mean``, ``sum``, ``change`` (last minus
first), ``ohlc``, ``distinct`` (number of distinct values) and ``top:K`` (the K most frequent
values). With ``window_seconds`` the run is cut into tumbling windows by event time, each with its
own digest. With no fields configured, the numeric top-level fields of the events get
``min``/``max``/``mean``/``last`` and the rest ``distinct``.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Dict, Iterable, List, Optional

from sajha.streams import paths

AGGREGATES = ('count', 'first', 'last', 'min', 'max', 'mean', 'sum', 'change', 'ohlc', 'distinct')
_AUTO_FIELDS = 12


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def validate(fields: Any) -> List[str]:
    if fields is None:
        return []
    if not isinstance(fields, dict):
        return ['stream.digest.fields must map a field path to a list of aggregates']
    out = []
    for path, aggs in fields.items():
        try:
            paths.parse(path)
        except ValueError as e:
            out.append(f'stream.digest.fields: {e}')
        for a in (aggs or []):
            a = str(a)
            if a not in AGGREGATES and not (a.startswith('top:') and a[4:].isdigit()):
                out.append(f'stream.digest.fields.{path}: unknown aggregate {a!r}')
    return out


def _auto_fields(events: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for e in events[:50]:
        data = e.get('data')
        if not isinstance(data, dict):
            continue
        for k, v in data.items():
            if k in out or len(out) >= _AUTO_FIELDS:
                continue
            out[k] = ['min', 'max', 'mean', 'last'] if _num(v) is not None else ['distinct']
    return out


def _field_digest(values: List[Any], aggs: Iterable[str]) -> Dict[str, Any]:
    present = [v for v in values if v is not paths.MISSING and v is not None]
    nums = [n for n in (_num(v) for v in present) if n is not None]
    d: Dict[str, Any] = {}
    for a in aggs:
        a = str(a)
        if a == 'count':
            d['count'] = len(present)
        elif a == 'first':
            d['first'] = present[0] if present else None
        elif a == 'last':
            d['last'] = present[-1] if present else None
        elif a == 'min':
            d['min'] = min(nums) if nums else None
        elif a == 'max':
            d['max'] = max(nums) if nums else None
        elif a == 'mean':
            d['mean'] = round(sum(nums) / len(nums), 6) if nums else None
        elif a == 'sum':
            d['sum'] = sum(nums) if nums else None
        elif a == 'change':
            d['change'] = round(nums[-1] - nums[0], 6) if len(nums) >= 2 else (0 if nums else None)
        elif a == 'ohlc':
            d['ohlc'] = {'open': nums[0], 'high': max(nums), 'low': min(nums), 'close': nums[-1]} if nums else None
        elif a == 'distinct':
            try:
                d['distinct'] = len({repr(v) for v in present})
            except Exception:
                d['distinct'] = None
        elif a.startswith('top:'):
            k = max(1, min(int(a[4:] or 5), 50))
            c = Counter(str(v)[:200] for v in present if not isinstance(v, (dict, list)))
            d['top'] = [{'value': v, 'count': n} for v, n in c.most_common(k)]
    return d


def digest(events: List[Dict[str, Any]], fields: Optional[Dict[str, List[str]]] = None) -> Dict[str, Any]:
    """One digest over ``events`` (dicts with ``seq``, ``time``, ``ingest``, ``data``)."""
    out: Dict[str, Any] = {'count': len(events)}
    if not events:
        return out
    out['seq_range'] = [events[0]['seq'], events[-1]['seq']]
    out['first_time'] = events[0].get('time') or events[0].get('ingest')
    out['last_time'] = events[-1].get('time') or events[-1].get('ingest')
    spec = fields or _auto_fields(events)
    out['fields'] = {path: _field_digest([paths.get(e.get('data'), path) for e in events], aggs)
                     for path, aggs in spec.items()}
    return out


def windows(events: List[Dict[str, Any]], window_seconds: float,
            fields: Optional[Dict[str, List[str]]] = None) -> List[Dict[str, Any]]:
    """Tumbling windows by ingest time, oldest first, each ``{"start", "end", ...digest}``."""
    w = max(1.0, float(window_seconds))
    buckets: Dict[int, List[Dict[str, Any]]] = {}
    for e in events:
        buckets.setdefault(int(float(e.get('ingest') or 0) // w), []).append(e)
    return [dict(start=b * w, end=(b + 1) * w, **digest(evs, fields)) for b, evs in sorted(buckets.items())]
