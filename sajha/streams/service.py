"""
SAJHA MCP Server — the stream service: topics, subscriptions, sources and reads.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

The design is docs/architecture/Streaming Tools.md. In short:

* A **topic** is one feed: a streaming tool plus the values of its ``stream.key`` arguments. Its
  events live in a bounded **event log** in the state store (memory, redis or database), with a **state
  view** (the latest event per ``stream.key_field``) beside it.
* Exactly one worker runs a topic's **source**, holding the source lease ``stream:src:<topic>``;
  it starts when a subscription or watch uses the topic and stops a linger time after the last one
  ends. The next holder resumes from the stored source position.
* A **subscription** is a record with an idle TTL and a maximum lifetime; its read position
  travels in a signed **cursor** (sajha/streams/cursor.py), so any worker serves any read.
* Every read is bounded in events, rows and bytes and says why it stopped (``stop_reason``); a
  cursor older than retention gets an explicit **gap**, never silence.

State-store keys (all with TTLs): ``stream:topic:<t>``, ``stream:log:<t>``, ``stream:sv:<t>:<h>``,
``stream:src:<t>``, ``stream:pos:<t>``, ``stream:sub:<id>``, ``stream:hint:<t>``.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from sajha.streams import cursor as cursors
from sajha.streams import digest as digests
from sajha.streams import gate, paths, settings, topics
from sajha.streams import metrics as M

logger = logging.getLogger(__name__)

WAKE_CHANNEL = 'streams.wake'
STOP_REASONS = ('max_events', 'max_rows', 'max_bytes', 'wait_elapsed', 'caught_up', 'gap', 'source_error',
                'cancelled')
MODES = ('events', 'digest', 'state')
_SUB_GRACE = 300            # a subscription record outlives its idle TTL so the reaper can audit its end
_DIGEST_SCAN = 10000        # most events one digest reads
_HINT_URI = 'sajha://streams/topics/'


class StreamError(ValueError):
    """The caller's mistake or a refusal (a tool error, not a server failure)."""


#: Set by SAJHA Net (sajha/net/integration/streams.py) while this instance, as a host, serves a stream call
#: forwarded from another instance (Streaming Tools.md §15): ``owner`` (``<net>/<sending instance>/<user>``),
#: ``modes`` offered, ``redact`` (a function over event data, or None), ``idle_seconds``, ``max_seconds``,
#: ``max_wait_ms``, ``watches`` and ``record`` (kept on the subscription: net, peer, user, home handle).
_net_binding: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar('sajha_stream_net',
                                                                                       default=None)


def net_binding() -> Optional[Dict[str, Any]]:
    return _net_binding.get()


def bind_net(binding: Dict[str, Any]):
    return _net_binding.set(binding)


def unbind_net(token) -> None:
    _net_binding.reset(token)


def _now() -> float:
    return time.time()


def _digest8(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode('utf-8')).hexdigest()[:10]


def _size(value: Any) -> int:
    return len(json.dumps(value, separators=(',', ':'), default=str).encode('utf-8'))


def _clip(data: Any, max_bytes: int) -> Any:
    """The value, or a marker with its original size and a preview when it is larger than ``max_bytes``."""
    n = _size(data)
    if n <= max_bytes:
        return data
    text = json.dumps(data, separators=(',', ':'), default=str)
    return {'_truncated': True, 'original_bytes': n, 'preview': text[:max(0, max_bytes // 2)]}


# ── keys ──────────────────────────────────────────────────────────────

class K:
    @staticmethod
    def topic(t: str) -> str: return f'stream:topic:{t}'
    @staticmethod
    def log(t: str) -> str: return f'stream:log:{t}'
    @staticmethod
    def sv(t: str, h: str = '') -> str: return f'stream:sv:{t}:{h}'
    @staticmethod
    def src(t: str) -> str: return f'stream:src:{t}'
    @staticmethod
    def pos(t: str) -> str: return f'stream:pos:{t}'
    @staticmethod
    def sub(i: str = '') -> str: return f'stream:sub:{i}'
    @staticmethod
    def hint(t: str) -> str: return f'stream:hint:{t}'


@dataclass
class Topic:
    name: str                       # the feed's id: base, or base[<digest of the key arguments>]
    base: str                       # what an administrator manages (topic records)
    tool: str                       # the streaming tool that defines it
    args: Dict[str, Any] = field(default_factory=dict)

    def record(self) -> Dict[str, Any]:
        return {'name': self.name, 'base': self.base, 'tool': self.tool, 'args': self.args}


def topic_for(tool_name: str, block: Dict[str, Any], arguments: Dict[str, Any]) -> Topic:
    """The topic a call names. ``stream.topic`` may be a template over the key arguments
    (``"orders_db/{topic}"``): the base an administrator manages is then one per value."""
    keys = block.get('key') or []
    args = {k: arguments[k] for k in keys if k in arguments and arguments[k] is not None}
    base = str(block.get('topic') or tool_name)
    if '{' in base:
        try:
            base = base.format(**{k: str(v) for k, v in args.items()})
        except (KeyError, IndexError, ValueError):
            raise StreamError(f'the arguments {", ".join(keys)} are required to name the topic')
    return Topic(base if not args else f'{base}[{_digest8(args)}]', base, tool_name, args)


class _Running:
    """A source this worker runs (it holds the lease)."""

    def __init__(self, topic: Topic, source: Any):
        self.topic = topic
        self.source = source
        self.stop = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.idle_since: Optional[float] = None


class StreamService:
    def __init__(self, registry: Any = None, store: Any = None, worker_id: Optional[str] = None):
        from sajha.core import state as state_mod
        self.registry = registry
        self.store = store or state_mod.get_state_store()
        self.worker_id = worker_id or state_mod.WORKER_ID
        self._running: Dict[str, _Running] = {}
        self._lock = threading.RLock()
        self._cond = threading.Condition()
        self._waiting = 0
        self._ticker: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._unsubs: List[Callable[[], None]] = []
        self._state_count: Dict[str, Tuple[float, int]] = {}
        self._conflation: Dict[str, Dict[str, Any]] = {}
        self.event_listeners: List[Callable[[Topic, List[Dict[str, Any]]], None]] = []
        #: more topics to keep running (watches): callables returning Topics
        self.active_hooks: List[Callable[[], List[Topic]]] = []
        self._last_active: Dict[str, float] = {}

    # ── lifecycle ──────────────────────────────────────────────────

    def start(self) -> None:
        if self._ticker is not None:
            return
        self._stop.clear()
        try:
            self._unsubs.append(self.store.subscribe(WAKE_CHANNEL, lambda m: self._wake()))
            self._unsubs.append(self.store.subscribe(settings.SETTINGS_CHANNEL, lambda m: settings.invalidate()))
            self._unsubs.append(self.store.subscribe(topics.CHANNEL, lambda m: topics.invalidate()))
        except Exception as e:
            logger.warning(f'streams: cross-worker wake-ups unavailable ({e}); reads poll the log')
        self._ticker = threading.Thread(target=self._tick_loop, name='sajha-streams', daemon=True)
        self._ticker.start()

    def shutdown(self) -> None:
        self._stop.set()
        for u in self._unsubs:
            try:
                u()
            except Exception:
                pass
        self._unsubs.clear()
        with self._lock:
            names = list(self._running)
        for n in names:
            self._stop_source(n, release=True)
        self._wake()
        self._ticker = None

    # ── tools ──────────────────────────────────────────────────────

    def _registry(self):
        if self.registry is None:
            from sajha.tools.tools_registry import get_tools_registry
            self.registry = get_tools_registry()
        return self.registry

    def _tool(self, name: str):
        return self._registry().get_tool(name)

    def block_of(self, tool_name: str) -> Dict[str, Any]:
        tool = self._tool(tool_name)
        block = (getattr(tool, 'config', None) or {}).get('stream') if tool else None
        if not isinstance(block, dict) or block.get('shared'):
            raise StreamError(f'{tool_name} is not a streaming tool (or is not available now)')
        return block

    def streaming_tools(self) -> List[Any]:
        out = []
        for tool in list(self._registry().tools.values()):
            block = (getattr(tool, 'config', None) or {}).get('stream')
            if isinstance(block, dict) and not block.get('shared') and tool.enabled:
                out.append(tool)
        return out

    # ── caller and limits ──────────────────────────────────────────

    @staticmethod
    def _caller():
        from sajha.observability.caller import current
        return current()

    def owner(self) -> str:
        """Who owns subscriptions and watches now: the caller, or, for a call forwarded through SAJHA Net, the
        net binding (never mixed with the same account's local subscriptions)."""
        b = _net_binding.get()
        return str(b['owner']) if b else self._caller().user_id

    def _subs(self, owner: Optional[str] = None) -> List[Dict[str, Any]]:
        out = []
        for _, rec in self.store.scan(K.sub()):
            if isinstance(rec, dict) and (owner is None or rec.get('owner') == owner):
                out.append(rec)
        return out

    def modes_for(self, block: Dict[str, Any]) -> List[str]:
        declared = [m for m in (block.get('modes') or ['digest', 'events']) if m in MODES]
        if not block.get('key_field'):
            declared = [m for m in declared if m != 'state']
        return [m for m in declared if settings.get(f'modes.{m}')]

    def _allowed_modes(self, block: Dict[str, Any], ob: Dict[str, Any]) -> List[str]:
        b = _net_binding.get()
        return [m for m in self.modes_for(block) if (not ob.get('modes') or m in ob['modes'])
                and (b is None or m in (b.get('modes') or ()))]

    def default_mode(self, block: Dict[str, Any]) -> str:
        allowed = self.modes_for(block)
        if block.get('default_mode') in allowed:       # the tool's own choice, when it is offered now
            return block['default_mode']
        for m in (('state', 'digest', 'events') if block.get('key_field') else ('digest', 'events')):
            if m in allowed:
                return m
        raise StreamError('no read mode is enabled for this stream (streams.modes.*)')

    def _check_access(self, tool: Any, block: Dict[str, Any]) -> Optional[str]:
        """Why the current caller may not use this stream now (None: may)."""
        caller = self._caller()
        if caller.can_execute(tool.name) is False:
            return f'you may no longer call {tool.name}'
        wrapped = (block.get('source') or {}).get('tool')
        if wrapped and caller.can_execute(wrapped) is False:
            return f'you may not call {wrapped}, which this stream reads'
        try:
            from sajha.policy import get_engine
            from sajha.policy.context import source as _source
            decision = get_engine().denies(tool, _source())
            if decision is not None:
                return f'policy now denies {tool.name}'
        except Exception:
            pass
        return None

    # ── topics and sources ─────────────────────────────────────────

    def _touch_topic(self, topic: Topic) -> None:
        self.store.set(K.topic(topic.name), dict(topic.record(), last_used=_now()), ttl=topics.idle_ttl(topic.base))

    def _topic_record(self, name: str) -> Optional[Topic]:
        rec = self.store.get(K.topic(name))
        if not isinstance(rec, dict):
            return None
        return Topic(rec['name'], rec.get('base') or rec['name'], rec.get('tool') or '', rec.get('args') or {})

    def _make_source(self, topic: Topic, block: Dict[str, Any]):
        from sajha.streams.sources import source_class
        src = block.get('source') or {}
        cls = source_class(src)
        problems = cls.validate(src)
        if problems:
            raise StreamError('; '.join(problems))
        position = self.store.get(K.pos(topic.name)) or {}
        src = dict(src, _materialized=topics.materialized(topic.base))
        source = cls(topic, src, lambda items, t=topic: self.emit(t, items), position)
        source.registry = self._registry()
        return source

    def _lease_ttl(self) -> float:
        return float(settings.configured('sources.lease_ttl_seconds'))

    def ensure_source(self, topic: Topic, prime: bool = False) -> bool:
        """Run the topic's source here if nobody does; True when this worker runs it."""
        with self._lock:
            if topic.name in self._running:
                return True
        if not self.store.lease_claim(K.src(topic.name), self.worker_id, self._lease_ttl()):
            return False
        block = self.block_of(topic.tool)
        source = self._make_source(topic, block)
        run = _Running(topic, source)
        with self._lock:
            if topic.name in self._running:
                return True
            self._running[topic.name] = run
        try:
            source.start()
            if prime and self.store.log_bounds(K.log(topic.name))[1] == 0:
                source.prime()
                self._save_position(run)
        except Exception as e:
            source._fail(e)
            logger.warning(f'stream source {topic.name} failed to start: {e}')
        run.thread = threading.Thread(target=self._source_loop, args=(run,), name=f'sajha-stream-src', daemon=True)
        run.thread.start()
        logger.info(f'stream source started for {topic.name} ({getattr(source, "kind", "?")}) on {self.worker_id}')
        return True

    def _source_loop(self, run: _Running) -> None:
        failing_since: Optional[float] = None
        while not run.stop.is_set() and not self._stop.is_set():
            try:
                run.source.tick(_now())
                self.flush_conflated(run.topic)
                self._save_position(run)
            except Exception as e:
                run.source._fail(e)
                logger.warning(f'stream source {run.topic.name}: {e}')
            if run.source.last_error:
                M.SOURCE_ERRORS.inc((run.topic.tool,))
            # a source failing for a minute raises streams.source_down:<topic>; it clears when it recovers
            err = run.source.last_error
            if err and failing_since is None:
                failing_since = _now()
            if err and failing_since is not None and _now() - failing_since >= 60:
                self._notice_source(run.topic, err)
                failing_since = float('inf')
            elif not err and failing_since is not None:
                if failing_since == float('inf'):
                    self._notice_source(run.topic, '')
                failing_since = None
            run.stop.wait(1.0)

    @staticmethod
    def _notice_source(topic: Topic, error: str) -> None:
        try:
            from sajha import notices
            nid = f'streams.source_down:{topic.base}'
            if error:
                notices.raise_notice(nid, severity='warning', source='streams',
                                     title=f'Stream source for {topic.base} is failing', detail=error[:500],
                                     link='/admin/streams', ttl_minutes=0)
            else:
                notices.clear_notice(nid)
        except Exception:
            pass

    def _save_position(self, run: _Running) -> None:
        try:
            self.store.set(K.pos(run.topic.name), run.source.position(), ttl=topics.idle_ttl(run.topic.base))
        except Exception as e:
            logger.debug(f'stream position not saved: {e}')

    def _stop_source(self, name: str, release: bool = True) -> None:
        with self._lock:
            run = self._running.pop(name, None)
        if run is None:
            return
        run.stop.set()
        try:
            run.source.stop()
        except Exception as e:
            logger.debug(f'stream source stop: {e}')
        self._save_position(run)
        if release:
            self.store.lease_release(K.src(name), self.worker_id)
        logger.info(f'stream source stopped for {name} on {self.worker_id}')

    def source_health(self, name: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            run = self._running.get(name)
        return run.source.health() if run else None

    # ── ingest ─────────────────────────────────────────────────────

    def emit(self, topic: Topic, items: List[Dict[str, Any]]) -> List[int]:
        """Append items from a source: conflate, clip, log, state view, wake readers, hint, listeners."""
        if not items:
            return []
        try:
            block = self.block_of(topic.tool)
        except StreamError:
            return []
        conf = block.get('conflate')
        if isinstance(conf, dict) and conf.get('key') and int(conf.get('interval_ms') or 0) > 0:
            items = self._conflate(topic, conf, items)
            if not items:
                return []
        return self._append(topic, block, items)

    # -- conflation: the latest event per key per interval --------------------
    #
    # ``stream.conflate: {key: "$.symbol", interval_ms: 1000}``. The first event for a key in an interval is
    # appended at once; later ones in the same interval replace each other in a pending slot, and the slot
    # is appended when the interval ends (flush_conflated, on the source's own thread). Events without the
    # key pass through. Kept in this process only: it runs where the source runs.

    def _conflate(self, topic: Topic, conf: Dict[str, Any], items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        interval = int(conf['interval_ms']) / 1000.0
        now = _now()
        out = []
        with self._lock:
            st = self._conflation.setdefault(topic.name, {'last': {}, 'pending': {}, 'conf': conf})
            st['conf'] = conf
            for item in items:
                k = paths.get(item.get('data'), conf['key'], None)
                if k is None or isinstance(k, (dict, list)):
                    out.append(item)
                    continue
                k = str(k)
                last = st['last'].get(k)
                if last is not None and now - last < interval:
                    if k in st['pending']:
                        M.CONFLATED.inc((topic.tool,))
                    st['pending'][k] = item            # the latest wins
                    continue
                st['last'][k] = now
                st['pending'].pop(k, None)
                out.append(item)
            cap = settings.get('limits.max_state_keys')
            if len(st['last']) > cap:                   # forget the keys quiet the longest
                for k in sorted(st['last'], key=st['last'].get)[:len(st['last']) - cap]:
                    if k not in st['pending']:
                        st['last'].pop(k, None)
        return out

    def flush_conflated(self, topic: Topic) -> None:
        with self._lock:
            st = self._conflation.get(topic.name)
            if not st or not st['pending']:
                return
            interval = int(st['conf'].get('interval_ms') or 0) / 1000.0
            now = _now()
            due = [k for k in st['pending'] if now - st['last'].get(k, 0) >= interval]
            items = [st['pending'].pop(k) for k in due]
            for k in due:
                st['last'][k] = now
        if items:
            try:
                self._append(topic, self.block_of(topic.tool), items)
            except StreamError:
                pass

    def _append(self, topic: Topic, block: Dict[str, Any], items: List[Dict[str, Any]]) -> List[int]:
        ret = topics.retention(topic.base, block)
        ttl = topics.idle_ttl(topic.base)
        max_event = min(int((block.get('read') or {}).get('max_event_bytes') or 10 ** 9),
                        settings.get('limits.max_event_bytes'))
        key_field = block.get('key_field')
        events = [{'id': item.get('id'), 'time': item.get('time'), 'ingest': _now(),
                   'data': _clip(self._mask(block, item.get('data')), max_event)} for item in items]
        # one round trip for the whole batch on redis (log_append_many)
        seqs = self.store.log_append_many(K.log(topic.name), events, max_len=ret['max_events'],
                                          max_age=ret['max_age_seconds'], ttl=ttl)
        state_on = bool(key_field) and settings.get('modes.state')
        for ev, seq, item in zip(events, seqs, items):
            ev['seq'] = seq
            if state_on:
                self._state_put(topic, key_field, ev, remove=bool(item.get('tombstone')))
        self.store.set(K.topic(topic.name), dict(topic.record(), last_used=self._last_used(topic.name),
                                                 last_event=_now()), ttl=ttl)
        self._wake(publish=True, topic=topic.name)
        M.EVENTS.inc((topic.tool,), len(events))
        self._hint(topic)
        for fn in list(self.event_listeners):
            try:
                fn(topic, events)
            except Exception as e:
                logger.warning(f'stream event listener failed: {e}')
        return seqs

    def _last_used(self, name: str) -> float:
        rec = self.store.get(K.topic(name))
        return float((rec or {}).get('last_used') or _now()) if isinstance(rec, dict) else _now()

    def _mask(self, block: Dict[str, Any], data: Any) -> Any:
        """Masking by field path (a broker connection's rules, or ``stream.mask``) before an event is stored."""
        rules = block.get('mask') or []
        if not rules or not isinstance(data, (dict, list)):
            return data
        data = json.loads(json.dumps(data, default=str))
        for path in rules:
            try:
                parts = paths.parse(path)
            except ValueError:
                continue
            cur = data
            for p in parts[:-1]:
                cur = cur[p] if isinstance(cur, (dict, list)) and (
                    (isinstance(cur, dict) and p in cur) or (isinstance(cur, list) and isinstance(p, int) and p < len(cur))) else None
                if cur is None:
                    break
            last = parts[-1] if parts else None
            if isinstance(cur, dict) and last in cur:
                cur[last] = '***'
        return data

    def _state_put(self, topic: Topic, key_field: str, ev: Dict[str, Any], remove: bool = False) -> None:
        key = paths.get(ev.get('data'), key_field, None)
        if key is None or isinstance(key, (dict, list)):
            return
        h = _digest8(key)
        sk = K.sv(topic.name, h)
        if remove:                      # a tombstone (a broker message with no value) removes its key
            self.store.delete(sk)
            return
        cap = settings.get('limits.max_state_keys')
        # the existence check (a round trip) only matters near the key cap
        if self._state_keys(topic.name) >= 0.9 * cap and self.store.get(sk) is None \
                and self._state_keys(topic.name) >= cap:
            return
        self.store.set(sk, {'key': key, 'seq': ev['seq'], 'ingest': ev['ingest'], 'time': ev.get('time'),
                            'data': ev['data']}, ttl=settings.get('ttl.state_key_seconds'))
        at, n = self._state_count.get(topic.name, (0.0, 0))
        self._state_count[topic.name] = (at, n + 1)

    def _state_keys(self, name: str) -> int:
        at, n = self._state_count.get(name, (0.0, 0))
        if _now() - at > 30:
            c = self.store.count(K.sv(name))
            n = c if c is not None else sum(1 for _ in self.store.scan(K.sv(name)))
            self._state_count[name] = (_now(), n)
        return n

    def _hint(self, topic: Topic) -> None:
        if not settings.get('hints.enabled'):
            return
        ms = settings.get('hints.min_interval_ms')
        if not self.store.add(K.hint(topic.name), 1, ttl=max(0.05, ms / 1000.0)):
            return
        try:
            from sajha.core.change_bus import RESOURCE_UPDATED, get_change_bus
            get_change_bus().publish(RESOURCE_UPDATED, _HINT_URI + topic.name)
        except Exception as e:
            logger.debug(f'stream hint: {e}')

    def _wake(self, publish: bool = False, topic: str = '') -> None:
        with self._cond:
            self._cond.notify_all()
        if publish and self.store.shared:
            try:
                self.store.publish(WAKE_CHANNEL, {'topic': topic})
            except Exception:
                pass

    # ── open / read / close ────────────────────────────────────────

    @staticmethod
    def refuse_net() -> None:
        """A call forwarded from another instance reaches a stream only through SAJHA Net's stream binding
        (``sajhanet.streams.*``, Streaming Tools.md §15); any other is refused, even if an export rule named a
        stream tool."""
        if _policy_source() == 'sajhanet' and _net_binding.get() is None:
            raise StreamError('streams are not offered across SAJHA Net here; open the stream on the instance '
                              'that hosts it')

    def open(self, tool: Any, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self.refuse_net()
        if not gate.is_on():
            raise StreamError(f'streaming is not available: {gate.status()["reason"]}')
        block = (tool.config or {}).get('stream') or {}
        why = self._check_access(tool, block)
        if why:
            raise StreamError(why)
        topic = topic_for(tool.name, block, arguments)
        if not topics.enabled(topic.base):
            raise StreamError(f'the topic {topic.base} is not enabled; an administrator enables it on the '
                              'Streams > Topics page (/admin/streams/topics)')
        owner = self.owner()
        nb = _net_binding.get()
        mine = self._subs(owner)
        if len(mine) >= settings.get('limits.max_subscriptions_per_user'):
            raise StreamError(f'you have {len(mine)} open streams, the most allowed '
                              '(streams.limits.max_subscriptions_per_user); close one with sajha_stream_close')
        if sum(1 for _ in self.store.scan(K.sub())) >= settings.get('limits.max_subscriptions'):
            raise StreamError('the server has as many open streams as it allows (streams.limits.max_subscriptions)')
        live = {r['name'] for _, r in self.store.scan(K.topic('')) if isinstance(r, dict) and 'name' in r}
        if topic.name not in live and len(live) >= settings.get('limits.max_topics'):
            raise StreamError('the server has as many live topics as it allows (streams.limits.max_topics)')
        ob = self._obligation(tool, arguments)
        allowed = self._allowed_modes(block, ob)
        mode = arguments.get('mode') or next((m for m in [self.default_mode(block)] + allowed if m in allowed), None)
        if mode not in allowed:
            raise StreamError(f'mode {mode!r} is not available for this stream (available: '
                              f'{", ".join(allowed) or "none"})')
        if ob.get('max_subscriptions') is not None:
            same = [s for s in mine if s.get('tool') == tool.name and not s.get('closed')]
            if len(same) >= ob['max_subscriptions']:
                raise StreamError(f'policy allows you {ob["max_subscriptions"]} open stream(s) of {tool.name}')
        self._check_window(ob, arguments)
        self._touch_topic(topic)
        self.ensure_source(topic, prime=True)
        after = self._start_seq(topic, arguments.get('start'))
        now = _now()
        ttl_block = block.get('ttl') or {}
        idle = min(int(ttl_block.get('subscription_idle_seconds') or 10 ** 9), settings.get('ttl.subscription_idle_seconds'))
        lifetime = min(int(ttl_block.get('subscription_max_seconds') or 10 ** 9), settings.get('ttl.subscription_max_seconds'),
                       int(ob.get('max_lifetime') or 10 ** 9))
        if nb:                                              # across a net: shorter lifetimes (sajhanet.streams.ttl.*)
            idle = min(idle, int(nb.get('idle_seconds') or idle))
            lifetime = min(lifetime, int(nb.get('max_seconds') or lifetime))
        sid = 'st_' + secrets.token_urlsafe(12)
        sub = {'id': sid, 'owner': owner, 'tool': tool.name, 'topic': topic.name, 'base': topic.base,
               'args_digest': _digest8(topic.args), 'mode': mode, 'created': now, 'last_read': now,
               'idle_seconds': idle, 'expires_max': now + lifetime, 'reads': 0, 'events': 0, 'bytes': 0,
               'first_seq': None, 'last_seq': after, 'transcript': '', 'gaps': 0,
               'source': _policy_source(), 'obligation': ob}
        if nb:
            sub['net'] = dict(nb.get('record') or {})
        self.store.set(K.sub(sid), sub, ttl=idle + _SUB_GRACE)
        self._audit('stream.open', owner, sub, 'success')
        result = self._result(sub, block, after, mode, self._cap(ob, arguments), wait_ms=0)
        self._account(sub, result)
        return dict({'stream_id': sid, 'topic': topic.base, 'mode': mode,
                     'expires_at': int(min(now + idle, sub['expires_max'])),
                     'read_with': 'sajha_stream_read', 'close_with': 'sajha_stream_close'}, **result)

    def _start_seq(self, topic: Topic, start: Any) -> int:
        """The sequence number a new subscription starts after (a tagged union; default ``now``)."""
        log = K.log(topic.name)
        first, last = self.store.log_bounds(log)
        if start in (None, '', 'now'):
            return last
        if start == 'earliest':
            return (first or 1) - 1 if first else last
        if not isinstance(start, dict):
            raise StreamError("start must be 'now', 'earliest', or one of {last: N}, {seconds_back: N}, "
                              "{time: <epoch seconds>}")
        if 'last' in start:
            n = max(0, int(start['last']))
            return max((first or 1) - 1, last - n) if first else last
        if 'seconds_back' in start or 'time' in start:
            since = _now() - float(start['seconds_back']) if 'seconds_back' in start else float(start['time'])
            after = (first or 1) - 1 if first else last
            while True:
                batch = self.store.log_read(log, after, 500)
                if not batch:
                    return last
                for seq, at, _ in batch:
                    if at >= since:
                        return seq - 1
                after = batch[-1][0]
        raise StreamError("start must be 'now', 'earliest', or one of {last: N}, {seconds_back: N}, {time: N}")

    @staticmethod
    def _obligation(tool: Any, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """The policy ``stream`` obligation of the rules matching this open (Policy and Audit §3.2)."""
        try:
            from sajha.policy import get_engine
            return get_engine().stream_obligation(tool, arguments) or {}
        except Exception as e:
            logger.debug(f'stream obligation: {e}')
            return {}

    @staticmethod
    def _check_window(ob: Dict[str, Any], args: Dict[str, Any]) -> None:
        least = ob.get('min_window_seconds')
        w = args.get('window_seconds')
        if least and w is not None and float(w) < least:
            raise StreamError(f'policy requires digest windows of at least {least} seconds')

    @staticmethod
    def _cap(ob: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
        args = _model_defaults(args)
        most = ob.get('max_events_per_read')
        if not most:
            return args
        args = dict(args)
        for k in ('max_events', 'max_rows'):
            args[k] = min(int(args.get(k) or most), most)
        return args

    def _get_sub(self, sid: Any) -> Dict[str, Any]:
        if not isinstance(sid, str) or not sid.startswith('st_') or len(sid) > 64:
            raise StreamError('unknown stream_id')
        sub = self.store.get(K.sub(sid))
        if not isinstance(sub, dict):
            raise StreamError('unknown or expired stream_id; open the stream again')
        if sub.get('owner') != self.owner():
            raise StreamError('unknown or expired stream_id; open the stream again')    # never reveal another's
        return sub

    def read(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self.refuse_net()
        sub = self._get_sub(arguments.get('stream_id'))
        if sub.get('closed'):
            self.store.delete(K.sub(sub['id']))
            raise StreamError(f'this stream was closed: {sub["closed"]}')
        if _now() > float(sub.get('expires_max') or 0):
            self._close(sub, 'ttl')
            raise StreamError('this stream reached its maximum lifetime and was closed; open it again')
        tool = self._tool(sub['tool'])
        if tool is None:
            self._close(sub, 'tool_unavailable')
            raise StreamError(f'{sub["tool"]} is no longer available; the stream was closed')
        block = tool.config.get('stream') or {}
        why = self._check_access(tool, block)
        if why:
            self._close(sub, 'revoked')
            raise StreamError(f'{why}; the stream was closed')
        try:
            cur = cursors.verify(arguments.get('cursor'), owner=sub['owner'], sub=sub['id'],
                                 max_age_seconds=settings.get('ttl.cursor_max_age_seconds'))
        except cursors.CursorError as e:
            raise StreamError(str(e))
        ob = sub.get('obligation') or {}
        allowed = self._allowed_modes(block, ob)
        mode = arguments.get('mode') or sub.get('mode')
        if mode not in allowed:
            raise StreamError(f'mode {mode!r} is not available (available: {", ".join(allowed)})')
        self._check_window(ob, arguments)
        arguments = self._cap(ob, arguments)
        topic = Topic(sub['topic'], sub['base'], sub['tool'], {})
        rec = self._topic_record(sub['topic'])
        if rec is not None:
            topic = rec
        self._touch_topic(topic)
        self.ensure_source(topic)
        wait = int(arguments.get('wait_ms') or 0) if settings.get('long_poll.enabled') else 0
        wait = max(0, min(wait, settings.get('long_poll.max_wait_ms'),
                          int((block.get('read') or {}).get('max_wait_ms') or 10 ** 9)))
        nb = _net_binding.get()
        if nb is not None:                                  # across a net: below the hop's deadline
            wait = min(wait, max(0, int(nb.get('max_wait_ms') or 0)))
        result = self._result(sub, block, int(cur['s']), mode, arguments, wait_ms=wait)
        self._account(sub, result)
        return result

    def _account(self, sub: Dict[str, Any], result: Dict[str, Any]) -> None:
        """Statistics, the transcript digest (ranges and sizes served) and a fresh idle TTL."""
        served = result.get('seq_range')
        size = _size(result)

        def fn(cur):
            if not isinstance(cur, dict):
                return None
            cur = dict(cur)
            cur['reads'] = int(cur.get('reads') or 0) + 1
            cur['events'] = int(cur.get('events') or 0) + int(result.get('_served_events') or 0)
            cur['bytes'] = int(cur.get('bytes') or 0) + size
            cur['last_read'] = _now()
            cur['last_seq'] = result.get('_cursor_seq', cur.get('last_seq'))
            if result.get('gap'):
                cur['gaps'] = int(cur.get('gaps') or 0) + 1
            if served:
                if cur.get('first_seq') is None:
                    cur['first_seq'] = served[0]
                cur['transcript'] = hashlib.sha256(
                    f'{cur.get("transcript", "")}|{served[0]}-{served[1]}:{size}'.encode()).hexdigest()
            return cur
        try:
            self.store.update(K.sub(sub['id']), fn, ttl=int(sub.get('idle_seconds') or 900) + _SUB_GRACE)
        except Exception as e:
            logger.debug(f'stream accounting: {e}')
        result.pop('_served_events', None)
        result.pop('_cursor_seq', None)

    def close(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self.refuse_net()
        sub = self._get_sub(arguments.get('stream_id'))
        totals = self._close(sub, 'closed by owner')
        return {'closed': True, 'stream_id': sub['id'], 'totals': totals}

    def _close(self, sub: Dict[str, Any], reason: str, actor: Optional[str] = None,
               keep_record: bool = False) -> Dict[str, Any]:
        """End a subscription and audit its totals. ``keep_record``: leave a tombstone so the owner's
        next read is told why (a force-close by an administrator)."""
        cur = self.store.get(K.sub(sub['id'])) or sub
        totals = {k: cur.get(k) for k in ('reads', 'events', 'bytes', 'first_seq', 'last_seq', 'gaps')}
        totals['duration_seconds'] = round(_now() - float(cur.get('created') or _now()), 1)
        totals['transcript_digest'] = cur.get('transcript') or ''
        if keep_record:
            self.store.set(K.sub(sub['id']), dict(cur, closed=reason), ttl=_SUB_GRACE)
        else:
            self.store.delete(K.sub(sub['id']))
        self._audit('stream.close', actor or cur.get('owner'), cur, 'success', reason=reason, totals=totals)
        return totals

    def sql(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """``sajha_stream_sql``: one read-only SELECT over a subscription's window (sajha/streams/sql.py)."""
        self.refuse_net()
        if not settings.get('sql.enabled'):
            raise StreamError('SQL over a stream is switched off (streams.sql.enabled)')
        sub = self._get_sub(arguments.get('stream_id'))
        if sub.get('closed'):
            raise StreamError(f'this stream was closed: {sub["closed"]}')
        tool = self._tool(sub['tool'])
        if tool is None:
            raise StreamError(f'{sub["tool"]} is no longer available')
        why = self._check_access(tool, tool.config.get('stream') or {})
        if why:
            raise StreamError(why)
        from sajha.streams import sql as stream_sql
        out = stream_sql.run(self, sub, arguments.get('sql'), arguments.get('max_rows'))
        M.READS.inc((sub.get('tool'), 'sql', out.get('stop_reason') or ''))
        return out

    def list_mine(self) -> Dict[str, Any]:
        self.refuse_net()
        owner = self.owner()
        out = []
        for s in self._subs(owner):
            if s.get('closed'):
                continue
            out.append({k: s.get(k) for k in ('id', 'tool', 'topic', 'mode', 'created', 'last_read', 'reads',
                                               'events', 'expires_max')})
        return {'subscriptions': sorted(out, key=lambda s: s.get('created') or 0), 'count': len(out)}

    # ── results ────────────────────────────────────────────────────

    def _result(self, sub: Dict[str, Any], block: Dict[str, Any], after: int, mode: str,
                args: Dict[str, Any], wait_ms: int = 0) -> Dict[str, Any]:
        log = K.log(sub['topic'])
        ret = topics.retention(sub['base'], block)
        first, last = self.store.log_bounds(log)
        out: Dict[str, Any] = {'mode': mode}
        gap = None
        if last < after:                                   # the log was lost (restart, expiry) and restarted
            gap = {'from': None, 'to': None, 'reason': 'log_reset'}
            after = 0
        if first is not None and after < first - 1:
            gap = {'from': after + 1, 'to': first - 1, 'reason': 'retention'}
            after = first - 1
        elif first is None and last > after:               # everything after the cursor aged out
            gap = {'from': after + 1, 'to': last, 'reason': 'retention'}
            after = last
        if gap:
            out['gap'] = gap
        if mode == 'state':
            out.update(self._state_result(sub, block, args))
            new_cursor = last
            out['_served_events'] = 0
        elif mode == 'digest':
            out.update(self._digest_result(sub, block, after, args, ret))
            new_cursor = out.pop('_cursor', after)
        else:
            waited = ''
            if wait_ms > 0 and last <= after and not gap:
                t_wait = _now()
                waited = self._wait(log, after, wait_ms)
                M.WAIT.observe((sub.get('tool'),), _now() - t_wait)
            out.update(self._events_result(block, log, after, args, ret))
            new_cursor = out.pop('_cursor', after)
            if not out.get('events') and waited:
                out['stop_reason'] = 'cancelled' if waited == 'cancelled' else 'wait_elapsed'
                if waited == 'busy':
                    out['retry_after_ms'] = 1000
        first, last = self.store.log_bounds(log)
        out['lag'] = max(0, last - new_cursor)
        out['as_of'] = _now()
        out['cursor'] = cursors.sign(sub=sub['id'], topic=sub['topic'], owner=sub['owner'], seq=new_cursor)
        out['_cursor_seq'] = new_cursor
        health = self.source_health(sub['topic'])
        if health is not None and not health.get('ok'):
            out['source'] = {'ok': False, 'error': health.get('error')}
            if not out.get('events') and mode == 'events':
                out['stop_reason'] = 'source_error'
        if gap and mode == 'events' and not out.get('events'):
            out['stop_reason'] = 'gap'
        M.READS.inc((sub.get('tool'), mode, out.get('stop_reason') or ''))
        if gap:
            M.GAPS.inc((sub.get('tool'), gap.get('reason') or ''))
        return out

    def _limits(self, block: Dict[str, Any], args: Dict[str, Any]) -> Tuple[int, int]:
        r = block.get('read') or {}
        max_events = min(int(args.get('max_events') or r.get('max_events') or 10 ** 9),
                         int(r.get('max_events') or 10 ** 9), settings.get('limits.max_events_per_read'))
        max_bytes = min(int(r.get('max_bytes') or 10 ** 9), settings.get('limits.max_result_bytes'))
        if args.get('max_bytes'):
            max_bytes = min(max_bytes, int(args['max_bytes']))
        return max(1, max_events), max(1024, max_bytes)

    def _filter(self, args: Dict[str, Any]):
        raw = args.get('filter')
        if not raw:
            return None
        from sajha.policy.model import parse_conditions
        try:
            conds = parse_conditions(raw, 'filter')
        except Exception as e:
            raise StreamError(f'invalid filter: {e}')

        def ok(data: Any) -> bool:
            target = data if isinstance(data, dict) else {'value': data}
            return all(c.failure(target, absent_ok=False) is None for c in conds)
        return ok

    @staticmethod
    def _view(data: Any) -> Any:
        """Event data as this reader may see it: across a net with ``redact``, classified fields redacted
        (before filters, digests and projection, so none of them reads a redacted value)."""
        nb = _net_binding.get()
        fn = nb.get('redact') if nb else None
        return fn(data) if fn is not None else data

    @staticmethod
    def _project(data: Any, fields: Any) -> Any:
        if not fields or not isinstance(data, dict):
            return data
        return {f: paths.get(data, f, None) for f in fields}

    def _events_result(self, block, log, after, args, ret) -> Dict[str, Any]:
        max_events, max_bytes = self._limits(block, args)
        keep = self._filter(args)
        fields = args.get('fields')
        out_events: List[Dict[str, Any]] = []
        used = 64
        cursor = after
        stop = 'caught_up'
        scanned = 0
        while True:
            batch = self.store.log_read(log, cursor, min(500, max_events * 4 + 10), max_age=ret['max_age_seconds'])
            if not batch:
                break
            for seq, at, ev in batch:
                scanned += 1
                data = self._view(ev.get('data'))
                if keep is not None and not keep(data):
                    cursor = seq
                    continue
                item = {'seq': seq, 'time': ev.get('time'), 'ingest': ev.get('ingest'), 'id': ev.get('id'),
                        'data': self._project(data, fields)}
                n = _size(item)
                if used + n > max_bytes and out_events:
                    stop = 'max_bytes'
                    break
                if used + n > max_bytes:                  # one event alone is larger than the budget
                    item['data'] = _clip(item['data'], max_bytes // 2)
                    n = _size(item)
                out_events.append(item)
                used += n
                cursor = seq
                if len(out_events) >= max_events:
                    stop = 'max_events'
                    break
            if stop != 'caught_up' or scanned >= _DIGEST_SCAN:
                break
        if stop == 'max_events' and not self.store.log_read(log, cursor, 1):
            stop = 'caught_up'
        out = {'events': out_events, 'stop_reason': stop, '_cursor': cursor, '_served_events': len(out_events)}
        if out_events:
            out['seq_range'] = [out_events[0]['seq'], out_events[-1]['seq']]
        return out

    def _digest_result(self, sub, block, after, args, ret) -> Dict[str, Any]:
        log = K.log(sub['topic'])
        keep = self._filter(args)
        events: List[Dict[str, Any]] = []
        cursor = after
        if args.get('since') == 'retained' or (sub.get('reads') == 0 and args.get('since') != 'cursor'):
            first, _ = self.store.log_bounds(log)
            cursor = (first - 1) if first else after       # the first digest covers what is retained
        start = cursor
        while len(events) < _DIGEST_SCAN:
            batch = self.store.log_read(log, cursor, 1000, max_age=ret['max_age_seconds'])
            if not batch:
                break
            for seq, at, ev in batch:
                cursor = seq
                data = self._view(ev.get('data'))
                if keep is None or keep(data):
                    events.append(dict(ev, seq=seq, data=data))
        more = bool(self.store.log_read(log, cursor, 1))
        fields = (block.get('digest') or {}).get('fields')
        window = args.get('window_seconds')
        out: Dict[str, Any] = {'stop_reason': 'max_events' if more else 'caught_up',
                               '_cursor': max(cursor, after), '_served_events': len(events)}
        if window:
            wins = digests.windows(events, float(window), fields)
            max_bytes = self._limits(block, args)[1]
            while wins and _size(wins) > max_bytes:
                wins = wins[1:]
                out['stop_reason'] = 'max_bytes'
            out['windows'] = wins
        else:
            d = digests.digest(events, fields)
            max_bytes = self._limits(block, args)[1]
            if _size(d) > max_bytes:
                d = _clip(d, max_bytes)
                out['stop_reason'] = 'max_bytes'
            out['digest'] = d
        out['window'] = {'after_seq': start, 'to_seq': cursor if events else start}
        if events:
            out['seq_range'] = [events[0]['seq'], events[-1]['seq']]
        return out

    def _state_result(self, sub, block, args) -> Dict[str, Any]:
        r = block.get('read') or {}
        cap = settings.get('limits.max_state_rows')
        max_rows = args.get('max_rows') or r.get('max_rows') or cap
        max_rows = max(1, min(int(max_rows), cap))
        keep = self._filter(args)
        fields = args.get('fields')
        rows = []
        for _, entry in self.store.scan(K.sv(sub['topic'])):
            if not isinstance(entry, dict):
                continue
            if _net_binding.get() is not None:              # the key too, when its field is redacted
                view = self._view(entry.get('data'))
                entry = dict(entry, data=view, key=paths.get(view, block.get('key_field') or '$', entry.get('key')))
            if keep is not None and not keep(entry.get('data')):
                continue
            rows.append(entry)
        order = args.get('order_by')
        desc = False
        if isinstance(order, str) and order.startswith('-'):
            order, desc = order[1:], True
        if order:
            rows.sort(key=lambda e: (paths.get(e.get('data'), order, None) is None,
                                     _sortable(paths.get(e.get('data'), order, None))), reverse=desc)
        else:
            rows.sort(key=lambda e: e.get('seq') or 0, reverse=True)
        total = len(rows)
        out_rows, used = [], 64
        max_bytes = self._limits(block, args)[1]
        stop = 'caught_up'
        for e in rows[:max_rows]:
            row = {'key': e.get('key'), 'seq': e.get('seq'), 'time': e.get('time'), 'ingest': e.get('ingest'),
                   'data': self._project(e.get('data'), fields)}
            n = _size(row)
            if used + n > max_bytes and out_rows:
                stop = 'max_bytes'
                break
            out_rows.append(row)
            used += n
        if stop == 'caught_up' and total > len(out_rows):
            stop = 'max_rows'
        out = {'rows': out_rows, 'total_keys': total, 'stop_reason': stop}
        seqs = [r['seq'] for r in out_rows if r.get('seq')]
        if seqs:
            out['seq_range'] = [min(seqs), max(seqs)]
        return out

    def _wait(self, log: str, after: int, wait_ms: int) -> str:
        """Hold a read until an event arrives, the wait ends or the call is cancelled."""
        cap = settings.get('long_poll.max_waiting_reads')
        with self._cond:
            if self._waiting >= cap:
                return 'busy'
            self._waiting += 1
        try:
            from sajha.core import mcp_tool_context as ctx
        except Exception:
            ctx = None
        deadline = _now() + wait_ms / 1000.0
        beat = 0
        try:
            while _now() < deadline and not self._stop.is_set():
                if self.store.log_bounds(log)[1] > after:
                    return 'events'
                if ctx is not None and ctx.is_cancelled():
                    return 'cancelled'
                with self._cond:
                    self._cond.wait(min(1.0, max(0.01, deadline - _now())))
                beat += 1
                if ctx is not None and beat % 5 == 0:
                    try:
                        ctx.report_progress(beat, None, 'waiting for stream events')
                    except Exception:
                        pass
            return 'elapsed'
        finally:
            with self._cond:
                self._waiting -= 1

    # ── ticker: sources, leases, reaper ────────────────────────────

    def _tick_loop(self) -> None:
        last_scan = 0.0
        while not self._stop.is_set():
            try:
                now = _now()
                self._renew()
                if now - last_scan >= 5.0:
                    last_scan = now
                    self._reconcile(now)
                    self._reap(now)
            except Exception as e:
                logger.warning(f'streams ticker: {e}')
            self._stop.wait(1.0)

    def _renew(self) -> None:
        with self._lock:
            names = list(self._running)
        for name in names:
            if not self.store.lease_renew(K.src(name), self.worker_id, self._lease_ttl()):
                logger.warning(f'stream source lease for {name} lost; stopping it here')
                self._stop_source(name, release=False)

    def active_topics(self) -> Dict[str, Topic]:
        """Topics that something uses now: an open subscription, an armed watch, or a materialized mark."""
        out: Dict[str, Topic] = {}
        for _, sub in self.store.scan(K.sub()):
            if isinstance(sub, dict) and not sub.get('closed') and sub.get('topic'):
                t = self._topic_record(sub['topic'])
                if t is not None:
                    out[t.name] = t
        for t in self.materialized_topics():
            out.setdefault(t.name, t)
        for fn in list(self.active_hooks):
            try:
                for t in fn():
                    out.setdefault(t.name, t)
            except Exception as e:
                logger.debug(f'stream active hook: {e}')
        return out

    def materialized_topics(self) -> List[Topic]:
        """Topics an administrator marked materialized: their sources run with no reader."""
        if not settings.get('topics.allow_materialize'):
            return []
        out = []
        for base, rec in topics.all_records().items():
            if not rec.get('materialized') or not rec.get('enabled'):
                continue
            tool_name, args = rec.get('tool'), rec.get('args') or {}
            if not tool_name and '/' in base:                 # a broker topic: <connection>/<topic>
                cid, _, broker_topic = base.partition('/')
                tool_name, args = f'{cid}__stream', {'topic': broker_topic}
            tool_name = tool_name or base
            tool = self._tool(tool_name)
            if tool is None:
                continue
            try:
                t = topic_for(tool_name, tool.config.get('stream') or {}, args)
            except StreamError:
                continue
            if t.base == base:
                self._touch_topic(t)
                out.append(t)
        return out

    def _reconcile(self, now: float) -> None:
        active = self.active_topics()
        self._gauges_and_lag(active)
        for name, t in active.items():
            self._last_active[name] = now
            if not topics.enabled(t.base):
                continue
            with self._lock:
                running = name in self._running
            if not running and self.store.lease_holder(K.src(name)) is None:
                try:
                    self.ensure_source(t)
                except Exception as e:
                    logger.warning(f'stream source for {name} not started: {e}')
        linger = settings.get('sources.linger_seconds')
        with self._lock:
            names = list(self._running)
        for name in names:
            t = self._running[name].topic if name in self._running else None
            idle = now - self._last_active.get(name, now)
            if name not in active and idle >= linger:
                self._stop_source(name, release=True)
            elif t is not None and not topics.enabled(t.base):
                self._stop_source(name, release=True)

    def _gauges_and_lag(self, active: Dict[str, Topic]) -> None:
        """Refresh the gauges, and raise ``streams.lag:<topic>`` while a reader's cursor is past 80% of the
        topic's retention behind its head (it is about to miss events and get a gap); clear it when none is."""
        subs = [s for _, s in self.store.scan(K.sub()) if isinstance(s, dict) and not s.get('closed')]
        M.SUBSCRIPTIONS.set((), len(subs))
        M.LIVE_TOPICS.set((), sum(1 for _ in self.store.scan(K.topic(''))))
        with self._lock:
            M.SOURCES_HERE.set((), len(self._running))
            here = {n: r.topic for n, r in self._running.items()}
        lagging: Dict[str, int] = {}
        for s in subs:
            name = s.get('topic')
            if name not in here:                      # the source holder reports its own topics
                continue
            try:
                ret = topics.retention(here[name].base, self.block_of(here[name].tool))
            except StreamError:
                continue
            behind = max(0, self.store.log_bounds(K.log(name))[1] - int(s.get('last_seq') or 0))
            if behind >= 0.8 * ret['max_events']:
                lagging[here[name].base] = max(lagging.get(here[name].base, 0), behind)
        try:
            from sajha import notices
            for base in {t.base for t in here.values()}:
                nid = f'streams.lag:{base}'
                if base in lagging:
                    notices.raise_notice(nid, severity='info', source='streams',
                                         title=f'A reader of {base} is falling behind',
                                         detail=(f'A subscription is {lagging[base]} events behind the head, past 80% of '
                                                 'the topic\'s retention; it will get a gap unless it reads faster or '
                                                 'retention is raised (Streams > Topics).'),
                                         link='/admin/streams/subscriptions', ttl_minutes=0)
                else:
                    notices.clear_notice(nid)
        except Exception as e:
            logger.debug(f'stream lag notice: {e}')

    def _reap(self, now: float) -> None:
        """Close idle or expired subscriptions with an audit record (one worker per period does it)."""
        if not self.store.add('stream:reaper', self.worker_id, ttl=25):
            return
        for _, sub in list(self.store.scan(K.sub())):
            if not isinstance(sub, dict) or sub.get('closed'):
                continue
            idle = now - float(sub.get('last_read') or 0)
            if idle > float(sub.get('idle_seconds') or 900) or now > float(sub.get('expires_max') or 0):
                self._close(sub, 'ttl')

    # ── administration ─────────────────────────────────────────────

    def admin_subscriptions(self) -> List[Dict[str, Any]]:
        out = []
        for _, s in self.store.scan(K.sub()):
            if not isinstance(s, dict):
                continue
            head = self.store.log_bounds(K.log(s.get('topic', '')))[1]
            out.append(dict({k: s.get(k) for k in ('id', 'owner', 'tool', 'topic', 'base', 'mode', 'args_digest',
                                                    'created', 'last_read', 'reads', 'events', 'bytes', 'last_seq',
                                                    'expires_max', 'closed', 'source', 'net')},
                            head=head, behind=max(0, head - int(s.get('last_seq') or 0))))
        return sorted(out, key=lambda s: s.get('created') or 0)

    def admin_close(self, sid: str, reason: str, actor: str) -> bool:
        sub = self.store.get(K.sub(sid)) if isinstance(sid, str) else None
        if not isinstance(sub, dict):
            return False
        self._close(sub, f'closed by an administrator: {reason or "no reason given"}', actor=actor, keep_record=True)
        return True

    def live_topics(self) -> List[Dict[str, Any]]:
        out = []
        for _, rec in self.store.scan(K.topic('')):
            if not isinstance(rec, dict) or 'name' not in rec:
                continue
            first, last = self.store.log_bounds(K.log(rec['name']))
            first_ev = self.store.log_read(K.log(rec['name']), (first or 1) - 1, 1) if first else []
            holder = self.store.lease_holder(K.src(rec['name']))
            out.append(dict(rec, first_seq=first, last_seq=last,
                            size=(last - first + 1) if first else 0,
                            oldest=first_ev[0][1] if first_ev else None,
                            lease_holder=holder, here=rec['name'] in self._running,
                            health=self.source_health(rec['name'])))
        return sorted(out, key=lambda r: r['name'])

    def purge(self, base: str, actor: str) -> int:
        n = 0
        for rec in self.live_topics():
            if rec.get('base') == base:
                self._stop_source(rec['name'], release=True)
                self.store.log_delete(K.log(rec['name']))
                self.store.delete_prefix(K.sv(rec['name']))
                self.store.delete(K.pos(rec['name']))
                self.store.delete(K.topic(rec['name']))
                n += 1
        self._audit('stream.topic.purge', actor, {'base': base, 'topic': base}, 'success', instances=n)
        return n

    # ── audit ──────────────────────────────────────────────────────

    def _audit(self, event: str, actor: Optional[str], sub: Dict[str, Any], outcome: str, **details) -> None:
        try:
            from sajha import audit
            audit.record(event, actor={'user': actor or ''},
                         resource={'type': 'stream', 'name': sub.get('topic') or sub.get('base'),
                                   'id': sub.get('id'), 'tool': sub.get('tool')},
                         outcome=outcome, details=dict({'mode': sub.get('mode'), 'args_digest': sub.get('args_digest')},
                                                       **({'net': sub['net']} if sub.get('net') else {}), **details))
        except Exception as e:
            logger.debug(f'stream audit: {e}')


#: sources whose caller is a model (Ask SAJHA and its planners, the OpenAI-compatible endpoint)
MODEL_SOURCES = ('ask', 'openai_api')
MODEL_MAX_EVENTS = 50
MODEL_MAX_ROWS = 50
MODEL_MAX_WAIT_MS = 5000


def _model_defaults(args: Dict[str, Any]) -> Dict[str, Any]:
    """When a model is the caller, results are sized for its context: at most MODEL_MAX_EVENTS events or
    MODEL_MAX_ROWS rows, bytes within Ask SAJHA's ``ai.ask.max_result_chars``, and waits of at most
    MODEL_MAX_WAIT_MS (a model's run has a time budget; it should arm a watch for anything longer)."""
    if _policy_source() not in MODEL_SOURCES:
        return args
    out = dict(args)
    out['max_events'] = min(int(out.get('max_events') or MODEL_MAX_EVENTS), MODEL_MAX_EVENTS)
    out['max_rows'] = min(int(out.get('max_rows') or MODEL_MAX_ROWS), MODEL_MAX_ROWS)
    if out.get('wait_ms'):
        out['wait_ms'] = min(int(out['wait_ms']), MODEL_MAX_WAIT_MS)
    chars = 4000
    try:
        from sajha.ai.intelligence import get_intelligence
        svc = get_intelligence()
        chars = int(getattr(getattr(svc, 'settings', None), 'max_result_chars', 0) or chars)
    except Exception:
        pass
    out['max_bytes'] = min(int(out.get('max_bytes') or chars), max(1024, chars))
    return out


def _sortable(v: Any):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return (0, v, '')
    return (1, 0, str(v))


def _policy_source() -> str:
    try:
        from sajha.policy.context import source
        return source()
    except Exception:
        return ''


# ── the process's service ───────────────────────────────────────────

_service: Optional[StreamService] = None
_service_lock = threading.Lock()


def get_service(start: bool = True) -> StreamService:
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = StreamService()
                if start:
                    _service.start()
    return _service


def peek_service() -> Optional[StreamService]:
    return _service


def set_service(svc: Optional[StreamService]) -> None:
    global _service
    with _service_lock:
        if _service is not None and _service is not svc:
            try:
                _service.shutdown()
            except Exception:
                pass
        _service = svc
