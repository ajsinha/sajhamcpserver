"""
SAJHA MCP Server — the broker abstraction: drivers, subscriptions, readers and the message envelope.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Design: docs/architecture/Streaming Tools.md §16.4. One :class:`BrokerDriver` per broker kind,
registered with ``register_broker(kind, cls)`` (sajha/streams/brokers/__init__.py). A driver declares
its connection :data:`~BrokerDriver.OPTIONS` (which generate the validation, lint and the Data
Connectors form) and its :class:`Capabilities`, and opens a :class:`BrokerReader` for a
:class:`Subscription`. The generic source (sajha/streams/sources/broker.py) drives any reader:
decode, key, mask, emit, store the position, report health and lag.

SAJHA observes; it does not process. No method here acknowledges, commits or removes a message: a
reader that cannot read without changing the broker does not offer that destination.

**Pull and push.** Readers are pull-based (``poll``). A broker that pushes (a STOMP listener) is
adapted with :class:`QueueReader`, a bounded hand-off queue its listener thread ``offer``\\ s into,
so the source loop stays the same ``tick``.
"""

from __future__ import annotations

import collections
import difflib
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple


class BrokerError(RuntimeError):
    """A broker could not be reached or refused a request; the message names what and, when known, the fix."""
    quiet_failure = True


class ReaderError(BrokerError):
    """A reader failed mid-poll; ``messages`` holds what it read before the failure (still to be emitted)."""

    def __init__(self, message: str, messages: Optional[List['RawMessage']] = None, reconnect: bool = False):
        super().__init__(message)
        self.messages = list(messages or [])
        self.reconnect = reconnect


# ── option declarations ────────────────────────────────────────────────

OPTION_TYPES = ('text', 'integer', 'number', 'boolean', 'choice', 'list', 'object', 'path')


@dataclass(frozen=True)
class Option:
    """One connection option a driver reads. ``secret`` options live under the record's ``secrets`` as
    references (``env:``, ``file:``, ``db:``), never as values. ``group`` places it on the form."""
    name: str
    type: str = 'text'
    default: Any = None
    secret: bool = False
    help: str = ''
    choices: Tuple[str, ...] = ()
    required: bool = False
    group: str = 'connection'          # connection | auth | tls | registry | decoding | reading
    label: str = ''

    def to_dict(self) -> Dict[str, Any]:
        return {'name': self.name, 'type': self.type, 'default': self.default, 'secret': self.secret,
                'help': self.help, 'choices': list(self.choices), 'required': self.required,
                'group': self.group, 'label': self.label or self.name.replace('_', ' ').capitalize()}


@dataclass(frozen=True)
class Profile:
    """An authentication and TLS profile: what it sets, and which options and secrets it needs."""
    name: str
    title: str
    sets: Dict[str, Any] = field(default_factory=dict)
    needs: Tuple[str, ...] = ()            # option names that must be given
    needs_secrets: Tuple[str, ...] = ()    # secret names that must be given
    help: str = ''
    package: str = ''                      # an optional package it imports when used (pip name)

    def to_dict(self) -> Dict[str, Any]:
        return {'name': self.name, 'title': self.title, 'sets': dict(self.sets), 'needs': list(self.needs),
                'needs_secrets': list(self.needs_secrets), 'help': self.help, 'package': self.package}


def did_you_mean(word: str, choices: Sequence[str]) -> str:
    near = difflib.get_close_matches(str(word), list(choices), n=1, cutoff=0.6)
    return f' (did you mean {near[0]!r}?)' if near else ''


def check_options(options: Dict[str, Any], secrets: Dict[str, Any], declared: Sequence[Option],
                  profiles: Sequence[Profile] = (), extra_ok: Sequence[str] = ()) -> List[str]:
    """Problems with a connection's options and secrets against a driver's declaration: unknown names
    refused with the nearest match, types and choices checked, required options and the chosen
    profile's needs present."""
    plain = {o.name: o for o in declared if not o.secret}
    secret = {o.name: o for o in declared if o.secret}
    out: List[str] = []
    for k in options:
        if k in plain or k in extra_ok:
            continue
        hint = did_you_mean(k, list(plain)) or (f' (it is a secret: put a reference under secrets.{k})'
                                                 if k in secret else '')
        out.append(f'options.{k}: not an option of this kind{hint}')
    for k in secrets:
        if k not in secret:
            out.append(f'secrets.{k}: not a secret of this kind{did_you_mean(k, list(secret))}')
    for name, o in plain.items():
        v = options.get(name)
        if v is None or v == '':
            if o.required:
                out.append(f'options.{name}: required' + (f' ({o.help})' if o.help else ''))
            continue
        problem = _check_type(o, v)
        if problem:
            out.append(f'options.{name}: {problem}')
    prof_name = options.get('auth_profile')
    if prof_name:
        prof = next((p for p in profiles if p.name == prof_name), None)
        if prof is None:
            out.append(f'options.auth_profile: unknown profile {prof_name!r}'
                       f'{did_you_mean(str(prof_name), [p.name for p in profiles])}')
        else:
            out += [f'options.{n}: required by the {prof.name} profile' for n in prof.needs if not options.get(n)]
            out += [f'secrets.{n}: required by the {prof.name} profile (a reference)' for n in prof.needs_secrets
                    if not secrets.get(n)]
            for k, v in prof.sets.items():
                if options.get(k) not in (None, '') and str(options[k]) != str(v):
                    out.append(f'options.{k}: the {prof.name} profile sets it to {v}; remove it or change the profile')
    return out


def _check_type(o: Option, v: Any) -> str:
    t = o.type
    if t in ('text', 'path'):
        return '' if isinstance(v, (str, int, float)) and not isinstance(v, bool) else 'expected text'
    if t == 'integer':
        return '' if isinstance(v, int) and not isinstance(v, bool) or (isinstance(v, str) and v.strip().lstrip('-').isdigit()) \
            else 'expected a whole number'
    if t == 'number':
        try:
            float(v)
            return '' if not isinstance(v, bool) else 'expected a number'
        except (TypeError, ValueError):
            return 'expected a number'
    if t == 'boolean':
        return '' if isinstance(v, bool) or str(v).lower() in ('true', 'false') else 'expected true or false'
    if t == 'choice':
        return '' if str(v) in o.choices else f'one of {", ".join(o.choices)}{did_you_mean(str(v), o.choices)}'
    if t == 'list':
        return '' if isinstance(v, (list, str)) else 'expected a list (or a comma list)'
    if t == 'object':
        return '' if isinstance(v, dict) else 'expected an object'
    return ''


def option_value(options: Dict[str, Any], declared: Sequence[Option], name: str) -> Any:
    """An option's value, else its declared default."""
    v = options.get(name)
    if v is None or v == '':
        o = next((x for x in declared if x.name == name), None)
        return o.default if o else None
    return v


def as_bool(v: Any) -> bool:
    return v if isinstance(v, bool) else str(v).strip().lower() in ('1', 'true', 'yes', 'on')


def as_list(v: Any) -> List[str]:
    if v is None or v == '':
        return []
    if isinstance(v, str):
        return [x.strip() for x in v.split(',') if x.strip()]
    return [str(x).strip() for x in v if str(x).strip()]


# ── capabilities, destinations and start positions ────────────────────

@dataclass(frozen=True)
class Capabilities:
    """What a driver can do; it decides what SAJHA offers on that broker (§16.4)."""
    replay: bool = False               # earliest and last:N from a past position
    start_at_time: bool = False        # time:T at the broker
    resume: bool = False               # a stored position survives a restart or lease move
    server_side_filter: bool = False   # a selector pushed to the broker (JMS selectors)
    keys: bool = False                 # messages carry a key of their own
    headers: bool = False
    lag: bool = False                  # per-partition end offsets (Kafka) ...
    depth: bool = False                # ... or a queue depth (ActiveMQ)
    browse: bool = False               # a non-destructive read of a queue
    partitions: bool = False
    push: bool = False                 # the broker pushes (a QueueReader adapts it)
    tombstones: bool = False           # a null value deletes its key (compacted topics)
    destination_types: Tuple[str, ...] = ('topic',)

    def to_dict(self) -> Dict[str, Any]:
        return {k: (list(v) if isinstance(v, tuple) else v) for k, v in self.__dict__.items()}


@dataclass(frozen=True)
class Destination:
    """A destination URI: ``kafka://orders``, ``activemq://topic/prices``, ``activemq://queue/trades``."""
    kind: str
    type: str
    name: str

    @property
    def uri(self) -> str:
        return f'{self.kind}://{self.name}' if self.type == 'topic' and self.kind == 'kafka' \
            else f'{self.kind}://{self.type}/{self.name}'

    def __str__(self) -> str:
        return self.uri


def parse_destination(value: str, kind: str, types: Sequence[str] = ('topic',)) -> Destination:
    """A destination from a URI or a bare name (a bare name is a topic of ``kind``)."""
    s = str(value or '').strip()
    if not s:
        raise ValueError('a destination needs a name')
    m = re.match(r'^([a-z][a-z0-9+.-]*)://(.+)$', s)
    if not m:
        return Destination(kind, types[0] if types else 'topic', s)
    scheme, rest = m.group(1), m.group(2)
    if scheme != kind:
        raise ValueError(f'destination {s}: a {kind} connection reads {kind}:// destinations, not {scheme}://')
    dtype, _, name = rest.partition('/')
    if name and dtype in ('topic', 'queue'):
        if dtype not in types:
            raise ValueError(f'destination {s}: a {kind} connection has no {dtype}s')
        return Destination(kind, dtype, name)
    return Destination(kind, types[0] if types else 'topic', rest)


@dataclass(frozen=True)
class Start:
    """Where a subscription starts when there is no stored position: ``now``, ``earliest``, ``last:N``,
    ``seconds:S`` (that long ago) or ``time:T`` (epoch seconds or ISO 8601)."""
    kind: str = 'last'
    n: int = 0
    at: float = 0.0          # epoch seconds for time and seconds

    @property
    def spec(self) -> str:
        return {'now': 'now', 'earliest': 'earliest'}.get(self.kind) or (
            f'last:{self.n}' if self.kind == 'last' else f'time:{self.at}')


def parse_start(value: Any, now: Optional[float] = None) -> Start:
    s = str(value or '').strip().lower()
    if s in ('now', 'latest', 'head'):
        return Start('now')
    if s in ('earliest', 'beginning'):
        return Start('earliest')
    kind, _, arg = s.partition(':')
    if kind == 'last':
        try:
            n = int(arg)
        except ValueError:
            raise ValueError(f'start {value!r}: last:N with N a whole number')
        if n < 0:
            raise ValueError(f'start {value!r}: N must not be negative')
        return Start('last', n)
    if kind == 'seconds':
        try:
            secs = float(arg)
        except ValueError:
            raise ValueError(f'start {value!r}: seconds:S with S a number')
        return Start('time', at=(now if now is not None else time.time()) - max(0.0, secs))
    if kind == 'time':
        return Start('time', at=_parse_time(str(value).strip()[5:]))
    raise ValueError(f'start {value!r}: one of now, earliest, last:N, seconds:S, time:T')


def _parse_time(arg: str) -> float:
    try:
        return float(arg)
    except ValueError:
        pass
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(arg.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError(f'start time:{arg}: epoch seconds or an ISO 8601 time')
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


@dataclass
class Subscription:
    """What a source asks a driver to read (§16.4)."""
    destination: Destination
    start: Start = field(default_factory=Start)
    position: Dict[str, Any] = field(default_factory=dict)   # a stored position: wins over start
    selector: str = ''                    # a broker-side filter, for drivers with server_side_filter
    partitions: Optional[List[int]] = None
    materialized: bool = False
    options: Dict[str, Any] = field(default_factory=dict)    # per-subscription reading options


@dataclass
class RawMessage:
    """The envelope every broker produces. ``offset`` is a broker offset where there is one; else
    ``message_id`` identifies the message."""
    destination: str
    value: Optional[bytes]
    key: Optional[bytes] = None
    partition: Optional[int] = None
    offset: Optional[int] = None
    message_id: str = ''
    timestamp: Optional[float] = None     # epoch seconds, from the broker
    headers: List[Tuple[str, Optional[bytes]]] = field(default_factory=list)
    content_type: str = ''
    redelivered: bool = False

    @property
    def size(self) -> int:
        return len(self.value or b'') + len(self.key or b'') + sum(len(k) + len(v or b'') for k, v in self.headers)

    @property
    def event_id(self) -> str:
        if self.partition is not None and self.offset is not None:
            return f'{self.partition}:{self.offset}'
        return self.message_id or ''


# ── readers ────────────────────────────────────────────────────────────

READER_STATES = ('new', 'open', 'suspended', 'failed', 'closed')


class BrokerReader:
    """A pull-based reader over one subscription. A subclass implements :meth:`_poll` (and usually
    :meth:`_open`, :meth:`_close`, :meth:`position`, :meth:`seek`); the lifecycle, failure state and
    diagnostics are here (after DishtaYantra's ``DataSubscriber``, without acknowledgement)."""

    def __init__(self, subscription: Optional[Subscription] = None):
        self.subscription = subscription
        self.state = 'new'
        self.failure_reason = ''
        self.opened_at: Optional[float] = None
        self.last_message_at: Optional[float] = None
        self.messages = 0
        self.lag: Optional[Dict[str, int]] = None     # per partition, when the driver can tell

    # lifecycle
    def open(self) -> 'BrokerReader':
        self._open()
        self.state, self.failure_reason, self.opened_at = 'open', '', time.time()
        return self

    def suspend(self) -> None:
        if self.state == 'open':
            self.state = 'suspended'

    def resume(self) -> None:
        if self.state == 'suspended':
            self.state = 'open'

    def close(self) -> None:
        if self.state != 'closed':
            try:
                self._close()
            finally:
                self.state = 'closed'

    def mark_failed(self, reason: Any) -> None:
        self.state, self.failure_reason = 'failed', str(reason)[:500]

    # reading
    def poll(self, max_messages: int, timeout: float) -> List[RawMessage]:
        if self.state == 'new':
            self.open()
        if self.state != 'open':
            return []
        out = self._poll(max_messages, timeout)
        if out:
            self.messages += len(out)
            self.last_message_at = time.time()
        return out

    def position(self) -> Dict[str, Any]:
        """What a later reader needs to resume (JSON); {} when the broker has no position to resume."""
        return {}

    def seek(self, position: Dict[str, Any]) -> None:
        raise BrokerError('this reader cannot seek')

    def health(self) -> Dict[str, Any]:
        out = {'state': self.state, 'failure_reason': self.failure_reason, 'opened_at': self.opened_at,
               'last_message_at': self.last_message_at, 'messages': self.messages}
        if self.lag is not None:
            out['lag'] = dict(self.lag)
        return out

    details = health

    # for subclasses
    def _open(self) -> None:
        pass

    def _poll(self, max_messages: int, timeout: float) -> List[RawMessage]:
        return []

    def _close(self) -> None:
        pass


class QueueReader(BrokerReader):
    """A reader for a broker that pushes: its listener thread calls :meth:`offer`; :meth:`poll` drains
    a bounded queue. When the queue is full the oldest message is dropped and counted, and the next
    poll reports the drop (the source then records a gap), since SAJHA never applies back-pressure by
    holding an acknowledgement. Set the broker's prefetch to bound what arrives."""

    def __init__(self, subscription: Optional[Subscription] = None, capacity: int = 10000):
        super().__init__(subscription)
        self.capacity = max(1, int(capacity))
        self._q: Deque[RawMessage] = collections.deque()
        self._qlock = threading.Condition()
        self.dropped = 0
        self._dropped_reported = 0

    def offer(self, msg: RawMessage) -> None:
        with self._qlock:
            if len(self._q) >= self.capacity:
                self._q.popleft()
                self.dropped += 1
            self._q.append(msg)
            self._qlock.notify()

    def _poll(self, max_messages: int, timeout: float) -> List[RawMessage]:
        with self._qlock:
            if not self._q and timeout > 0:
                self._qlock.wait(timeout)
            out = [self._q.popleft() for _ in range(min(max_messages, len(self._q)))]
        return out

    def take_dropped(self) -> int:
        """Messages dropped since the last call (a gap to report)."""
        n = self.dropped - self._dropped_reported
        self._dropped_reported = self.dropped
        return n

    def health(self) -> Dict[str, Any]:
        out = super().health()
        with self._qlock:
            out.update(queued=len(self._q), capacity=self.capacity, dropped=self.dropped)
        return out


class Reconnecting(BrokerReader):
    """Any reader, reopened after a failure with exponential backoff (1 s doubling to ``max_backoff``).
    The position of the failed reader is carried to the next one, so nothing is skipped or repeated
    that the broker still has. ``factory(position)`` opens a fresh inner reader."""

    def __init__(self, factory: Callable[[Dict[str, Any]], BrokerReader], position: Optional[Dict[str, Any]] = None,
                 max_backoff: float = 60.0, clock: Callable[[], float] = time.time):
        super().__init__(None)
        self.factory = factory
        self.inner: Optional[BrokerReader] = None
        self._position: Dict[str, Any] = dict(position or {})
        self.max_backoff = max_backoff
        self.clock = clock
        self.attempts = 0
        self.retry_at = 0.0
        self.reconnects = 0

    def _ensure(self) -> Optional[BrokerReader]:
        if self.inner is not None:
            return self.inner
        if self.clock() < self.retry_at:
            return None
        try:
            inner = self.factory(dict(self._position))
            if inner.state == 'new':
                inner.open()
        except Exception as e:
            self._backoff(e)
            raise
        self.inner = inner
        if self.attempts:
            self.reconnects += 1
        self.attempts, self.state, self.failure_reason = 0, 'open', ''
        return inner

    def _backoff(self, error: Any) -> None:
        self.attempts += 1
        delay = min(self.max_backoff, 2.0 ** (self.attempts - 1))
        self.retry_at = self.clock() + delay
        self.mark_failed(error)

    def _drop(self) -> None:
        if self.inner is not None:
            try:
                self._position = self.inner.position() or self._position
                self.inner.close()
            except Exception:
                pass
        self.inner = None

    def open(self) -> 'BrokerReader':
        self._ensure()
        return self

    def poll(self, max_messages: int, timeout: float) -> List[RawMessage]:
        inner = self._ensure()
        if inner is None:
            if self.failure_reason:
                raise BrokerError(f'{self.failure_reason} (retrying in {max(0, int(self.retry_at - self.clock()))} s)')
            return []
        try:
            out = inner.poll(max_messages, timeout)
        except ReaderError as e:
            if e.messages:
                self._position = inner.position() or self._position
            if e.reconnect:
                self._drop()
                self._backoff(e)
            raise
        except Exception as e:
            self._drop()
            self._backoff(e)
            raise
        self._position = inner.position() or self._position
        if out:
            self.messages += len(out)
            self.last_message_at = time.time()
        return out

    def position(self) -> Dict[str, Any]:
        if self.inner is not None:
            try:
                return self.inner.position() or dict(self._position)
            except Exception:
                pass
        return dict(self._position)

    def seek(self, position: Dict[str, Any]) -> None:
        self._position = dict(position or {})
        if self.inner is not None:
            self.inner.seek(position)

    def close(self) -> None:
        self._drop()
        self.state = 'closed'

    def health(self) -> Dict[str, Any]:
        out = (self.inner.health() if self.inner is not None else
               {'state': self.state, 'failure_reason': self.failure_reason})
        out.update(attempts=self.attempts, reconnects=self.reconnects,
                   retry_in=max(0.0, round(self.retry_at - self.clock(), 1)) if self.inner is None else 0)
        return out

    @property
    def lag(self) -> Optional[Dict[str, int]]:     # type: ignore[override]
        return getattr(self.inner, 'lag', None) if self.inner is not None else None

    @lag.setter
    def lag(self, value: Any) -> None:
        pass


# ── drivers ────────────────────────────────────────────────────────────

class BrokerDriver:
    """One broker kind. Subclasses set the class attributes and implement the four operations; the
    driver module is the only place the broker's client library is imported (lazily, in
    :meth:`client`)."""

    #: the connection kind and destination URI scheme
    kind: str = ''
    #: display name
    title: str = ''
    #: (module, pip name) of the client library, imported only when used
    PACKAGE: Tuple[str, str] = ('', '')
    #: the connection options it reads (generates validation, lint and the form)
    OPTIONS: Tuple[Option, ...] = ()
    #: authentication and TLS profiles (``options.auth_profile``)
    PROFILES: Tuple[Profile, ...] = ()
    CAPABILITIES: Capabilities = Capabilities()
    #: which options the Data Connectors form's shared Host, User and Password fields fill
    SHARED_FIELDS: Dict[str, str] = {'servers': 'servers', 'servers_label': 'Servers', 'user': 'user',
                                     'user_label': 'User', 'password': 'password', 'example': 'broker1:port'}

    # -- declarations -------------------------------------------------------

    @classmethod
    def form(cls) -> Dict[str, Any]:
        """What the Data Connectors form shows for this kind."""
        return {'kind': cls.kind, 'title': cls.title, 'options': [o.to_dict() for o in cls.OPTIONS],
                'profiles': [p.to_dict() for p in cls.PROFILES], 'capabilities': cls.CAPABILITIES.to_dict(),
                'shared': dict(cls.SHARED_FIELDS)}

    @classmethod
    def validate(cls, options: Dict[str, Any], secrets: Dict[str, Any]) -> List[str]:
        """Problems with a connection's options and secrets ([] when fine)."""
        return check_options(options, secrets, cls.OPTIONS, cls.PROFILES)

    @classmethod
    def option(cls, conn: Any, name: str) -> Any:
        return option_value(conn.options, cls.OPTIONS, name)

    # -- operations ------------------------------------------------------------

    def test(self, conn: Any) -> Dict[str, Any]:
        raise NotImplementedError

    def list_destinations(self, conn: Any, pattern: Optional[str] = None) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def describe_destination(self, conn: Any, dest: Destination) -> Dict[str, Any]:
        raise NotImplementedError

    def open(self, conn: Any, subscription: Subscription) -> BrokerReader:
        raise NotImplementedError

    def destination(self, value: str) -> Destination:
        return parse_destination(value, self.kind, self.CAPABILITIES.destination_types)

    def allowlist_name(self, dest: Destination) -> str:
        """The name the connection's allowlist (``allow.topics``) and per-topic options match: the bare
        name for a broker with one destination type, ``<type>/<name>`` for one with several (ActiveMQ)."""
        return dest.name

    @staticmethod
    def check_selector(selector: str) -> Tuple[str, List[str]]:
        """(canonical selector, problems) for a driver with ``server_side_filter``."""
        return '', ['this broker kind has no selectors']
