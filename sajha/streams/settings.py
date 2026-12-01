"""
SAJHA MCP Server — streaming settings (``streams.*``) with runtime overrides.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Every key resolves through :func:`sajha.core.config._get` (env ``SAJHA_STREAMS_<KEY>`` →
``config/application.yml`` → the default here), read live.

**Configuration is the ceiling.** An administrator may switch a feature off, lower a ``max``
limit or raise a ``min`` limit at runtime from the console (``/admin/streams/settings``); the
override is kept in ``<streams.records_dir>/settings.json`` through the storage backend and
announced on the state store so every worker applies it at once. An override can never turn on
what configuration has off, or loosen a limit past its configured value. Keys marked
``restart`` are read once at start-up by whoever needs them and cannot be overridden.

Every key: docs/getting-started/Configuration Reference.md#streaming-tools.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# key (under streams.) -> (type, default, kind)
#   kind: restart | switch (bool, may be turned off) | max (int, may be lowered)
#         | min (int, may be raised) | plain (read live, no override)
SPEC: Dict[str, Tuple[type, Any, str]] = {
    'enabled': (bool, False, 'restart'),
    'cursor_secret': (str, '', 'restart'),
    'records_dir': (str, 'config/streams', 'restart'),
    'sources.internal.enabled': (bool, True, 'switch'),
    'sources.poll.enabled': (bool, True, 'switch'),
    'sources.kafka.enabled': (bool, False, 'switch'),
    'sources.activemq.enabled': (bool, False, 'switch'),
    'sources.pulsar.enabled': (bool, False, 'switch'),
    'sources.federated.enabled': (bool, False, 'switch'),
    'sources.poll.min_interval_seconds': (int, 5, 'min'),
    'sources.change_feed.enabled': (bool, True, 'switch'),
    'sources.change_feed.min_interval_seconds': (int, 5, 'min'),
    'sources.lease_ttl_seconds': (int, 30, 'restart'),
    'sources.linger_seconds': (int, 60, 'plain'),
    'modes.events': (bool, True, 'switch'),
    'modes.digest': (bool, True, 'switch'),
    'modes.state': (bool, True, 'switch'),
    'long_poll.enabled': (bool, True, 'switch'),
    'long_poll.max_wait_ms': (int, 20000, 'max'),
    'long_poll.max_waiting_reads': (int, 16, 'max'),
    'watches.enabled': (bool, True, 'switch'),
    'watches.workflow_handoff': (bool, False, 'switch'),
    'watches.max_per_user': (int, 20, 'max'),
    'watches.max_ttl_seconds': (int, 86400, 'max'),
    'watches.min_cooldown_seconds': (int, 60, 'min'),
    'watches.fire_history': (int, 50, 'plain'),
    'sql.enabled': (bool, False, 'switch'),
    'sql.max_rows': (int, 200, 'max'),
    'sql.timeout_seconds': (int, 10, 'max'),
    'hints.enabled': (bool, True, 'switch'),
    'hints.min_interval_ms': (int, 1000, 'min'),
    'topics.default_enabled': (bool, False, 'plain'),
    'topics.allow_materialize': (bool, True, 'switch'),
    'studio.enabled': (bool, True, 'switch'),
    'limits.max_topics': (int, 200, 'max'),
    'limits.max_subscriptions': (int, 1000, 'max'),
    'limits.max_subscriptions_per_user': (int, 20, 'max'),
    'limits.max_events_per_read': (int, 200, 'max'),
    'limits.max_result_bytes': (int, 32768, 'max'),
    'limits.max_event_bytes': (int, 8192, 'max'),
    'limits.max_state_rows': (int, 200, 'max'),
    'limits.max_state_keys': (int, 100000, 'max'),
    'retention.max_events': (int, 5000, 'plain'),
    'retention.max_events_limit': (int, 100000, 'max'),
    'retention.max_age_seconds': (int, 3600, 'plain'),
    'retention.max_age_limit_seconds': (int, 86400, 'max'),
    'ttl.subscription_idle_seconds': (int, 900, 'max'),
    'ttl.subscription_max_seconds': (int, 86400, 'max'),
    'ttl.cursor_max_age_seconds': (int, 86400, 'max'),
    'ttl.topic_idle_seconds': (int, 3600, 'max'),
    'ttl.state_key_seconds': (int, 86400, 'max'),
    # brokers and message formats (docs/architecture/Streaming Tools.md §16)
    'brokers.headers': (bool, True, 'switch'),
    'brokers.tombstones': (bool, True, 'switch'),
    'decoders.max_bytes': (int, 1048576, 'max'),
    'decoders.max_ms': (int, 1000, 'max'),
    'decoders.max_depth': (int, 64, 'max'),
    'decoders.json.big_numbers_as_text': (bool, True, 'switch'),
    'decoders.protobuf.enabled': (bool, True, 'switch'),
}

#: smallest value an int key may take (a zero window or limit would make nothing work)
_FLOOR = {'long_poll.max_wait_ms': 0, 'sources.poll.min_interval_seconds': 1,
          'sources.change_feed.min_interval_seconds': 1, 'decoders.max_bytes': 1,
          'decoders.max_ms': 1, 'decoders.max_depth': 1}

SETTINGS_CHANNEL = 'streams.settings'
_REFRESH_SECONDS = 2.0

_lock = threading.Lock()
_overrides: Dict[str, Any] = {}
_overrides_meta: Dict[str, Any] = {'revision': 0, 'updated_by': '', 'updated_at': 0}
_checked = 0.0
_mtime = -1.0
_listeners: list = []


# ── configured values ─────────────────────────────────────────────────

def _coerce(typ: type, raw: Any, default: Any) -> Any:
    if typ is bool:
        from sajha.core.config import parse_bool
        return parse_bool(raw, default) if raw not in (None, '') else default
    if typ is int:
        try:
            return int(float(raw)) if raw not in (None, '') else default
        except (TypeError, ValueError):
            return default
    return '' if raw is None else str(raw)


def configured(key: str) -> Any:
    """The configured value of ``streams.<key>`` (environment, then YAML, then default)."""
    typ, default, _ = SPEC[key]
    from sajha.core.config import _get
    value = _coerce(typ, _get(f'streams.{key}', '' if typ is not str else default), default)
    if typ is int:
        value = max(_FLOOR.get(key, 1 if key.startswith(('limits.', 'ttl.', 'retention.')) else 0), value)
    return value


def source_of(key: str) -> str:
    """Where the configured value came from: environment, file or default."""
    import os
    env = 'SAJHA_STREAMS_' + key.upper().replace('.', '_')
    if os.environ.get(env, '') != '':
        return 'environment'
    try:
        from sajha.core.config import _get
        sentinel = '\x00unset\x00'
        return 'file' if _get(f'streams.{key}', sentinel) != sentinel else 'default'
    except Exception:
        return 'default'


# ── runtime overrides ─────────────────────────────────────────────────

def records_dir() -> str:
    return (configured('records_dir') or 'config/streams').rstrip('/')


def _settings_path() -> str:
    return f'{records_dir()}/settings.json'


def _storage():
    from sajha.core.storage import get_storage
    return get_storage()


def _refresh(force: bool = False) -> None:
    global _checked, _mtime, _overrides, _overrides_meta
    now = time.time()
    if not force and now - _checked < _REFRESH_SECONDS:
        return
    with _lock:
        _checked = now
        try:
            st = _storage()
            p = _settings_path()
            if not st.exists(p):
                _overrides, _mtime = {}, -1.0
                return
            mtime = float(st.get_modified_time(p) or 0)
            if not force and mtime == _mtime:
                return
            doc = st.read_json(p) or {}
            _overrides = {k: v for k, v in dict(doc.get('overrides') or {}).items() if k in SPEC}
            _overrides_meta = {k: doc.get(k) for k in ('revision', 'updated_by', 'updated_at')}
            _mtime = mtime
        except Exception as e:
            logger.warning(f'streams: settings overrides unreadable ({e}); using configuration only')


def invalidate() -> None:
    """Re-read the overrides on next use (a change announced by another worker)."""
    global _checked
    _checked = 0.0
    _refresh(force=True)
    for fn in list(_listeners):
        try:
            fn()
        except Exception as e:
            logger.warning(f'streams: settings listener failed: {e}')


def add_listener(fn) -> None:
    """``fn()`` after any override change (this worker's or another's)."""
    if fn not in _listeners:
        _listeners.append(fn)


def overrides() -> Dict[str, Any]:
    _refresh()
    return dict(_overrides)


def overrides_meta() -> Dict[str, Any]:
    _refresh()
    return dict(_overrides_meta)


def check_override(key: str, value: Any) -> Any:
    """The override value normalised, or ValueError when it is not allowed (configuration is the ceiling)."""
    if key not in SPEC:
        raise ValueError(f'unknown setting streams.{key}')
    typ, default, kind = SPEC[key]
    if kind not in ('switch', 'max', 'min'):
        raise ValueError(f'streams.{key} cannot be changed at runtime'
                         + (' (needs a restart)' if kind == 'restart' else ''))
    conf = configured(key)
    v = _coerce(typ, value, None)
    if v is None:
        raise ValueError(f'streams.{key}: {value!r} is not a {typ.__name__}')
    if kind == 'switch' and v and not conf:
        raise ValueError(f'streams.{key} is off in configuration; the console can only switch it off')
    if kind == 'max' and v > conf:
        raise ValueError(f'streams.{key} may only be lowered at runtime (configured: {conf})')
    if kind == 'min' and v < conf:
        raise ValueError(f'streams.{key} may only be raised at runtime (configured: {conf})')
    if typ is int and v < _FLOOR.get(key, 1):
        raise ValueError(f'streams.{key} must be at least {_FLOOR.get(key, 1)}')
    return v


def save_overrides(changes: Dict[str, Any], user: str = '') -> Dict[str, Any]:
    """Apply ``changes`` ({key: value, or None to restore the configured value}); every value is
    checked before anything is written. Returns the new overrides."""
    checked: Dict[str, Any] = {}
    for key, value in (changes or {}).items():
        checked[key] = None if value is None else check_override(key, value)
    _refresh(force=True)
    with _lock:
        new = dict(_overrides)
        for key, value in checked.items():
            if value is None or value == configured(key):
                new.pop(key, None)
            else:
                new[key] = value
        doc = {'revision': int(_overrides_meta.get('revision') or 0) + 1, 'updated_by': user,
               'updated_at': int(time.time()), 'overrides': new}
        _storage().write_json(_settings_path(), doc)
    _announce()
    invalidate()
    return new


def _announce() -> None:
    try:
        from sajha.core.state import get_state_store
        get_state_store().publish(SETTINGS_CHANNEL, {'at': time.time()})
    except Exception as e:
        logger.warning(f'streams: settings change not announced to other workers: {e}')


# ── effective values ──────────────────────────────────────────────────

def get(key: str) -> Any:
    """The effective value: the configured value, tightened by a runtime override if any."""
    typ, default, kind = SPEC[key]
    conf = configured(key)
    if kind not in ('switch', 'max', 'min'):
        return conf
    ov = overrides().get(key)
    if ov is None:
        return conf
    try:
        ov = _coerce(typ, ov, None)
    except Exception:
        return conf
    if ov is None:
        return conf
    if kind == 'switch':
        return bool(conf and ov)
    if kind == 'max':
        return min(conf, ov)
    return max(conf, ov)


def enabled() -> bool:
    return bool(configured('enabled'))


def source_kind_enabled(kind: str) -> bool:
    """A built-in kind's switch; a kind added by a plugin follows ``streams.sources.<kind>.enabled``
    when configured, on otherwise."""
    key = f'sources.{kind}.enabled'
    if key in SPEC:
        return bool(get(key))
    from sajha.core.config import _bool
    return _bool(f'streams.{key}', True)


def describe_all() -> list:
    """Every key for the Settings page: configured value, its origin, override, effective value."""
    ov = overrides()
    out = []
    for key, (typ, default, kind) in SPEC.items():
        conf = configured(key)
        if key == 'cursor_secret':
            conf = 'set' if conf else ''
        out.append({'key': f'streams.{key}', 'name': key, 'type': typ.__name__, 'kind': kind,
                    'configured': conf, 'source': source_of(key), 'default': default if key != 'cursor_secret' else '',
                    'override': ov.get(key), 'effective': conf if key == 'cursor_secret' else get(key),
                    'restart': kind == 'restart', 'overridable': kind in ('switch', 'max', 'min')})
    return out


def reset_for_tests() -> None:
    global _overrides, _overrides_meta, _checked, _mtime
    with _lock:
        _overrides, _checked, _mtime = {}, 0.0, -1.0
        _overrides_meta = {'revision': 0, 'updated_by': '', 'updated_at': 0}
    _listeners.clear()
