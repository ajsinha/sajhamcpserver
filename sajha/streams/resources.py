"""
SAJHA MCP Server — streams as MCP resources (``sajha://streams/...``).
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Stream hints (``notifications/resources/updated``) name these URIs; a client that receives one
can read the resource to see what changed before it calls ``sajha_stream_read``:

* ``sajha://streams/subscriptions/<stream_id>``  the owner's subscription: tool, topic, mode, the
  cursor's position against the head (lag), reads and events served, expiry. Owner or administrator.
* ``sajha://streams/watches/<watch_id>``  a watch's state, condition, fires and recent fire history.
  Owner or administrator.
* ``sajha://streams/topics/<topic>``  a topic's status: retained events, head sequence, last event
  time, whether a source runs, and the caller's own subscriptions to it. Anyone who may call the
  topic's streaming tool. Never event data: data comes only from a governed read.

``resources/list`` lists the caller's own open subscriptions and armed watches. Everything here is
"not found" while streams are off, and for a resource the caller may not see.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, List, Optional

PREFIX = 'sajha://streams/'
SUBS = PREFIX + 'subscriptions/'
WATCHES = PREFIX + 'watches/'
TOPICS = PREFIX + 'topics/'
_LIST_MAX = 50


def _on() -> bool:
    try:
        from sajha.streams import gate
        return gate.is_on()
    except Exception:
        return False


def _who(session: Optional[Dict[str, Any]]) -> str:
    return str((session or {}).get('user_id') or 'anonymous')


def _content(uri: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    # live and per caller: never cached (2026-07-28 caching hints; the handler keeps fields already set)
    return {'contents': [{'uri': uri, 'mimeType': 'application/json',
                          'text': json.dumps(payload, indent=2, default=str)}],
            'ttlMs': 0, 'cacheScope': 'private'}


def read(uri: str, session: Optional[Dict[str, Any]], is_admin: bool,
         can_see_tool: Callable[[str], bool]) -> Optional[Dict[str, Any]]:
    """The resources/read result, or None (not found or not the caller's)."""
    if not uri.startswith(PREFIX) or not _on():
        return None
    from sajha.streams.service import K, get_service
    svc = get_service()
    store = svc.store
    me = _who(session)
    if uri.startswith(SUBS):
        sub = store.get(K.sub(uri[len(SUBS):]))
        if not isinstance(sub, dict) or (sub.get('owner') != me and not is_admin):
            return None
        head = store.log_bounds(K.log(sub['topic']))[1]
        return _content(uri, {
            'stream_id': sub['id'], 'tool': sub.get('tool'), 'topic': sub.get('base'), 'mode': sub.get('mode'),
            'cursor_seq': sub.get('last_seq'), 'head_seq': head, 'lag': max(0, head - int(sub.get('last_seq') or 0)),
            'reads': sub.get('reads'), 'events': sub.get('events'), 'created': sub.get('created'),
            'last_read': sub.get('last_read'), 'expires_max': sub.get('expires_max'), 'closed': sub.get('closed'),
            'read_with': 'sajha_stream_read'})
    if uri.startswith(WATCHES):
        from sajha.streams.watches import K as WK, KF
        wid = uri[len(WATCHES):]
        w = store.get(WK(wid))
        if not isinstance(w, dict) or (w.get('owner') != me and not is_admin):
            return None
        fires = store.get(KF(wid)) or []
        from sajha.streams.watches import get_watch_service
        return _content(uri, dict(get_watch_service().view(w), recent_fires=list(fires)[-5:]))
    if uri.startswith(TOPICS):
        name = uri[len(TOPICS):]
        rec = store.get(K.topic(name))
        if not isinstance(rec, dict) or not rec.get('tool') or not can_see_tool(rec['tool']):
            return None
        first, last = store.log_bounds(K.log(name))
        mine = [s['id'] for s in svc._subs(me) if s.get('topic') == name and not s.get('closed')]
        return _content(uri, {
            'topic': rec.get('base') or name, 'tool': rec['tool'], 'retained': (last - first + 1) if first else 0,
            'head_seq': last, 'last_event': rec.get('last_event'),
            'source_running': store.lease_holder(K.src(name)) is not None, 'your_subscriptions': mine,
            'as_of': time.time()})
    return None


def listing(session: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The caller's own open subscriptions and armed watches as resources (at most a few dozen)."""
    if not _on():
        return []
    from sajha.streams.service import K, get_service
    svc = get_service()
    me = _who(session)
    out: List[Dict[str, Any]] = []
    for s in svc._subs(me):
        if s.get('closed'):
            continue
        out.append({'uri': SUBS + s['id'], 'name': f'Stream {s["id"]}', 'mimeType': 'application/json',
                    'description': f'Your stream over {s.get("tool")} ({s.get("base")}): position, lag and expiry'})
        if len(out) >= _LIST_MAX:
            return out
    from sajha.streams.watches import K as WK
    for _, w in svc.store.scan(WK()):
        if isinstance(w, dict) and w.get('owner') == me and w.get('state') in ('armed', 'paused'):
            out.append({'uri': WATCHES + w['id'], 'name': f'Watch {w["id"]}', 'mimeType': 'application/json',
                        'description': f'Your watch over {w.get("tool")}: state, fires and recent fires'})
            if len(out) >= _LIST_MAX:
                break
    return out


TEMPLATES = [
    {'uriTemplate': SUBS + '{stream_id}', 'name': 'Stream subscription', 'mimeType': 'application/json',
     'description': 'One of your open streams: position, lag, counts and expiry (sajha_stream_read reads it)'},
    {'uriTemplate': WATCHES + '{watch_id}', 'name': 'Stream watch', 'mimeType': 'application/json',
     'description': 'One of your watches: state, condition, fires and recent fires'},
    {'uriTemplate': TOPICS + '{topic}', 'name': 'Stream topic', 'mimeType': 'application/json',
     'description': 'A stream topic\'s status: retained events, head, last event, source, your subscriptions'},
]
