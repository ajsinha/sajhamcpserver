"""
SAJHA MCP Server — topic records: what an administrator decided about each stream topic.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

One JSON document, ``<streams.records_dir>/topics.json``, kept through the storage backend and
announced on the state store like the settings overrides (sajha/streams/settings.py). A record is
keyed by the topic's *base* name (a streaming tool's name, or ``<connection>/<broker topic>`` for
a broker connection) and covers every keyed instance of it::

    {"enabled": true, "materialized": false,
     "retention": {"max_events": 5000, "max_age_seconds": 3600},
     "ttl": {"topic_idle_seconds": 3600}}

A topic without a record is enabled only when ``streams.topics.default_enabled`` is true.
Retention and TTL are clamped to the configured ceilings (``streams.retention.*_limit``,
``streams.ttl.topic_idle_seconds``).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Optional

from sajha.streams import settings

logger = logging.getLogger(__name__)

CHANNEL = 'streams.topics'
_lock = threading.Lock()
_doc: Dict[str, Any] = {}
_checked = 0.0
_mtime = -1.0


def _path() -> str:
    return f'{settings.records_dir()}/topics.json'


def _storage():
    from sajha.core.storage import get_storage
    return get_storage()


def _refresh(force: bool = False) -> None:
    global _doc, _checked, _mtime
    now = time.time()
    if not force and now - _checked < 2.0:
        return
    with _lock:
        _checked = now
        try:
            st = _storage()
            if not st.exists(_path()):
                _doc, _mtime = {}, -1.0
                return
            mtime = float(st.get_modified_time(_path()) or 0)
            if force or mtime != _mtime:
                raw = st.read_json(_path()) or {}
                _doc = {k: v for k, v in dict(raw.get('topics') or {}).items() if isinstance(v, dict)}
                _mtime = mtime
        except Exception as e:
            logger.warning(f'streams: topic records unreadable ({e})')


def invalidate() -> None:
    global _checked
    _checked = 0.0
    _refresh(force=True)


def all_records() -> Dict[str, Dict[str, Any]]:
    _refresh()
    return {k: dict(v) for k, v in _doc.items()}


def record(base: str) -> Optional[Dict[str, Any]]:
    _refresh()
    r = _doc.get(base)
    return dict(r) if r else None


def enabled(base: str) -> bool:
    r = record(base)
    if r is None:
        return bool(settings.get('topics.default_enabled'))
    return bool(r.get('enabled'))


def materialized(base: str) -> bool:
    r = record(base) or {}
    return bool(r.get('materialized')) and bool(settings.get('topics.allow_materialize'))


def retention(base: str, block: Optional[Dict[str, Any]] = None) -> Dict[str, int]:
    """Effective ``{max_events, max_age_seconds}``: the topic record, else the tool's
    ``stream.retention``, else the configured default, always within the ceilings."""
    r = (record(base) or {}).get('retention') or {}
    tool = (block or {}).get('retention') or {}
    ev = r.get('max_events') or tool.get('max_events') or settings.get('retention.max_events')
    age = r.get('max_age_seconds') or tool.get('max_age_seconds') or settings.get('retention.max_age_seconds')
    return {'max_events': max(1, min(int(ev), settings.get('retention.max_events_limit'))),
            'max_age_seconds': max(1, min(int(age), settings.get('retention.max_age_limit_seconds')))}


def idle_ttl(base: str) -> int:
    r = (record(base) or {}).get('ttl') or {}
    ceiling = settings.get('ttl.topic_idle_seconds')
    return max(1, min(int(r.get('topic_idle_seconds') or ceiling), ceiling))


def check(changes: Dict[str, Any]) -> Dict[str, Any]:
    """A record change normalised, or ValueError (values above a ceiling are refused, not clamped)."""
    out: Dict[str, Any] = {}
    for key, value in (changes or {}).items():
        if key in ('enabled', 'materialized'):
            out[key] = bool(value)
            if key == 'materialized' and value and not settings.get('topics.allow_materialize'):
                raise ValueError('streams.topics.allow_materialize is off')
        elif key == 'retention':
            r = {}
            for k, ceiling in (('max_events', 'retention.max_events_limit'),
                               ('max_age_seconds', 'retention.max_age_limit_seconds')):
                if (value or {}).get(k) is not None:
                    v = int(value[k])
                    if v < 1 or v > settings.get(ceiling):
                        raise ValueError(f'retention.{k} must be between 1 and {settings.get(ceiling)} '
                                         f'(streams.{ceiling})')
                    r[k] = v
            out['retention'] = r
        elif key == 'ttl':
            v = (value or {}).get('topic_idle_seconds')
            if v is not None:
                v = int(v)
                if v < 1 or v > settings.get('ttl.topic_idle_seconds'):
                    raise ValueError(f'ttl.topic_idle_seconds must be between 1 and '
                                     f'{settings.get("ttl.topic_idle_seconds")}')
                out['ttl'] = {'topic_idle_seconds': v}
        else:
            raise ValueError(f'unknown topic setting {key!r}')
    return out


def save(base: str, changes: Dict[str, Any], user: str = '') -> Dict[str, Any]:
    if not isinstance(base, str) or not base or len(base) > 300:
        raise ValueError('invalid topic name')
    checked = check(changes)
    _refresh(force=True)
    with _lock:
        doc = {k: dict(v) for k, v in _doc.items()}
        rec = dict(doc.get(base) or {'enabled': bool(settings.get('topics.default_enabled'))})
        rec.update(checked)
        rec['updated_by'], rec['updated_at'] = user, int(time.time())
        doc[base] = rec
        _storage().write_json(_path(), {'topics': doc})
    _announce()
    invalidate()
    return rec


def _announce() -> None:
    try:
        from sajha.core.state import get_state_store
        get_state_store().publish(CHANNEL, {'at': time.time()})
    except Exception as e:
        logger.warning(f'streams: topic change not announced to other workers: {e}')


def reset_for_tests() -> None:
    global _doc, _checked, _mtime
    with _lock:
        _doc, _checked, _mtime = {}, 0.0, -1.0
