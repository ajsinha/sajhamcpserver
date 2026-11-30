"""
SAJHA MCP Server — API key usage (``usage_count``, ``last_used``) counted in memory, written in batches.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Authenticating with a database API key used to commit ``usage_count += 1`` and ``last_used`` on every
request: an UPDATE, a commit and two reloads per call, which cost about a third of the throughput and
doubled the p99 for callers with database keys (performance review, 8.19.0). Now :func:`note` counts
in memory and one background writer adds the counts every ``auth.api_keys.usage_flush_seconds``
(default 5) with ``usage_count = usage_count + n``, an increment that is also correct when several
workers count the same key (the old read-modify-write could lose one). The counts show on the API key
pages up to one interval late; a crash loses at most one interval of counts. :func:`flush` runs at
shutdown.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_pending: Dict[int, List] = {}          # key id -> [count, last used (epoch seconds)]
_writer: Optional[threading.Thread] = None
_stop = threading.Event()


def interval() -> float:
    from sajha.core.config import _float
    return max(0.5, _float('auth.api_keys.usage_flush_seconds', 5.0))


def note(key_id: Optional[int]) -> None:
    """One authenticated request with this database key."""
    if not key_id:
        return
    now = time.time()
    with _lock:
        cur = _pending.get(key_id)
        if cur is None:
            _pending[key_id] = [1, now]
        else:
            cur[0] += 1
            cur[1] = now
    _ensure_writer()


def flush() -> int:
    """Write the pending counts now; returns how many keys were written."""
    with _lock:
        batch = dict(_pending)
        _pending.clear()
    if not batch:
        return 0
    try:
        from sqlalchemy import update
        from sajha.db.engine import session_scope
        from sajha.db.models import ApiKey
        with session_scope(commit=True) as db:
            for key_id, (n, ts) in batch.items():
                db.execute(update(ApiKey).where(ApiKey.id == key_id).values(
                    usage_count=ApiKey.usage_count + n,
                    last_used=datetime.fromtimestamp(ts, timezone.utc)))
        return len(batch)
    except Exception as e:
        logger.debug(f'API key usage not written ({e}); kept for the next flush')
        with _lock:                      # put them back, merged with what arrived meanwhile
            for key_id, (n, ts) in batch.items():
                cur = _pending.get(key_id)
                if cur is None:
                    _pending[key_id] = [n, ts]
                else:
                    cur[0] += n
                    cur[1] = max(cur[1], ts)
        return 0


def _loop() -> None:
    while not _stop.wait(interval()):
        flush()


def _ensure_writer() -> None:
    global _writer
    if _writer is not None and _writer.is_alive():
        return
    with _lock:
        if _writer is None or not _writer.is_alive():
            _stop.clear()
            _writer = threading.Thread(target=_loop, name='sajha-apikey-usage', daemon=True)
            _writer.start()


def shutdown() -> None:
    _stop.set()
    flush()


def pending() -> Dict[int, List]:
    with _lock:
        return {k: list(v) for k, v in _pending.items()}
