# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
Names, resolution, forwarded calls and waterfall fallback (protocol §5.3, §15, §16, §17;
design §8.2, §8.4, §9, §9.1, §14, §15).

* :class:`Router` spans every net of a participant, in configured order. It resolves a **qualified
  name** (``<net>__<prefix>__<tool part>``: exactly that host, never elsewhere) and a **plain name**
  (the local tool; else the tool's preference list ``sajhanet.preferences``; else the nets in order,
  each ordered by the routing strategy), keeps the reason for every place and for every host that
  is not eligible (``suspect``, ``blocked``, ``quarantined``, ``import rule``, ``other contract``,
  ``held``, ``invalid``), and forwards ``tools/call`` to the chosen host as a signed MCP request with
  the hop headers and the identity headers of the :class:`~sajha.net.plugins.IdentityResolver`.
  A call by plain name falls back to the next eligible host, at most ``max_fallbacks`` times, only
  after an availability failure that was certainly not executed, or, after one that may have been,
  for read-only or idempotent non-destructive tools (§15.8). Each peer has its own breaker, rate
  limit and timeout (design §15).
* :class:`HostServer` serves signed requests to the MCP endpoint (§15.4): verification, version,
  blocks, hops, identity, the remote user's block, the tool's block, export rules (and the one name,
  one contract quarantine), then the host's own access, policy and execution through a callback, and
  a signed answer. Every refusal before execution carries ``executed: false``.

Rule names asked of the :class:`~sajha.net.plugins.RuleEvaluator` (stream D implements them; the
shipped ``allow_all`` allows everything): ``import`` (net, host, tool, user), ``block_peer`` (net, peer,
direction), ``service_call`` (net, peer), ``block_user`` (net, peer, user), ``block_tool`` (net, peer,
tool), ``export`` (net, peer, tool, user), ``residency_offer`` (net, host, tool, user, definition: may the
tool be offered at all), ``residency_arguments`` and ``residency_result`` (net, host, tool, user, and the
arguments or result; a decision's ``value`` replaces them, redacted), ``reexport`` (net, peer, tool, user,
origin, source: may this caller use a tool this participant re-exports, §16). A decision's ``reason``
becomes the refusal reason when it is a protocol reason.

Re-export (§16): a call to a candidate whose catalog entry names an ``origin`` tells the identity resolver
(``user['_origin']``), which then sends a user assertion with ``aud`` = origin; an intermediary relays the
caller's assertion unchanged (``relay`` on :meth:`Router.call`) and never a raw key. Hop count and visited
list continue, and the home refuses a chain that would revisit the origin (``loop``).

Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""

from __future__ import annotations

import collections
import contextvars
import copy
import inspect
import json
import logging
import queue
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from sajha.net import EXTENSION_ID, crypto, httpsig, names, sfv, sse
from sajha.net.catalog import CatalogBook, is_safe_to_repeat
from sajha.net.errors import (NetError, STREAM_REASONS, RPC_AUTHORIZATION, RPC_BLOCKED, RPC_HOP, RPC_IDENTITY, RPC_IMPORT,
                              RPC_PEER, RPC_RESIDENCY, RPC_UNAVAILABLE, RPC_VERSION)
from sajha.net.plugins import (AllowAll, HostOption, IdentityResolver, LocalFirst, NoIdentity, PeerResponse,
                               PeerUnreachable, RoutingStrategy, RuleEvaluator)

logger = logging.getLogger(__name__)

MODERN = '2026-07-28'
LEGACY = '2025-11-25'
RPC_UNSUPPORTED_ERA = -32022          # MCP 2026-07-28: the request's protocol version is not served
SESSION_KEY = 'mcpsess:'              # node.kv key of a 2025-11-25 session bound to (net, participant), §6.4
MAX_HOPS_CAP = 8
MAX_CHAIN_CAP = 32                 # hops plus nesting depth, end to end (§16)
MAX_MCP_BODY = 8 * 1024 * 1024
AVAILABILITY = ('unreachable', 'circuit_open', 'unavailable', 'rate_limited', 'draining', 'overloaded', 'no_host')
RETRYABLE = ('timeout', 'unreachable', 'rate_limited', 'draining', 'overloaded', 'stream_idle')

#: reason -> JSON-RPC code (§17.1); contract_conflict is -32011 at a host and -32018 at a home
CODES: Dict[str, int] = {}
for _c, _rs in ((RPC_AUTHORIZATION, ('export', 'access', 'policy', 'approval_required', 'remote_admin')),
                (RPC_RESIDENCY, ('residency_arguments', 'residency_result')),
                (RPC_IDENTITY, ('key_unknown', 'key_disabled', 'key_expired', 'key_revoked', 'key_not_from_home',
                                'no_account', 'assertion_invalid', 'token_invalid', 'https_required', 'anonymous',
                                'ambiguous_credentials')),
                (RPC_BLOCKED, ('instance', 'inbound', 'outbound', 'tool', 'user')),
                (RPC_HOP, ('hop_limit', 'loop', 'hop_inconsistent', 'chain_limit')),
                (RPC_VERSION, ('unsupported_version',)),
                (RPC_IMPORT, ('import',)),
                (RPC_UNAVAILABLE, ('draining', 'overloaded', 'rate_limited', 'unreachable', 'timeout', 'circuit_open',
                                   'unavailable', 'response_invalid', 'no_host', 'cancelled') + STREAM_REASONS)):
    for _r in _rs:
        CODES[_r] = _c
RPC_INVALID_PARAMS = -32602
CODES['state_invalid'] = RPC_INVALID_PARAMS      # §15.6: as MCP refuses a requestState that does not match
CODES['session_invalid'] = RPC_PEER              # §6.4: a 2025-11-25 session of another participant (or none)
#: §15.11: a forwarded call of a shared stream tool names a subscription (or watch) the host does not hold for this
#: net, sending participant and user, one that has ended, or one held for another handle or tool
STREAM_SUB_REASONS = ('stream_unknown', 'stream_closed', 'stream_misaddressed')
for _r in STREAM_SUB_REASONS:
    CODES[_r] = RPC_INVALID_PARAMS

SAFE_WORDS = {
    'export': 'the tool is not offered to you there', 'access': 'you do not have access to the tool there',
    'policy': 'a policy rule refused the call', 'approval_required': 'the call needs a person\'s approval first',
    'contract_conflict': 'the tool is quarantined because its hosts disagree on its contract',
    'import': 'this server does not import the tool for you', 'no_account': 'you have no account there',
    'hop_limit': 'the call passed through too many servers', 'loop': 'the call would loop between servers',
    'chain_limit': 'the call chain is too long (servers passed plus tools nested in one another)',
    'unreachable': 'the server could not be reached', 'timeout': 'the server did not answer in time',
    'circuit_open': 'the server is failing and calls to it are paused', 'unavailable': 'the server is unavailable',
    'no_host': 'no server offering the tool is available', 'rate_limited': 'too many calls; try again shortly',
    'draining': 'the server is shutting down', 'overloaded': 'the server is overloaded',
    'response_invalid': 'the server\'s answer could not be verified', 'anonymous': 'the call needs a signed-in user',
    'https_required': 'your key may travel only over HTTPS',
    'assertion_invalid': 'the identity assertion for you was not accepted there',
    'token_invalid': 'the token for you was not accepted there',
    'residency_arguments': 'the arguments carry data that may not go to that server (data residency); '
                           'use a tool on a server where the data may go',
    'residency_result': 'the result carries data that may not come to this server (data residency)',
    'event_invalid': 'an event of the server\'s streamed answer could not be verified',
    'event_order': 'the events of the server\'s streamed answer arrived out of order',
    'stream_truncated': 'the server\'s streamed answer ended before its result',
    'stream_limit': 'the server\'s streamed answer exceeded the stream limits',
    'stream_idle': 'the server\'s streamed answer went silent',
    'cancelled': 'the call was cancelled',
    'state_invalid': 'the answer to the server\'s input request does not belong to this call or this user',
    'stream_unknown': 'the stream is not open there (it may have expired); open it again',
    'stream_closed': 'the stream was closed there; open it again',
    'stream_misaddressed': 'the call does not belong to that stream',
    'unsupported_version': 'the server does not serve this call on that protocol version',
}

PROGRESS = 'notifications/progress'
LOG = 'notifications/message'
LOG_LEVEL_KEY = 'io.modelcontextprotocol/logLevel'
TASKS_EXTENSION = 'io.modelcontextprotocol/tasks'
CLIENT_CAPS_KEY = 'io.modelcontextprotocol/clientCapabilities'
TASK_METHODS = ('tasks/get', 'tasks/update', 'tasks/cancel')


def wants_task(pmeta: Any, nmeta: Any) -> bool:
    """A task-augmented forwarded call (§15.6): the signed body's ``_meta["io.sajha/net"].task`` is 1 and the
    home declares the MCP tasks extension in its client capabilities."""
    if not isinstance(pmeta, dict) or not isinstance(nmeta, dict):
        return False
    if nmeta.get('task') != 1 or isinstance(nmeta.get('task'), bool):
        return False
    caps = pmeta.get(CLIENT_CAPS_KEY)
    ext = caps.get('extensions') if isinstance(caps, dict) else None
    return isinstance(ext, dict) and TASKS_EXTENSION in ext


class HostTasks:
    """Where a host keeps the tasks of task-augmented forwarded calls (§15.6); SAJHA's is
    ``sajha.net.integration.tasks.NetHostTasks``. ``owner`` is :func:`mrtr_user` of the creating request."""

    def create(self, owner: str, ctx: 'CallContext', arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Start the task (it runs :meth:`HostServer.run_task`); the Task fields (``taskId``, ``status``, ...).
        ``OverflowError`` when no task can be taken now."""
        raise NotImplementedError

    def get(self, owner: str, task_id: str) -> Dict[str, Any]:
        """The DetailedTask; ``LookupError`` for a task of another owner or none."""
        raise NotImplementedError

    def update(self, owner: str, task_id: str, responses: Dict[str, Any]) -> None:
        raise NotImplementedError

    def cancel(self, owner: str, task_id: str) -> None:
        raise NotImplementedError


@dataclass
class StreamSettings:
    """``sajhanet.streaming.*`` (protocol §15.10, §18): streamed forwarded calls and their limits."""
    enabled: bool = True
    max_events: int = 1000                  # per stream, the final message excluded
    max_event_bytes: int = 64 * 1024        # one event (a notification)
    max_stream_bytes: int = 8 * 1024 * 1024
    idle_timeout_seconds: float = 30.0      # home: no event or heartbeat for this long ends the stream
    heartbeat_seconds: float = 10.0         # host: a comment this often while nothing else is sent
    progress_min_interval_ms: int = 100     # host: progress coalesced to one event per interval (the last kept)


def _takes_stream(connector) -> bool:
    """True when the connector's ``send`` accepts ``stream`` (third-party connectors may predate it)."""
    try:
        ps = inspect.signature(connector.send).parameters
    except (TypeError, ValueError):
        return False
    return 'stream' in ps or any(p.kind == p.VAR_KEYWORD for p in ps.values())


def _close(r: PeerResponse) -> None:
    if r.close is not None:
        try:
            r.close()
        except Exception as e:
            logger.debug(f'SAJHA Net: closing a stream: {e}')


class HostRefusal(Exception):
    """A refusal by the host's own checks (access, policy, approvals, residency) from the execute callback."""

    def __init__(self, reason: str, message: str = '', executed: bool = False, code: Optional[int] = None,
                 **extra: Any):
        super().__init__(message or reason)
        self.reason = reason
        self.message = message or SAFE_WORDS.get(reason, reason)
        self.executed = executed
        self.code = code or CODES.get(reason, RPC_AUTHORIZATION)
        self.extra = extra                 # more members of data["io.sajha/net"] (a relayed refusal: ``refused_by``)


def refusal(code: int, reason: str, side: str, net: str, instance: str, tool: str = '', trace_id: str = '',
            executed: Optional[bool] = False, message: str = '', **extra) -> Dict[str, Any]:
    """A JSON-RPC ``error`` object for a net refusal (§17.1)."""
    data: Dict[str, Any] = {'reason': reason, 'side': side, 'net': net, 'instance': instance}
    if tool:
        data['tool'] = tool
    if trace_id:
        data['trace_id'] = trace_id
    if executed is not None:
        data['executed'] = bool(executed)
    data['retryable'] = reason in RETRYABLE
    for k, v in extra.items():
        if v is not None:
            data[k] = v
    return {'code': code, 'message': message or f'Refused by {instance}: {SAFE_WORDS.get(reason, reason)}',
            'data': {EXTENSION_ID: data}}


def _decide(rules: RuleEvaluator, rule: str, subject: Dict[str, Any]):
    """The rule evaluator's whole decision (residency may carry a redacted ``value``); refuse on error."""
    try:
        return rules.decide(rule, subject)
    except Exception as e:
        logger.warning(f'SAJHA Net rule {rule}: {e}')
        from sajha.net.plugins import Decision
        return Decision(False, rule)


def new_traceparent(trace_id: Optional[str] = None) -> str:
    return f'00-{trace_id or secrets.token_hex(16)}-{secrets.token_hex(8)}-01'


def trace_of(traceparent: Optional[str]) -> Optional[str]:
    parts = (traceparent or '').split('-')
    if len(parts) == 4 and len(parts[1]) == 32 and all(c in '0123456789abcdef' for c in parts[1]):
        return parts[1]
    return None


# ── per-peer isolation (design §15) ────────────────────────────────

class PeerBreaker:
    """Closed → open after ``threshold`` consecutive availability failures; half-open after ``reset``."""

    def __init__(self, threshold: int = 5, reset_seconds: float = 30.0, clock: Callable[[], float] = time.time):
        self.threshold, self.reset, self.clock = threshold, reset_seconds, clock
        self.failures = 0
        self.opened_at: Optional[float] = None
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return 'closed'
        return 'half_open' if self.clock() - self.opened_at >= self.reset else 'open'

    def allow(self) -> bool:
        return self.state != 'open'

    def success(self) -> None:
        with self._lock:
            self.failures, self.opened_at = 0, None

    def failure(self) -> None:
        with self._lock:
            self.failures += 1
            if self.failures >= self.threshold or self.opened_at is not None:
                self.opened_at = self.clock()


class PeerWindow:
    """A per-peer calls-per-minute window (sliding)."""

    def __init__(self, per_minute: int, clock: Callable[[], float] = time.time):
        self.per_minute, self.clock = per_minute, clock
        self.calls: List[float] = []
        self._lock = threading.Lock()

    def take(self) -> bool:
        if self.per_minute <= 0:
            return True
        with self._lock:
            now = self.clock()
            self.calls = [t for t in self.calls if now - t < 60]
            if len(self.calls) >= self.per_minute:
                return False
            self.calls.append(now)
            return True


class SharedPeerBreaker(PeerBreaker):
    """A :class:`PeerBreaker` whose state lives in a shared key-value store (the state store, so every worker of
    the instance sees one breaker per peer). A closed breaker costs one read per call and no write."""

    def __init__(self, kv, key: str, threshold: int = 5, reset_seconds: float = 30.0,
                 clock: Callable[[], float] = time.time):
        self.kv, self.key = kv, key
        self.threshold, self.reset, self.clock = threshold, reset_seconds, clock
        self._lock = threading.Lock()

    def _held(self) -> Dict[str, Any]:
        try:
            v = self.kv.get(self.key)
        except Exception as e:                   # the state store is down: behave as a closed breaker
            logger.debug(f'SAJHA Net shared breaker {self.key}: {e}')
            return {}
        return v if isinstance(v, dict) else {}

    @property
    def failures(self) -> int:
        return int(self._held().get('failures') or 0)

    @property
    def opened_at(self) -> Optional[float]:
        v = self._held().get('opened_at')
        return float(v) if isinstance(v, (int, float)) else None

    def success(self) -> None:
        if self._held():
            try:
                self.kv.delete(self.key)
            except Exception as e:
                logger.debug(f'SAJHA Net shared breaker {self.key}: {e}')

    def failure(self) -> None:
        def fn(cur):
            cur = dict(cur or {})
            cur['failures'] = int(cur.get('failures') or 0) + 1
            if cur['failures'] >= self.threshold or cur.get('opened_at') is not None:
                cur['opened_at'] = self.clock()
            return cur
        try:
            self.kv.update(self.key, fn, ttl=max(60.0, self.reset * 10))
        except Exception as e:
            logger.debug(f'SAJHA Net shared breaker {self.key}: {e}')


class SharedPeerWindow(PeerWindow):
    """A per-peer calls-per-minute limit counted in a shared key-value store, per calendar minute (every worker of
    the instance shares it). If the store cannot be reached the call is allowed."""

    def __init__(self, kv, key: str, per_minute: int, clock: Callable[[], float] = time.time):
        super().__init__(per_minute, clock)
        self.kv, self.key = kv, key

    def take(self) -> bool:
        if self.per_minute <= 0:
            return True
        k = f'{self.key}:{int(self.clock() // 60)}'
        try:
            n = self.kv.update(k, lambda cur: int(cur or 0) + 1, ttl=120)
        except Exception as e:
            logger.debug(f'SAJHA Net shared rate limit {self.key}: {e}')
            return True
        return int(n or 0) <= self.per_minute


@dataclass
class PeerSettings:
    timeout_seconds: float = 30.0
    breaker_threshold: int = 5
    breaker_reset_seconds: float = 30.0
    calls_per_minute: int = 600
    shared: bool = False               # breakers and rate limits in the state store, across workers (design §15)


class CallPaths:
    """Observed call paths of one participant, per process (the topology view's ``calls`` edges):
    ``(net, from, to) -> {calls, tools}``. Kept per process on purpose, like metrics."""

    MAX_EDGES = 2000

    def __init__(self):
        self._edges: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def add(self, net: str, frm: str, to: str, tool: str) -> None:
        if not frm or not to or frm == to:
            return
        with self._lock:
            e = self._edges.get((net, frm, to))
            if e is None:
                if len(self._edges) >= self.MAX_EDGES:
                    return
                e = self._edges[(net, frm, to)] = {'calls': 0, 'tools': set()}
            e['calls'] += 1
            if len(e['tools']) < 200:
                e['tools'].add(tool)

    def add_chain(self, net: str, visited: List[str], me: str, tool: str) -> None:
        """Every step of a chain that reached ``me`` in ``net`` (steps through other nets are left out)."""
        steps = [str(v) for v in visited or []] + [f'{net}/{me}']
        for a, b in zip(steps, steps[1:]):
            na, _, ia = a.partition('/')
            nb, _, ib = b.partition('/')
            if na == net and nb == net:
                self.add(net, ia, ib, tool)

    def edges(self, net: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            return [{'net': n, 'from': f, 'to': t, 'calls': e['calls'], 'tools': sorted(e['tools'])}
                    for (n, f, t), e in sorted(self._edges.items()) if net is None or n == net]


def origin_of(row: Optional[Dict[str, Any]]) -> str:
    """The participant that really hosts a re-exported tool (its catalog entry's ``origin``), else ''."""
    return str((((row or {}).get('entry') or {}).get('meta') or {}).get('origin') or '')


# ── resolution ──────────────────────────────────────────────────────

@dataclass
class Candidate:
    """One host offering a tool (a row of the host and tool table)."""
    net: str
    host: str
    host_tool: str
    qualified_name: str
    part: str
    contract_hash: str
    state: str
    book: Any = None
    row: Dict[str, Any] = field(default_factory=dict)
    place: int = 0
    reason: str = ''
    eligible: bool = True
    why_not: str = ''

    @property
    def annotations(self) -> Dict[str, Any]:
        return dict((self.row.get('entry') or {}).get('annotations') or {})

    def public(self) -> Dict[str, Any]:
        out = {'net': self.net, 'host': self.host, 'qualified_name': self.qualified_name, 'state': self.state,
               'contract_hash': self.contract_hash}
        if self.eligible:
            out['place'] = self.place
            out['reason'] = self.reason
        else:
            out['not_eligible'] = self.why_not
        return out


@dataclass
class Resolution:
    name: str
    kind: str                                     # local | qualified | plain | unknown
    candidates: List[Candidate] = field(default_factory=list)
    skipped: List[Candidate] = field(default_factory=list)
    error: Optional[Tuple[int, str, str]] = None   # (code, reason, message)
    conflict: Optional[Dict[str, Any]] = None
    local: bool = False

    def public(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {'name': self.name, 'kind': self.kind,
                               'order': [c.public() for c in self.candidates],
                               'skipped': [c.public() for c in self.skipped]}
        if self.local:
            out['order'].insert(0, {'place': 1, 'reason': 'local'})
        if self.error:
            out['error'] = {'code': self.error[0], 'reason': self.error[1], 'message': self.error[2]}
        return out


class Router:
    """Every net of this participant, in configured order (see the module docstring)."""

    def __init__(self, books: List[CatalogBook], *, local_tools: Callable[[], List[str]] = lambda: [],
                 preferences: Optional[Dict[str, List[str]]] = None, routing: Optional[RoutingStrategy] = None,
                 bare_aliases: str = 'on', max_fallbacks: int = 3, default_timeout: float = 30.0,
                 identity: Optional[IdentityResolver] = None, rules: Optional[RuleEvaluator] = None,
                 peer: Optional[PeerSettings] = None, clock: Callable[[], float] = time.time,
                 audit: Optional[Callable[[str, Dict[str, Any]], None]] = None,
                 screen_result: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
                 max_hops: int = 1, max_chain: int = 8, streaming: Optional[StreamSettings] = None,
                 tasks: bool = True):
        self.books = list(books)
        self.streaming = streaming or StreamSettings()
        self.tasks = bool(tasks)              # forward task-augmented calls to hosts that list ``tasks`` (§15.6)
        self.local_tools = local_tools
        self.preferences = {str(k): [str(x) for x in (v or [])] for k, v in (preferences or {}).items()}
        self.routing = routing or LocalFirst()
        self.bare_aliases = str(bare_aliases).lower() if str(bare_aliases).lower() in ('on', 'preferences_only', 'off') \
            else ('on' if bare_aliases in (True, 'true', 'yes') else 'off')
        self.max_fallbacks = max(0, int(max_fallbacks))
        self.default_timeout = float(default_timeout)
        self.identity = identity or NoIdentity()
        self.rules = rules or AllowAll()
        self.peer = peer or PeerSettings()
        self.clock = clock
        self.audit = audit
        self.screen_result = screen_result
        self.max_hops = max(1, min(MAX_HOPS_CAP, int(max_hops)))
        self.max_chain = max(1, min(MAX_CHAIN_CAP, int(max_chain)))
        self._breakers: Dict[Tuple[str, str], PeerBreaker] = {}
        self._windows: Dict[Tuple[str, str], PeerWindow] = {}
        self._legacy_hosts: set = set()                   # (net, host) that do not serve 2026-07-28 (§6.4)
        self._sessions: Dict[Tuple[str, str], str] = {}   # (net, host) -> this home's 2025-11-25 session there
        self._latency: Dict[Tuple[str, str], List[float]] = {}
        self.counters: Dict[Tuple[str, ...], int] = {}
        self.paths = CallPaths()
        self._lock = threading.Lock()
        self._ids = 0

    # ── helpers ────────────────────────────────────────────────────

    def book(self, net: str) -> Optional[CatalogBook]:
        return next((b for b in self.books if b.net == net), None)

    def count(self, *key: str) -> None:
        with self._lock:
            self.counters[key] = self.counters.get(key, 0) + 1

    def _shared_kv(self, net: str):
        b = self.book(net) if self.peer.shared else None
        return getattr(b.node, 'kv', None) if b is not None else None

    def breaker(self, net: str, host: str) -> PeerBreaker:
        k = (net, host)
        with self._lock:
            if k not in self._breakers:
                kv = self._shared_kv(net)
                self._breakers[k] = SharedPeerBreaker(kv, f'brk:{host}', self.peer.breaker_threshold,
                                                      self.peer.breaker_reset_seconds, self.clock) if kv is not None \
                    else PeerBreaker(self.peer.breaker_threshold, self.peer.breaker_reset_seconds, self.clock)
            return self._breakers[k]

    def window(self, net: str, host: str) -> PeerWindow:
        k = (net, host)
        with self._lock:
            if k not in self._windows:
                kv = self._shared_kv(net)
                self._windows[k] = SharedPeerWindow(kv, f'rlout:{host}', self.peer.calls_per_minute, self.clock) \
                    if kv is not None else PeerWindow(self.peer.calls_per_minute, self.clock)
            return self._windows[k]

    def latency_p50(self, net: str, host: str) -> Optional[float]:
        xs = sorted(self._latency.get((net, host)) or [])
        return xs[len(xs) // 2] if xs else None

    def _observe_latency(self, net: str, host: str, ms: float) -> None:
        with self._lock:
            xs = self._latency.setdefault((net, host), [])
            xs.append(ms)
            del xs[:-100]

    def _allowed(self, rule: str, subject: Dict[str, Any]) -> Tuple[bool, str]:
        try:
            d = self.rules.decide(rule, subject)
            return bool(d.allow), d.reason or rule
        except Exception as e:
            logger.warning(f'SAJHA Net rule {rule}: {e}')
            return False, rule

    # ── the host and tool table ────────────────────────────────────

    def rows(self) -> List[Dict[str, Any]]:
        out = []
        for b in self.books:
            out.extend(b.rows())
        return out

    def _candidates(self, part: str) -> List[Candidate]:
        out = []
        for b in self.books:
            for r in b.rows():
                if r['part'] == part:
                    out.append(Candidate(net=b.net, host=r['host_instance'], host_tool=r['host_tool'],
                                         qualified_name=r['qualified_name'], part=part,
                                         contract_hash=r['contract_hash'], state=r['state'], book=b, row=r))
        return out

    def local_quarantine(self, name: str) -> Optional[Dict[str, Any]]:
        """The conflict report when local tool ``name`` is exported into a net where its name is quarantined."""
        for b in self.books:
            pub = b.published_name(name) if hasattr(b, 'published_name') else name   # §5.5
            if not pub:
                continue
            q = b.quarantined().get(names.tool_part(pub))
            if q and any(t['name'] == pub for t in b.exports(None)):
                return q
        return None

    def aliases(self) -> Dict[str, List[str]]:
        """Plain names offered for remote tools -> qualified names in resolution order (design §8.2)."""
        if self.bare_aliases == 'off':
            return {}
        local = set(self.local_tools() or [])
        parts = sorted({r['part'] for r in self.rows()})
        out = {}
        for part in parts:
            if part in local:
                continue
            if self.bare_aliases == 'preferences_only' and part not in self.preferences:
                continue
            res = self.resolve(part)
            if res.candidates:
                out[part] = [c.qualified_name for c in res.candidates]
        return out

    def resolve(self, name: str, user: Optional[Dict[str, Any]] = None) -> Resolution:
        q = names.split_qualified(name)
        if q is not None and self.book(q[0]) is not None:
            return self._resolve_qualified(name, q, user)
        return self._resolve_plain(name, user)

    def _ineligible(self, c: Candidate, user) -> str:
        if c.state == 'unavailable':
            return 'suspect'
        if c.state != 'active':
            return {'quarantined': 'quarantined', 'blocked': 'blocked', 'held': 'held', 'hidden': 'pinned trust',
                    'invalid': 'invalid'}.get(c.state, c.state)
        ok, _ = self._allowed('import', {'net': c.net, 'host': c.host, 'tool': c.host_tool, 'user': user})
        if not ok:
            return 'import rule'
        ok, _ = self._allowed('residency_offer', {'net': c.net, 'host': c.host, 'tool': c.host_tool, 'user': user,
                                                  'qualified_name': c.qualified_name,
                                                  'entry': c.row.get('entry')})
        if not ok:
            return 'residency rule'                      # the data every call sends may not go there (§13)
        return ''

    def _resolve_qualified(self, name: str, q: Tuple[str, str, str], user) -> Resolution:
        net, prefix, part = q
        res = Resolution(name=name, kind='qualified')
        for c in self._candidates(part):
            if c.net != net:
                continue
            try:
                if names.safe_prefix(c.host) != prefix:
                    continue
            except names.NameError_:
                continue
            why = self._ineligible(c, user)
            if why == 'quarantined':
                res.conflict = c.book.quarantined().get(part)
                res.error = (RPC_IMPORT, 'contract_conflict', f'{part} is quarantined in {net}: its hosts disagree '
                                                              f'on its contract')
            elif why == 'suspect':
                res.error = (RPC_UNAVAILABLE, 'unavailable', f'{c.host} is unavailable')
            elif why == 'residency rule':
                res.error = (RPC_RESIDENCY, 'residency_arguments', f'{name}: the data it needs may not go to {c.host}')
            elif why in ('import rule', 'blocked', 'pinned trust', 'held', 'invalid'):
                res.error = (RPC_IMPORT, 'import', f'{name} is not available to you on this server')
            if why:
                c.eligible, c.why_not = False, why
                res.skipped.append(c)
            else:
                c.place, c.reason = 1, 'qualified name'
                res.candidates.append(c)
            return res
        res.kind = 'unknown'
        return res

    def _resolve_plain(self, name: str, user) -> Resolution:
        part = names.tool_part(name)
        res = Resolution(name=name, kind='plain')
        if name in set(self.local_tools() or []):
            res.kind, res.local = 'local', True
            lq = self.local_quarantine(name)
            if lq:
                res.conflict = lq
                res.error = (RPC_IMPORT, 'contract_conflict', f'{name} is quarantined: its hosts disagree on its '
                                                              f'contract')
            return res
        if self.bare_aliases == 'off' or (self.bare_aliases == 'preferences_only' and part not in self.preferences):
            res.kind = 'unknown'
            return res
        all_c = self._candidates(part)
        if not all_c:
            res.kind = 'unknown'
            return res
        ordered: List[Tuple[Candidate, str]] = []
        seen = set()

        def add(c: Candidate, reason: str):
            k = (c.net, c.host)
            if k not in seen:
                seen.add(k)
                ordered.append((c, reason))
        by_net: Dict[str, List[Candidate]] = {}
        for c in all_c:
            by_net.setdefault(c.net, []).append(c)

        def strategy(net: str, cs: List[Candidate]) -> List[Candidate]:
            opts = [HostOption(instance=c.host, latency_ms=self.latency_p50(net, c.host)) for c in cs]
            order = [o.instance for o in self.routing.order(part, opts)]
            return sorted(cs, key=lambda c: order.index(c.host) if c.host in order else len(order))
        for i, pref in enumerate(self.preferences.get(part) or self.preferences.get(name) or [], start=1):
            net, _, host = pref.partition('/')
            for c in strategy(net, by_net.get(net, [])):
                if not host or c.host == host:
                    add(c, f'preference {i}' + ('' if host else f' ({net}, by routing)'))
        n_pref = len(ordered)
        for net_i, b in enumerate(self.books, start=1):
            for j, c in enumerate(strategy(b.net, by_net.get(b.net, [])), start=1):
                add(c, f'net order: {b.net}, {_ordinal(j)} by routing')
        # a tool re-exported by an intermediary comes after every host offering it directly (§16)
        rest = ordered[n_pref:]
        ordered = ordered[:n_pref] + [x for x in rest if not origin_of(x[0].row)] + \
            [(c, f'{r}; re-exported by {c.host} from {origin_of(c.row)}') for c, r in rest if origin_of(c.row)]
        reference = None
        quarantined = None
        place = 0
        for c, reason in ordered:
            why = self._ineligible(c, None if user is None else user)
            if why == 'quarantined' and quarantined is None:
                quarantined = c.book.quarantined().get(part)
            if not why:
                if reference is None:
                    reference = c.contract_hash
                elif c.contract_hash != reference:
                    why = 'other contract'
            if why:
                c.eligible, c.why_not = False, why
                res.skipped.append(c)
            else:
                place += 1
                c.place, c.reason = place, reason
                res.candidates.append(c)
        if not res.candidates:
            if quarantined is not None and all(c.why_not in ('quarantined', 'other contract') for c in res.skipped):
                res.conflict = quarantined
                res.error = (RPC_IMPORT, 'contract_conflict', f'{name} is quarantined: its hosts disagree on its '
                                                              f'contract')
            elif any(c.why_not == 'suspect' for c in res.skipped):
                res.error = (RPC_UNAVAILABLE, 'no_host', f'no host offering {name} is available')
            elif any(c.why_not == 'residency rule' for c in res.skipped):
                res.error = (RPC_RESIDENCY, 'residency_arguments', f'{name}: the data it needs may not go to any '
                                                                    f'host offering it')
            elif quarantined is not None:
                res.conflict = quarantined
                res.error = (RPC_IMPORT, 'contract_conflict', f'{name} is quarantined: its hosts disagree on its '
                                                              f'contract')
            else:
                res.error = (RPC_IMPORT, 'import', f'{name} is not available to you on this server')
        return res

    # ── calls ──────────────────────────────────────────────────────

    def _home_result(self, res: Resolution, code: int, reason: str, message: str, trace_id: str,
                     attempts: Optional[List[Dict[str, Any]]] = None, net: str = '', tool: str = '',
                     first_refusal: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        b = self.book(net) or (self.books[0] if self.books else None)
        if first_refusal is not None:
            data = dict(first_refusal)
        else:
            extra = {}
            if reason == 'contract_conflict' and res.conflict:
                extra['conflict'] = {'tool': res.conflict.get('tool'), 'offers': res.conflict.get('offers') or []}
            data = refusal(code, reason, 'home', net or (b.net if b else ''), b.node.name if b else '',
                           tool or res.name, trace_id, executed=False, message=message, **extra)['data'][EXTENSION_ID]
        meta: Dict[str, Any] = {'refusal': data}
        if attempts:
            meta['attempts'] = attempts
            data['attempt'] = len(attempts)
        side = 'This server' if data.get('side') == 'home' else (data.get('instance') or 'The host')
        text = f'{side} refused the call to {res.name}: {SAFE_WORDS.get(data.get("reason"), data.get("reason"))}.'
        if data.get('detail'):
            text += ' ' + str(data['detail'])
        if data.get('approval_id'):
            text += (f' Approval {data["approval_id"]} is waiting for an administrator of this server; call again '
                     f'with the same arguments once it is approved.')
        if reason == 'contract_conflict' and res.conflict:
            text += ' ' + ' '.join(res.conflict.get('text', '').splitlines()[:1])
        return {'content': [{'type': 'text', 'text': text}], 'isError': True, '_meta': {EXTENSION_ID: meta}}

    def call(self, name: str, arguments: Dict[str, Any], *, user: Optional[Dict[str, Any]] = None,
             traceparent: Optional[str] = None, timeout: Optional[float] = None,
             hop_in: Optional[Tuple[int, List[str]]] = None, depth: int = 0,
             relay: Optional[Dict[str, str]] = None,
             on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
             cancelled: Optional[Callable[[], bool]] = None, progress: bool = False,
             log_level: Optional[str] = None,
             input_responses: Optional[Dict[str, Any]] = None,
             request_state: Optional[str] = None, task: bool = False,
             net_meta: Optional[Dict[str, Any]] = None, as_tool: Optional[str] = None) -> Dict[str, Any]:
        """Call ``name`` (qualified or plain) at its host(s); always returns a CallToolResult. ``hop_in``
        is the chain a call made while serving a forwarded call arrived on (hop count, visited list);
        ``depth`` the tools nested in one another so far on every instance passed (§16). ``relay``: the
        identity headers to send instead of the resolver's (an intermediary relaying a re-exported call
        forwards the caller's user assertion unchanged, §16).

        Streaming (§15.10): with a host that lists ``streaming``, the call asks for a signed event stream;
        each verified event goes to ``on_event`` (a ``notifications/progress`` or ``notifications/message``
        message) before the result. ``progress`` asks the host for progress, ``log_level`` for log
        messages at or above it. ``cancelled()`` is polled while the stream is read; True closes the stream,
        which cancels the call at the host. ``input_responses``: the caller's answers to the host's input
        requests (MRTR), sent as ``inputResponses`` and checked by residency like the arguments, with the host's
        ``request_state`` from its ``input_required`` answer (§15.6): a new signed request, not a session.

        Tasks (§15.6): with ``task``, a host that lists ``tasks`` gets the call task-augmented and answers at once
        with its task (a result with ``resultType: "task"``, the host's ``taskId``); the caller follows it with
        :meth:`task_request`. A host that does not list ``tasks`` runs the call as usual (the caller's own task
        wraps it).

        Streams across a net (§15.11): ``net_meta`` is merged into the call's ``_meta["io.sajha/net"]`` (a
        ``subscribe`` or ``continues`` marker) and ``as_tool`` names the host tool actually called (a shared
        stream tool), while resolution, import rules and blocks apply to ``name``, the streaming tool. Such a
        call goes on 2026-07-28 hops only."""
        res = self.resolve(name, user)
        tp = traceparent if trace_of(traceparent) else new_traceparent()
        trace_id = trace_of(tp)
        if res.kind == 'local' and not res.error:
            raise LookupError(f'{name} is a local tool')
        if res.kind == 'unknown' and not res.error:
            res.error = (RPC_UNAVAILABLE, 'no_host', f'no host offers {name} now')
        if res.error and not res.candidates:
            code, reason, message = res.error
            if reason == 'residency_arguments':
                for c in res.skipped:                      # a call refused by residency is audited (§13)
                    if c.why_not == 'residency rule':
                        _decide(self.rules, 'residency_offer', {
                            'net': c.net, 'host': c.host, 'tool': c.host_tool, 'user': user,
                            'qualified_name': c.qualified_name, 'entry': c.row.get('entry'),
                            'arguments': arguments, 'trace_id': trace_id, 'audit_refusal': True})
            self.count('calls', reason)
            self._audit('net.call', {'name': name, 'trace_id': trace_id, 'outcome': reason, 'resolution': res.public()})
            return self._home_result(res, code, reason, message, trace_id)
        deadline = self.clock() + float(timeout or self.default_timeout)
        attempts: List[Dict[str, Any]] = []
        first_refusal: Optional[Dict[str, Any]] = None
        tries = res.candidates[:1 + (self.max_fallbacks if res.kind == 'plain' else 0)]
        for i, c in enumerate(tries, start=1):
            if i > 1 and self.clock() >= deadline:
                break
            stream = {'on_event': on_event, 'cancelled': cancelled, 'progress': progress, 'log_level': log_level,
                      'input_responses': input_responses, 'request_state': request_state, 'task': task,
                      'net_meta': net_meta, 'as_tool': as_tool}
            outcome = self._attempt(c, arguments, user, tp, trace_id, i, deadline, hop_in, depth, relay, stream)
            outcome['attempt'] = i
            st = outcome.get('stream') or {}
            attempts.append({k: outcome[k] for k in ('attempt', 'net', 'host', 'qualified_name', 'outcome', 'executed')
                             if k in outcome})
            self._audit('net.call_attempt', {'name': name, 'trace_id': trace_id, 'attempt': i, 'net': c.net,
                                             'host': c.host, 'qualified_name': c.qualified_name,
                                             'reason': c.reason, 'outcome': outcome['outcome'],
                                             'executed': outcome.get('executed'),
                                             'identity': outcome.get('identity'),
                                             'origin': origin_of(c.row) or None,
                                             'relayed': bool(relay) or None,
                                             'remote_usage': _remote_usage(outcome.get('result')),
                                             'streamed': True if st else None, 'events': st.get('events'),
                                             'transcript': st.get('transcript'),
                                             'first_event_ms': st.get('first_event_ms')})
            if outcome['outcome'] == 'answered':
                self.count('calls', 'answered')
                self.paths.add(c.net, c.book.node.name, c.host, c.host_tool)
                if i > 1:
                    self.count('fallbacks', 'answered')
                result = outcome['result']
                meta = dict((result.get('_meta') or {}).get(EXTENSION_ID) or {})
                meta.update(net=c.net, instance=c.host, qualified_name=c.qualified_name, trace_id=trace_id)
                if len(attempts) > 1:
                    meta['attempts'] = attempts
                result = dict(result, _meta=dict(result.get('_meta') or {}, **{EXTENSION_ID: meta}))
                return result
            if first_refusal is None:
                first_refusal = outcome.get('refusal')
            if i > 1:
                self.count('fallbacks', outcome['outcome'])
            if res.kind != 'plain' or outcome['outcome'] == 'cancelled':
                break                                      # nobody waits for a cancelled call's answer
            availability = outcome['outcome'] in AVAILABILITY and outcome.get('executed') is False
            maybe = outcome.get('executed') is not False
            home_residency = outcome['outcome'] == 'residency_arguments' and \
                (outcome.get('refusal') or {}).get('side') == 'home'   # the next host may receive the data
            if outcome['outcome'] == 'loop' and (outcome.get('refusal') or {}).get('side') == 'home':
                continue                                   # that host already served this chain: the next may not
            if i == 1 and not availability and not maybe and not home_residency:
                break                                      # a refusal by the first host is its answer (§15.8 rule 2)
            if maybe and not is_safe_to_repeat(c.annotations):
                break                                      # may have run: never repeat a destructive tool (rule 3)
        self.count('calls', 'refused')
        if first_refusal is None:
            first_refusal = refusal(RPC_UNAVAILABLE, 'no_host', 'home', res.candidates[0].net,
                                    res.candidates[0].book.node.name, name, trace_id)['data'][EXTENSION_ID]
        return self._home_result(res, 0, '', '', trace_id, attempts, first_refusal=first_refusal)

    def _audit(self, what: str, details: Dict[str, Any]) -> None:
        if self.audit is not None:
            try:
                self.audit(what, details)
            except Exception as e:
                logger.debug(f'SAJHA Net audit {what}: {e}')

    def _attempt(self, c: Candidate, arguments, user, tp: str, trace_id: str, attempt: int, deadline: float,
                 hop_in, depth: int = 0, relay: Optional[Dict[str, str]] = None,
                 stream: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        out = self._attempt_once(c, arguments, user, tp, trace_id, attempt, deadline, hop_in, depth, relay, stream)
        forget = getattr(self.identity, 'forget', None)
        if out.get('outcome') == 'token_invalid' and relay is None and callable(forget) and \
                (out.get('refusal') or {}).get('side') == 'host' and self.clock() < deadline:
            try:
                forget(c.net, c.host, user)                 # a host-scoped token the host no longer knows
            except Exception as e:
                logger.debug(f'SAJHA Net: forgetting the token for {c.host}: {e}')
            out = self._attempt_once(c, arguments, user, tp, trace_id, attempt, deadline, hop_in, depth, relay, stream)
        return out

    def _attempt_once(self, c: Candidate, arguments, user, tp: str, trace_id: str, attempt: int, deadline: float,
                      hop_in, depth: int = 0, relay: Optional[Dict[str, str]] = None,
                      stream: Optional[Dict[str, Any]] = None, retried: bool = False) -> Dict[str, Any]:
        stream = stream or {}
        book = c.book
        node = book.node
        out: Dict[str, Any] = {'net': c.net, 'host': c.host, 'qualified_name': c.qualified_name}

        def home(reason: str, executed: Optional[bool] = False, **extra) -> Dict[str, Any]:
            out.update(outcome=reason, executed=executed,
                       refusal=refusal(CODES.get(reason, RPC_UNAVAILABLE), reason, 'home', c.net, node.name,
                                       c.qualified_name, trace_id, executed=executed, **extra)['data'][EXTENSION_ID])
            return out
        m = node.member(c.host)
        if m is None or m['state'] not in ('alive',):
            return home('unavailable')
        d = _decide(self.rules, 'residency_arguments', {'net': c.net, 'host': c.host, 'tool': c.host_tool, 'user': user,
                                                         'arguments': arguments, 'qualified_name': c.qualified_name,
                                                         'entry': c.row.get('entry'),
                                                         'trace_id': trace_id})
        if not d.allow:
            if d.reason == 'approval_required':             # a residency rule wants a person to approve (§12)
                return home('approval_required', approval_id=str((d.value or {}).get('approval_id') or '') or None)
            # a home with no approval surface refuses a call a rule wants approved, and says why (``detail``)
            return home('residency_arguments',
                        detail=str(d.value.get('detail') or '')[:500] or None if isinstance(d.value, dict) else None)
        if isinstance(d.value, dict):
            arguments = d.value                              # fields of a class that may not go there, redacted
        input_responses = stream.get('input_responses')
        if isinstance(input_responses, dict) and input_responses:
            # the caller's answers to input requests leave this server like arguments do (§15.10)
            checked: Dict[str, Any] = {}
            for key, answer in input_responses.items():
                content = answer.get('content') if isinstance(answer, dict) else None
                value = content if isinstance(content, dict) else answer
                d = _decide(self.rules, 'residency_arguments', {'net': c.net, 'host': c.host, 'tool': c.host_tool,
                                                                 'user': user, 'arguments': value,
                                                                 'qualified_name': c.qualified_name,
                                                                 'entry': c.row.get('entry'), 'trace_id': trace_id})
                if not d.allow:
                    return home('residency_arguments')
                if isinstance(d.value, dict):
                    value = d.value
                checked[key] = dict(answer, content=value) if isinstance(content, dict) else value
            input_responses = checked
        br = self.breaker(c.net, c.host)
        if not br.allow():
            return home('circuit_open')
        if not self.window(c.net, c.host).take():
            return home('rate_limited')
        hop, visited = 1, []
        if hop_in:
            hop, visited = int(hop_in[0]) + 1, list(hop_in[1])
        visited.append(f'{c.net}/{node.name}')
        depth = max(0, int(depth or 0))
        origin = origin_of(c.row)
        if f'{c.net}/{c.host}' in visited or (origin and f'{c.net}/{origin}' in visited):
            return home('loop', hops=hop)                # the host (or the origin) already served this chain
        if hop > self.max_hops and hop_in:
            return home('hop_limit', hops=hop, limit=self.max_hops)
        if hop + depth > self.max_chain:
            return home('chain_limit', hops=hop, depth=depth, limit=self.max_chain)
        url = m['record']['url'].rstrip('/')
        try:
            if relay is not None:
                ident = dict(relay)                      # the caller's assertion, unchanged (§16)
                out['identity'] = 'relayed'
            else:
                if isinstance(user, dict):
                    user['_target'] = (c.net, c.host)    # lets the resolver pick a key configured for this member
                    user['_origin'] = origin or None     # a re-exported tool: an assertion for its origin
                    user['_trace_id'] = trace_id
                    user.pop('_identity', None)
                ident = self.identity.outbound_headers(user) or {}
                if isinstance(user, dict) and user.get('_identity'):
                    out['identity'] = user['_identity']
        except NetError as e:
            return home(e.reason)
        ident = httpsig.lower_headers(ident)
        if (origin or relay is not None) and 'sajha-net-api-key' in ident:
            return home('assertion_invalid')             # a re-exported call never carries a raw key (§16)
        if 'sajha-net-api-key' in ident and not url.startswith('https://') and node.cfg.require_https:
            return home('https_required')
        my_tp = new_traceparent(trace_id)
        with self._lock:
            self._ids += 1
            rid = self._ids
        meta = {'home': node.name, 'qualified_name': c.qualified_name}
        for k, v in (stream.get('net_meta') or {}).items():
            meta.setdefault(k, v)                            # §15.11: subscribe / continues
        host_tool = str(stream.get('as_tool') or c.host_tool)
        if attempt > 1:
            meta['attempt'] = attempt
        if depth:
            meta['depth'] = depth
        # a signed event stream only from a host that lists it, over a connector that can read one (§15.10)
        features = (m.get('record') or {}).get('features') or []
        # a task held at the host (§15.6) when the caller runs this call as a task and the host lists ``tasks``;
        # the host answers with its task at once (JSON), so the call does not stream
        # §6.4: 2026-07-28 unless the host refused it; then 2025-11-25, on a session of (net, this home, host),
        # without streaming, input requests or tasks (they are defined on 2026-07-28 hops only)
        legacy = (c.net, c.host) in self._legacy_hosts
        if legacy and stream.get('net_meta'):
            return home('unsupported_version')          # streams across a net: 2026-07-28 hops only (§15.11)
        sid = None
        if legacy:
            sid = self._legacy_session(c, m, url, deadline)
            if sid is None:
                br.failure()
                return home('unreachable')
        want_task = not legacy and bool(stream.get('task')) and self.tasks and 'tasks' in features
        want_stream = not legacy and not want_task and bool(self.streaming.enabled) and 'streaming' in features \
            and _takes_stream(node.connector)
        pmeta: Dict[str, Any] = {'traceparent': my_tp, EXTENSION_ID: meta}
        if not legacy:
            pmeta['io.modelcontextprotocol/protocolVersion'] = MODERN
        if want_task:
            meta['task'] = 1
            pmeta[CLIENT_CAPS_KEY] = {'extensions': {TASKS_EXTENSION: {}}}
        if want_stream:
            meta['stream'] = 1
            if stream.get('progress'):
                pmeta['progressToken'] = f'{trace_id}:{rid}'      # one token per hop; the home maps it back
            if stream.get('log_level'):
                pmeta[LOG_LEVEL_KEY] = str(stream['log_level'])
        body = {'jsonrpc': '2.0', 'id': rid, 'method': 'tools/call',
                'params': {'name': host_tool, 'arguments': arguments, '_meta': pmeta}}
        if isinstance(input_responses, dict) and input_responses:
            body['params']['inputResponses'] = input_responses
        if isinstance(stream.get('request_state'), str):
            body['params']['requestState'] = stream['request_state']
        raw = json.dumps(body, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
        headers = {'content-type': 'application/json', 'accept': 'application/json, text/event-stream',
                   'mcp-protocol-version': LEGACY if legacy else MODERN, 'mcp-method': 'tools/call',
                   'mcp-name': host_tool,
                   'sajha-net-hop': str(hop), 'sajha-net-visited': sfv.ser_list([(v, {}) for v in visited]),
                   'traceparent': my_tp}
        if sid:
            headers['mcp-session-id'] = sid
        headers.update(ident)
        path = m['record'].get('mcp_path') or '/mcp'
        signed = httpsig.sign_request(node.signer, 'POST', path, '', headers, raw, c.net, node.name, c.host, mcp=True,
                                      now=node.clock())
        req_sig = httpsig.request_signature_bytes(signed)
        remaining = max(0.05, min(self.peer.timeout_seconds, deadline - self.clock()))
        t0 = time.perf_counter()
        try:
            if want_stream:
                r = node.connector.send('POST', url + path, signed, raw, remaining, stream=True)
            else:
                r = node.connector.send('POST', url + path, signed, raw, remaining)
        except PeerUnreachable as e:
            br.failure()
            if getattr(e, 'sent', False):
                return home('timeout', executed=None)
            return home('unreachable')
        self._observe_latency(c.net, c.host, (time.perf_counter() - t0) * 1000)
        if r.stream is not None:
            ctype = str(httpsig.lower_headers(r.headers).get('content-type') or '').lower()
            if ctype.startswith(sse.CONTENT_TYPE) and 'signature' in {k.lower() for k in r.headers}:
                return self._read_stream(c, r, req_sig, httpsig.request_nonce(signed), rid, br, out, home,
                                         time.monotonic() + remaining, stream, trace_id)
            try:                                             # a host may always answer JSON (§15.10)
                r = PeerResponse(r.status, r.headers, _drain(r.stream, MAX_MCP_BODY))
            except Exception:
                br.failure()
                return home('response_invalid', executed=None)
            finally:
                _close(r)
        if 'signature' not in {k.lower() for k in r.headers}:
            br.failure()
            return home('response_invalid' if r.status < 500 else 'unreachable', executed=None)
        try:
            v = httpsig.verify_response(node.trust, node.name, c.host, r.status, r.headers, r.body, req_sig,
                                        now=node.clock(), max_age=node.cfg.signature_max_age_seconds)
        except NetError:
            br.failure()
            return home('response_invalid', executed=None)
        try:
            msg = json.loads(r.body.decode('utf-8'))
        except ValueError:
            br.failure()
            return home('response_invalid', executed=None)
        if not isinstance(msg, dict):
            return home('response_invalid', executed=None)
        err = msg.get('error') if isinstance(msg.get('error'), dict) else {}
        if not retried and not legacy and err.get('code') == RPC_UNSUPPORTED_ERA and \
                LEGACY in ((err.get('data') or {}).get('supported') or []):
            with self._lock:                         # this host does not serve 2026-07-28: forward on 2025-11-25
                self._legacy_hosts.add((c.net, c.host))
            return self._attempt_once(c, arguments, user, tp, trace_id, attempt, deadline, hop_in, depth, relay,
                                      stream, retried=True)
        if legacy and r.status == 404 and ((err.get('data') or {}).get(EXTENSION_ID) or {}).get('reason') == \
                'session_invalid':
            with self._lock:                         # the session ended at the host: a new one, once
                self._sessions.pop((c.net, c.host), None)
            if not retried:
                return self._attempt_once(c, arguments, user, tp, trace_id, attempt, deadline, hop_in, depth, relay,
                                          stream, retried=True)
        return self._final(c, msg, br, out, trace_id)

    def _legacy_session(self, c: Candidate, m: Dict[str, Any], url: str, deadline: float) -> Optional[str]:
        """This home's 2025-11-25 session at ``c.host`` in ``c.net`` (§6.4): a signed ``initialize`` the first
        time (its answer verified), then the ``Mcp-Session-Id`` the host bound to this participant."""
        key = (c.net, c.host)
        with self._lock:
            sid = self._sessions.get(key)
        if sid:
            return sid
        node = c.book.node
        with self._lock:
            self._ids += 1
            rid = self._ids
        body = {'jsonrpc': '2.0', 'id': rid, 'method': 'initialize', 'params': {
            'protocolVersion': LEGACY, 'clientInfo': {'name': f'sajha-net/{node.name}', 'version': '1'},
            'capabilities': {'experimental': {EXTENSION_ID: {'protocol_version': 1}}}}}
        raw = json.dumps(body, separators=(',', ':')).encode('utf-8')
        headers = {'content-type': 'application/json', 'accept': 'application/json',
                   'mcp-protocol-version': LEGACY, 'mcp-method': 'initialize', 'sajha-net-hop': '1',
                   'sajha-net-visited': sfv.ser_list([(f'{c.net}/{node.name}', {})]),
                   'traceparent': new_traceparent()}
        path = m['record'].get('mcp_path') or '/mcp'
        signed = httpsig.sign_request(node.signer, 'POST', path, '', headers, raw, c.net, node.name, c.host, mcp=True,
                                      now=node.clock())
        try:
            r = node.connector.send('POST', url + path, signed, raw,
                                    max(0.05, min(self.peer.timeout_seconds, deadline - self.clock())))
            httpsig.verify_response(node.trust, node.name, c.host, r.status, r.headers, r.body,
                                    httpsig.request_signature_bytes(signed), now=node.clock(),
                                    max_age=node.cfg.signature_max_age_seconds)
            ok = isinstance(json.loads(r.body.decode('utf-8')).get('result'), dict)
        except (PeerUnreachable, NetError, ValueError, AttributeError) as e:
            logger.info(f'SAJHA Net: 2025-11-25 session with {c.host} in {c.net}: {e}')
            return None
        sid = str(httpsig.lower_headers(r.headers).get('mcp-session-id') or '').strip()
        if not ok or not sid:
            return None
        with self._lock:
            self._sessions[key] = sid
        return sid

    def task_request(self, net: str, host: str, method: str, task_id: str, *, user: Optional[Dict[str, Any]] = None,
                     input_responses: Optional[Dict[str, Any]] = None, qualified_name: str = '',
                     traceparent: Optional[str] = None, timeout: Optional[float] = None) -> Dict[str, Any]:
        """A signed ``tasks/get``, ``tasks/update`` or ``tasks/cancel`` to the host holding a task (§15.6), with
        the identity headers a call for ``user`` carries (the host resolves the user again and finds the task
        only for the same user and sender). Returns ``{'result': ...}`` (a verified answer), or ``{'refusal':
        {...}}`` (``reason``, ``side``; the host's reason, ``unknown_task``, or this server's, such as
        ``unreachable``)."""
        b = self.book(net)
        tp = traceparent if trace_of(traceparent) else new_traceparent()
        trace_id = trace_of(tp)
        me = b.node.name if b is not None else ''

        def home(reason: str) -> Dict[str, Any]:
            return {'refusal': refusal(CODES.get(reason, RPC_UNAVAILABLE), reason, 'home', net, me, qualified_name,
                                       trace_id)['data'][EXTENSION_ID]}
        if b is None or method not in TASK_METHODS:
            return home('unavailable')
        node = b.node
        m = node.member(host)
        if m is None or m['state'] != 'alive':
            return home('unavailable')
        br = self.breaker(net, host)
        if not br.allow():
            return home('circuit_open')
        try:
            if isinstance(user, dict):
                user['_target'] = (net, host)
                user['_origin'] = None
                user['_trace_id'] = trace_id
                user.pop('_identity', None)
            ident = httpsig.lower_headers(self.identity.outbound_headers(user) or {})
        except NetError as e:
            return home(e.reason)
        url = m['record']['url'].rstrip('/')
        if 'sajha-net-api-key' in ident and not url.startswith('https://') and node.cfg.require_https:
            return home('https_required')
        with self._lock:
            self._ids += 1
            rid = self._ids
        params: Dict[str, Any] = {'taskId': task_id, '_meta': {
            'io.modelcontextprotocol/protocolVersion': MODERN, 'traceparent': tp,
            CLIENT_CAPS_KEY: {'extensions': {TASKS_EXTENSION: {}}},
            EXTENSION_ID: {'home': node.name, 'qualified_name': qualified_name}}}
        if method == 'tasks/update':
            params['inputResponses'] = dict(input_responses or {})
        raw = json.dumps({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params},
                         separators=(',', ':'), ensure_ascii=False).encode('utf-8')
        headers = {'content-type': 'application/json', 'accept': 'application/json', 'mcp-protocol-version': MODERN,
                   'mcp-method': method, 'mcp-name': task_id, 'sajha-net-hop': '1',
                   'sajha-net-visited': sfv.ser_list([(f'{net}/{node.name}', {})]), 'traceparent': tp}
        headers.update(ident)
        path = m['record'].get('mcp_path') or '/mcp'
        signed = httpsig.sign_request(node.signer, 'POST', path, '', headers, raw, net, node.name, host, mcp=True,
                                      now=node.clock())
        req_sig = httpsig.request_signature_bytes(signed)
        try:
            r = node.connector.send('POST', url + path, signed, raw,
                                    max(0.05, min(self.peer.timeout_seconds, float(timeout or self.default_timeout))))
        except PeerUnreachable:
            br.failure()
            return home('unreachable')
        if 'signature' not in {k.lower() for k in r.headers}:
            br.failure()
            return home('response_invalid' if r.status < 500 else 'unreachable')
        try:
            httpsig.verify_response(node.trust, node.name, host, r.status, r.headers, r.body, req_sig,
                                    now=node.clock(), max_age=node.cfg.signature_max_age_seconds)
            msg = json.loads(r.body.decode('utf-8'))
        except (NetError, ValueError):
            br.failure()
            return home('response_invalid')
        br.success()
        if isinstance(msg, dict) and isinstance(msg.get('result'), dict):
            return {'result': msg['result']}
        err = msg.get('error') if isinstance(msg, dict) and isinstance(msg.get('error'), dict) else {}
        data = (err.get('data') or {}).get(EXTENSION_ID) if isinstance(err.get('data'), dict) else None
        if isinstance(data, dict):
            return {'refusal': {k: data[k] for k in ('reason', 'side', 'net', 'instance', 'trace_id', 'executed')
                                if k in data}}
        reason = 'unknown_task' if err.get('code') == RPC_INVALID_PARAMS else 'error'
        return {'refusal': {'reason': reason, 'side': 'host', 'net': net, 'instance': host, 'trace_id': trace_id}}

    def _final(self, c: Candidate, msg: Dict[str, Any], br: PeerBreaker, out: Dict[str, Any], trace_id: str,
               events: int = 0) -> Dict[str, Any]:
        """The host's answer (a JSON body, or the final message of a verified stream after ``events``
        verified events): a result, or a refusal with its ``executed``."""
        if isinstance(msg.get('result'), dict):
            br.success()
            result = msg['result']
            if self.screen_result is not None:
                try:
                    result = self.screen_result(result)
                except Exception as e:
                    logger.warning(f'SAJHA Net: result screening failed: {e}')
            out.update(outcome='answered', executed=True, result=result)
            return out
        err = msg.get('error') if isinstance(msg.get('error'), dict) else {}
        data = (err.get('data') or {}).get(EXTENSION_ID) if isinstance(err.get('data'), dict) else None
        if not isinstance(data, dict):
            out.update(outcome='error', executed=None,
                       refusal=refusal(int(err.get('code') or -32603), 'error', 'host', c.net, c.host, c.host_tool,
                                       trace_id, executed=None, message='the host failed the call')['data'][EXTENSION_ID])
            return out
        reason = str(data.get('reason') or 'error')
        executed = data.get('executed') if isinstance(data.get('executed'), bool) else None
        if executed is False and events:
            executed = None                  # FB-07: a verified event means the tool may have run
        if reason in ('draining', 'overloaded', 'rate_limited'):
            br.failure() if reason != 'rate_limited' else None
        else:
            br.success()
        clean = {k: data[k] for k in ('reason', 'side', 'net', 'instance', 'tool', 'trace_id', 'executed', 'retryable',
                                      'conflict', 'refused_by') if k in data}
        if isinstance(data.get('detail'), str) and data['detail'].strip():
            clean['detail'] = data['detail'][:300]          # the host's own words to the caller (a stream refusal)
        if events and 'executed' in clean:
            clean['executed'] = executed
        out.update(outcome=reason, executed=executed, refusal=clean)
        return out

    def _read_stream(self, c: Candidate, r: PeerResponse, req_sig: bytes, nonce: str, rid: int, br: PeerBreaker,
                     out: Dict[str, Any], home: Callable[..., Dict[str, Any]], deadline: float,
                     stream: Dict[str, Any], trace_id: str) -> Dict[str, Any]:
        """Read a signed event stream (§8.9, §15.10): headers verified as a streamed response, then every
        event verified against the stream's :class:`~sajha.net.httpsig.EventChain` before it is relayed,
        the limits applied, ``cancelled()`` polled; the final message closes the chain and is handled like a
        JSON answer. On the first failure the stream is closed (the host's call is cancelled), nothing more
        is relayed, the refusal is audited and the attempt ends with ``executed`` null. ``deadline`` is on
        :func:`time.monotonic`."""
        node = c.book.node
        st = self.streaming
        on_event, cancelled = stream.get('on_event'), stream.get('cancelled')
        info: Dict[str, Any] = {'events': 0}
        out['stream'] = info
        try:
            v = httpsig.verify_response(node.trust, node.name, c.host, r.status, r.headers, b'', req_sig,
                                        streamed=True, now=node.clock(), max_age=node.cfg.signature_max_age_seconds)
        except NetError:
            _close(r)
            br.failure()
            return home('response_invalid', executed=None)
        cert = v.certificate
        chain = httpsig.EventChain(req_sig)
        # one SSE item may be as large as the stream: the final message is the tool's whole result (a JSON
        # answer may be MAX_MCP_BODY too), so max_event_bytes bounds notifications only (checked below, before
        # verification and relay); the stream total bounds everything, the final included
        parser = sse.Parser(max_event_bytes=st.max_stream_bytes, max_stream_bytes=st.max_stream_bytes)
        q: 'queue.Queue[Tuple[str, Any]]' = queue.Queue()
        source = r.stream

        def pump():
            try:
                for chunk in source:
                    if chunk:
                        q.put(('chunk', bytes(chunk)))
                q.put(('end', None))
            except Exception as e:                       # a dropped connection, or the stream closed here
                q.put(('error', e))
        threading.Thread(target=pump, name='sajhanet-stream-read', daemon=True).start()
        t0 = time.monotonic()
        last = t0

        def stop(reason: str, seq: Optional[int] = None) -> Dict[str, Any]:
            _close(r)
            info['transcript'] = chain.transcript
            if reason != 'cancelled':
                br.failure()
            if reason in STREAM_REASONS or reason == 'response_invalid':
                self._audit('net.stream_refused', {'net': c.net, 'host': c.host, 'qualified_name': c.qualified_name,
                                                   'trace_id': trace_id, 'reason': reason,
                                                   'seq': seq if seq is not None else chain.seq + 1,
                                                   'events': info['events']})
            return home(reason, executed=None)

        while True:
            now = time.monotonic()
            if cancelled is not None:
                try:
                    if cancelled():
                        return stop('cancelled')
                except Exception as e:
                    logger.debug(f'SAJHA Net: cancellation check: {e}')
            if now >= deadline:
                return stop('timeout')
            if now - last >= st.idle_timeout_seconds:
                return stop('stream_idle')
            try:
                kind, x = q.get(timeout=max(0.01, min(0.2, deadline - now, last + st.idle_timeout_seconds - now)))
            except queue.Empty:
                continue
            if kind != 'chunk':
                return stop('stream_truncated')          # ended (or broke) before the final message
            try:
                items = parser.feed(x)
            except sse.StreamLimit:
                return stop('stream_limit')
            for typ, data in items:
                last = time.monotonic()
                if typ != 'event':
                    continue                             # a heartbeat: only the idle timer moves
                msg = sse.loads_event(data)
                if msg is None or msg.get('jsonrpc') != '2.0':
                    return stop('event_invalid')
                if 'method' in msg:
                    if msg.get('method') not in (PROGRESS, LOG) or 'id' in msg or not isinstance(msg.get('params'), dict):
                        return stop('event_invalid')
                    if len(data.encode('utf-8')) > st.max_event_bytes or chain.seq >= st.max_events:
                        return stop('stream_limit')
                    why = chain.check_event(cert, msg)
                    if why is not None:
                        return stop(why)
                    info['events'] += 1
                    if info['events'] == 1:
                        info['first_event_ms'] = int((time.monotonic() - t0) * 1000)
                    if on_event is not None:
                        try:
                            on_event(msg)
                        except Exception as e:
                            logger.debug(f'SAJHA Net: relaying an event: {e}')
                    continue
                if msg.get('id') != rid or not (isinstance(msg.get('result'), dict) or isinstance(msg.get('error'), dict)):
                    return stop('event_invalid')
                if not chain.verify_close(msg):
                    return stop('stream_truncated')
                if not httpsig.verify_message(msg, nonce, cert):
                    return stop('response_invalid', seq=chain.seq)    # the final's own seq (the chain closed)
                _close(r)
                info['transcript'] = chain.transcript
                return self._final(c, msg, br, out, trace_id, events=info['events'])


def _drain(chunks, limit: int) -> bytes:
    """A whole body read from a stream of chunks, at most ``limit`` bytes."""
    buf = bytearray()
    for chunk in chunks:
        buf.extend(chunk)
        if len(buf) > limit:
            raise ValueError('the body is too large')
    return bytes(buf)


def _remote_usage(result: Any) -> Optional[Dict[str, Any]]:
    """The model spend a host reported for a remote LLM tool (charged there, recorded here for audit)."""
    if not isinstance(result, dict) or not isinstance(result.get('_meta'), dict):
        return None
    u = (result['_meta'].get(EXTENSION_ID) or {}).get('usage')
    return u if isinstance(u, dict) else None


def _ordinal(n: int) -> str:
    return f'{n}{"th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")}'


# ── host side (§15.4) ───────────────────────────────────────────────

@dataclass
class CallContext:
    net: str
    peer: str
    user: Optional[Dict[str, Any]]
    tool: str
    trace_id: str
    traceparent: str
    hop: int
    visited: List[str]
    home: str = ''
    qualified_name: str = ''
    attempt: int = 1
    key_id: str = ''
    depth: int = 0                 # tools nested in one another on the instances before this one (§16)
    relay: Dict[str, str] = field(default_factory=dict)        # the caller's assertion, for a re-exported call
    reexport: Optional[Dict[str, Any]] = None                   # the re-exported tool (with ``_source``), if any
    local_tool: str = ''           # the host's local name of the tool (§5.5; ``tool`` is the published name)
    # §15.6 input requests: the answers gathered so far and the state of this host's verified requestState
    input_responses: Dict[str, Any] = field(default_factory=dict)
    mrtr_state: Dict[str, Any] = field(default_factory=dict)
    mrtr_round: int = 0
    state_verified: bool = False
    era: str = MODERN              # the MCP era of the forwarded request (§6.4)
    stream: Optional[Dict[str, Any]] = None     # §15.11: the subscribe or continues marker, as the host admitted it

    def tool_context(self, **kw):
        """The :class:`~sajha.core.mcp_tool_context.ModernToolContext` the host runs the tool under."""
        from sajha.core.mcp_tool_context import ModernToolContext
        return ModernToolContext(input_responses=self.input_responses, state=self.mrtr_state,
                                 state_verified=self.state_verified, **kw)


def mrtr_user(net: str, peer: str, user: Optional[Dict[str, Any]]) -> str:
    """The caller a host binds its ``requestState`` to (§15.6): ``<net>/<peer>/<user id>``."""
    u = user or {}
    return f"{net}/{peer}/{u.get('user_id') or u.get('name') or ''}"


class HostServer:
    """Serves signed requests to the MCP endpoint for one net (see the module docstring)."""

    def __init__(self, book: CatalogBook, *, execute: Callable[[CallContext, Dict[str, Any]], Dict[str, Any]],
                 identity: Optional[IdentityResolver] = None, rules: Optional[RuleEvaluator] = None,
                 max_hops: int = 1, own_identities: Callable[[], List[str]] = lambda: [], max_chain: int = 8,
                 other: Optional[Callable[[Dict[str, Any], Any], Dict[str, Any]]] = None,
                 calls_per_minute: int = 600, audit: Optional[Callable[[str, Dict[str, Any]], None]] = None,
                 streaming: Optional[StreamSettings] = None, tasks: Optional['HostTasks'] = None,
                 eras: Tuple[str, ...] = (MODERN, LEGACY), session_ttl: float = 3600.0, shared_limits: bool = False,
                 streams: Optional[Any] = None):
        self.book = book
        self.streams = streams        # §15.11: admits calls that open or continue a stream (net/integration/streams.py)
        self.shared_limits = bool(shared_limits)        # inbound rate limits counted across workers (design §15)
        self.tasks = tasks
        self.eras = tuple(eras) or (MODERN,)           # the MCP eras served on forwarded requests (§6.4)
        self.session_ttl = float(session_ttl)
        self.streaming = streaming or StreamSettings()
        self.node = book.node
        self.execute = execute
        self.identity = identity or NoIdentity()
        self.rules = rules or AllowAll()
        self.max_hops = max(1, min(MAX_HOPS_CAP, int(max_hops)))
        self.max_chain = max(1, min(MAX_CHAIN_CAP, int(max_chain)))
        self.own_identities = own_identities
        self.other = other
        self.calls_per_minute = calls_per_minute
        self.audit = audit
        self.paths = CallPaths()
        self.draining = False
        self._windows: Dict[str, PeerWindow] = {}
        self._lock = threading.Lock()

    def attach(self) -> 'HostServer':
        self.node.mcp_server = self
        return self

    def _window(self, peer: str) -> PeerWindow:
        with self._lock:
            if peer not in self._windows:
                self._windows[peer] = SharedPeerWindow(self.node.kv, f'rlin:{peer}', self.calls_per_minute,
                                                       self.node.clock) if self.shared_limits \
                    else PeerWindow(self.calls_per_minute, self.node.clock)
            return self._windows[peer]

    def _respond(self, status: int, msg: Dict[str, Any], req_headers: Dict[str, str], to: str,
                 extra: Optional[Dict[str, str]] = None) -> PeerResponse:
        raw = json.dumps(msg, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
        h = {'content-type': 'application/json'}
        h.update(extra or {})
        try:
            req_sig = httpsig.request_signature_bytes(req_headers)
        except Exception:
            req_sig = None
        out = httpsig.sign_response(self.node.signer, status, h, raw, req_sig, self.node.net, self.node.name,
                                    to or httpsig.ANY, now=self.node.clock())
        out['cache-control'] = 'no-store'
        return PeerResponse(status, out, raw)

    def _err(self, rid, err: Dict[str, Any], h, to, status: int = 200, retry_after: Optional[int] = None):
        extra = {'retry-after': str(retry_after)} if retry_after else None
        return self._respond(status, {'jsonrpc': '2.0', 'id': rid, 'error': err}, h, to, extra)

    def _allowed(self, rule: str, subject: Dict[str, Any]) -> Tuple[bool, str]:
        try:
            d = self.rules.decide(rule, subject)
            return bool(d.allow), d.reason or ''
        except Exception as e:
            logger.warning(f'SAJHA Net rule {rule}: {e}')
            return False, ''

    def __call__(self, method: str, path: str, query: str, h: Dict[str, str], body: bytes, secure: bool = True,
                 source: str = '') -> PeerResponse:
        node = self.node
        net, me = node.net, node.name
        claimed = h.get('sajha-net-from', '').strip()
        try:
            msg = json.loads((body or b'').decode('utf-8')) if body else None
        except ValueError:
            msg = None
        rid = msg.get('id') if isinstance(msg, dict) else None
        if method.upper() != 'POST' or len(body or b'') > MAX_MCP_BODY:
            return self._err(rid, refusal(RPC_PEER, 'invalid_request', 'host', net, me, executed=False,
                                          message='a forwarded request is a POST within the size limits'),
                             h, claimed, 405 if method.upper() != 'POST' else 413)
        # 1, 2: verification and version (§8.7)
        try:
            v = httpsig.verify_request(node.trust, me, 'POST', path, query, h, body or b'', mcp=True,
                                       now=node.clock(), max_age=node.cfg.signature_max_age_seconds,
                                       seen_nonce=node._seen_nonce)
        except NetError as e:
            code = RPC_VERSION if e.reason == 'unsupported_version' else RPC_PEER
            extra = {'supported_versions': [1]} if e.reason == 'unsupported_version' else {}
            return self._err(rid, refusal(code, e.reason, 'host', net, me, executed=False,
                                          message=f'Refused by {me}: {e.detail}', **extra), h, claimed, e.status)
        holder = node.lineage_conflict(v.sender, v.certificate)
        if holder is not None:
            return self._err(rid, refusal(RPC_PEER, 'name_conflict', 'host', net, me, executed=False), h, v.sender, 409)
        if not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0' or not isinstance(msg.get('method'), str):
            return self._respond(400, {'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32600,
                                                                              'message': 'invalid JSON-RPC request'}},
                                 h, v.sender)
        mth = msg['method']
        # §6.4: the era of the request; a 2025-11-25 session is used only by the participant (and net) that
        # created it, so any other presenter is answered as if the session did not exist (CALL-12)
        era = str(h.get('mcp-protocol-version') or MODERN).strip()
        if era not in self.eras and mth != 'initialize':
            return self._respond(400, {'jsonrpc': '2.0', 'id': rid, 'error': {
                'code': RPC_UNSUPPORTED_ERA, 'message': 'Unsupported protocol version',
                'data': {'supported': list(self.eras), 'requested': era}}}, h, v.sender)
        sid = str(h.get('mcp-session-id') or '').strip()
        if sid and mth != 'initialize':
            bound = self.node.kv.get(SESSION_KEY + sid) if len(sid) <= 128 else None
            if not isinstance(bound, dict) or bound.get('net') != net or bound.get('peer') != v.sender:
                self._log('net.host_refused', v.sender, '', '', 'session_invalid', False, method=mth)
                return self._err(rid, refusal(RPC_PEER, 'session_invalid', 'host', net, me, executed=False,
                                              message='Session not found'), h, v.sender, 404)
        if mth == 'initialize' and LEGACY in self.eras:
            return self._initialize(msg, v, h)
        if mth == 'tools/list':
            tools = [t for t in self.book.exports(v.sender)]
            return self._respond(200, {'jsonrpc': '2.0', 'id': rid, 'result': {'tools': tools}}, h, v.sender)
        if mth in TASK_METHODS and self.tasks is not None:
            return self._task_method(msg, v, h, rid, secure)
        if mth != 'tools/call':
            if self.other is not None:
                return self._respond(200, self.other(msg, v), h, v.sender)
            return self._respond(200, {'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32601,
                                                                              'message': f'{mth} is not served to '
                                                                                         f'net peers'}}, h, v.sender)
        params = msg.get('params') if isinstance(msg.get('params'), dict) else {}
        tool = str(params.get('name') or '')
        arguments = params.get('arguments') if isinstance(params.get('arguments'), dict) else {}
        pmeta = params.get('_meta') if isinstance(params.get('_meta'), dict) else {}
        tp = h.get('traceparent') or pmeta.get('traceparent') or ''
        trace_id = trace_of(tp) or ''
        nmeta = pmeta.get(EXTENSION_ID) or {}
        answers, request_state = params.get('inputResponses'), params.get('requestState')
        mrtr = 'inputResponses' in params or 'requestState' in params

        def no(reason: str, status: int = 200, retry_after: Optional[int] = None, executed: bool = False, **extra):
            code = RPC_AUTHORIZATION if reason == 'contract_conflict' else CODES.get(reason, RPC_AUTHORIZATION)
            self._log('net.host_refused', v.sender, tool, trace_id, reason, executed)
            return self._err(rid, refusal(code, reason, 'host', net, me, tool, trace_id, executed=executed, **extra),
                             h, v.sender, status, retry_after)
        # a re-exported tool (§16): the caller's assertion names its origin as the audience
        rx = self.book.reexport_of(tool, v.sender) if getattr(self.book, 'reexport', False) else None
        rx_origin = str(((rx or {}).get('_net') or {}).get('origin') or '')
        admitted = self._admit(h, v, secure, trace_id, nmeta, no, rx_origin)
        if isinstance(admitted, PeerResponse):
            return admitted
        user, hop, visited, depth = admitted
        # §15.11: a call that opens a stream carries ``subscribe``; a call of a shared stream tool carries
        # ``continues``, naming the subscription (or watch) it continues, and steps 8 and 9 then apply to the
        # streaming tool that subscription belongs to (the shared tools are never exported)
        marker = None
        rules_tool = tool
        if isinstance(nmeta, dict) and ('continues' in nmeta or 'subscribe' in nmeta):
            if self.streams is None or rx is not None:
                return no('stream_unknown')
            try:
                marker = self.streams.admit(v.sender, user, tool, nmeta, arguments, era)
            except HostRefusal as e:
                return no(e.reason, executed=False, **(getattr(e, 'extra', None) or {}))
            rules_tool = str(marker.get('published') or tool)
        # 8: block on the tool (under its published or its local name, §5.5)
        tool_names = self.book.tool_names(rules_tool) if rx is None and hasattr(self.book, 'tool_names') \
            else [tool]
        local_tool = tool_names[-1] if rules_tool == tool else tool
        ok, _ = self._allowed('block_tool', {'net': net, 'peer': v.sender, 'tool': rules_tool,
                                             'tool_names': tool_names})
        if not ok:
            return no('tool')
        # 9: export rules for this peer and user, and the one name, one contract quarantine
        exported = {t['name'] for t in self.book.exports(v.sender)}
        if rules_tool not in exported:
            return no('export')
        if rx is not None:                               # re-export rules, not export rules (§16)
            ok, _ = self._allowed('reexport', {'net': net, 'peer': v.sender, 'tool': tool, 'user': user,
                                               'origin': rx_origin or None, 'source': rx.get('_source')})
        else:
            ok, _ = self._allowed('export', {'net': net, 'peer': v.sender, 'tool': rules_tool, 'user': user,
                                             'tool_names': tool_names})
        if not ok:
            return no('export')
        q = self.book.is_quarantined(rules_tool)
        if q:
            return no('contract_conflict', conflict={'tool': q.get('tool'), 'offers': q.get('offers') or []})
        # §15.6: the answer to this host's input request carries its requestState, bound to this net, the
        # sending participant and the user resolved again above; any other presenter is refused
        responses: Dict[str, Any] = {}
        mstate: Dict[str, Any] = {}
        mround, verified = 0, False
        if mrtr:
            from sajha.core.mcp_mrtr import validate_input_responses, verify_state
            try:
                if 'inputResponses' in msg['params'] and answers is None:
                    raise ValueError('inputResponses must be an object')
                responses = dict(validate_input_responses(answers))
                if request_state is not None:
                    pay = verify_state(request_state, method='tools/call', target=tool, arguments=arguments,
                                       user=mrtr_user(net, v.sender, user))
                    mstate = dict(pay.get('s') or {})
                    mround = int(pay.get('n') or 0)
                    responses = {**(pay.get('r') or {}), **responses}
                    verified = True
            except (ValueError, TypeError):              # RequestStateError is a ValueError
                return no('state_invalid')
        ctx = CallContext(net=net, peer=v.sender, user=user, tool=tool, trace_id=trace_id, traceparent=tp, hop=hop,
                          visited=visited, home=str(nmeta.get('home') or ''),
                          qualified_name=str(nmeta.get('qualified_name') or ''),
                          attempt=int(nmeta.get('attempt') or 1) if str(nmeta.get('attempt') or 1).isdigit() else 1,
                          key_id=str((user or {}).get('key_id') or ''), depth=depth,
                          relay={'Sajha-Net-User-Assertion': h['sajha-net-user-assertion']}
                          if h.get('sajha-net-user-assertion') else {}, reexport=rx, local_tool=local_tool,
                          input_responses=responses, mrtr_state=mstate, mrtr_round=mround, state_verified=verified,
                          era=era, stream=marker)
        # §15.6 tasks: a task-augmented call (the home declares the tasks extension and sets
        # _meta["io.sajha/net"].task = 1) runs steps 10-13 in a task held here, for the resolved user; the
        # answer is the task, at once, so neither the hop's deadline nor a restart of the home bounds the work
        if self.tasks is not None and wants_task(pmeta, nmeta) and marker is None:
            try:
                created = self.tasks.create(mrtr_user(net, v.sender, user), ctx, arguments)
            except OverflowError:
                return no('overloaded', 503, 30)
            self._log('net.host_call', v.sender, tool, trace_id, 'task', None, ctx, task_id=created.get('taskId'))
            result = dict(created, resultType='task', _meta={EXTENSION_ID: {'instance': me}})
            return self._respond(200, {'jsonrpc': '2.0', 'id': rid, 'result': result}, h, v.sender)
        # 10-13: from here a call may stream (§15.10): only when the home asked (the signed body's
        # _meta["io.sajha/net"].stream = 1) and accepts an event stream; every refusal above is one JSON answer
        want = isinstance(nmeta, dict) and nmeta.get('stream') == 1 and not isinstance(nmeta.get('stream'), bool)
        if want and self.streaming.enabled and sse.CONTENT_TYPE in h.get('accept', '').lower():
            token = pmeta.get('progressToken')
            if not isinstance(token, (str, int)) or isinstance(token, bool):
                token = None
            level = pmeta.get(LOG_LEVEL_KEY)
            hs = _HostStream(self, ctx, arguments, rid, h, token, level if isinstance(level, str) else None)
            out = httpsig.sign_response(self.node.signer, 200, {'content-type': sse.CONTENT_TYPE}, b'',
                                        httpsig.request_signature_bytes(h), net, me, v.sender, streamed=True,
                                        now=self.node.clock())
            out['cache-control'] = 'no-store'
            out['x-accel-buffering'] = 'no'
            return PeerResponse(200, out, b'', stream=hs, close=hs.close)
        tctx = ctx.tool_context()                # a JSON answer carries no events; nothing leaks to another context
        token = tctx.activate()
        try:
            msg, log = self._finish(ctx, arguments, rid)
        finally:
            tctx.deactivate(token)
        self._log(*log)
        return self._respond(200, msg, h, v.sender)

    def _admit(self, h: Dict[str, str], v, secure: bool, trace_id: str, nmeta: Any,
               no: Callable[..., PeerResponse], rx_origin: str = ''):
        """Steps 3 to 6 of §15.4 for a verified request (blocks on the sender, hops and loops, identity, the
        remote user's block), after the host's own draining and rate limit: ``(user, hop, visited, depth)``,
        or the refusal ``no`` made. Shared by ``tools/call`` and the task methods (§15.6)."""
        node = self.node
        net, me = node.net, node.name
        if self.draining:
            return no('draining', 503, 30)
        if not self._window(v.sender).take():
            return no('rate_limited', 429, 60)
        # 3: blocks on the sending participant
        ok, why = self._allowed('block_peer', {'net': net, 'peer': v.sender, 'direction': 'inbound'})
        if not ok:
            return no(why if why in ('instance', 'inbound') else 'inbound')
        # 4: hops and loops (§16)
        try:
            hop = int(sfv.parse_item(h.get('sajha-net-hop', ''))[0])
            visited = [str(x) for x, _p in sfv.parse_list(h.get('sajha-net-visited', ''))]
        except Exception:
            return no('hop_inconsistent')
        if hop > self.max_hops:
            return no('hop_limit')
        mine = {f'{net}/{me}'} | set(self.own_identities() or [])
        if any(x in mine for x in visited):
            return no('loop')
        if hop < 1 or len(visited) != hop or visited[-1] != f'{net}/{v.sender}':
            return no('hop_inconsistent')
        depth = nmeta.get('depth', 0) if isinstance(nmeta, dict) else 0
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
            return no('hop_inconsistent')
        if hop + depth > self.max_chain:
            return no('chain_limit')
        # 5: identity (§15.3, §15.5, §15.9)
        if 'authorization' in h or 'x-api-key' in h:
            return no('ambiguous_credentials')
        try:
            import inspect
            params = inspect.signature(self.identity.resolve).parameters
            offer = {'secure': secure, 'audience': rx_origin or me, 'hop': hop, 'visited': list(visited),
                     'trace_id': trace_id}
            if any(p.kind == p.VAR_KEYWORD for p in params.values()):
                kw = offer
            else:
                kw = {k: val for k, val in offer.items() if k in params}
            user = self.identity.resolve(h, v.sender, **kw)
        except NetError as e:
            return no(e.reason if e.reason in CODES else 'no_account')
        if user is None:
            ok, _ = self._allowed('service_call', {'net': net, 'peer': v.sender})
            if not ok:
                return no('anonymous')
        # 6: block on the remote user
        if user is not None:
            ok, _ = self._allowed('block_user', {'net': net, 'peer': v.sender, 'user': user})
            if not ok:
                return no('user')
        return user, hop, visited, depth

    def _initialize(self, msg: Dict[str, Any], v, h: Dict[str, str]) -> PeerResponse:
        """A signed 2025-11-25 ``initialize`` (§6.4): the answer (``capabilities.experimental["io.sajha/net"]``,
        CAP-02) with a new ``Mcp-Session-Id`` bound to this net and the sending participant."""
        rid = msg.get('id')
        if self.other is not None:
            answer = self.other(msg, v)
        else:
            answer = {'jsonrpc': '2.0', 'id': rid, 'result': {'protocolVersion': LEGACY, 'capabilities': {'tools': {}},
                                                              'serverInfo': {'name': self.node.name, 'version': ''}}}
        if not isinstance(answer.get('result'), dict):
            return self._respond(200, answer, h, v.sender)
        sid = secrets.token_urlsafe(24)
        self.node.kv.set(SESSION_KEY + sid, {'net': self.node.net, 'peer': v.sender, 'created': int(self.node.clock())},
                         ttl=self.session_ttl)
        self._log('net.host_session', v.sender, '', '', 'created', None)
        return self._respond(200, answer, h, v.sender, {'mcp-session-id': sid})

    def _task_method(self, msg: Dict[str, Any], v, h: Dict[str, str], rid: Any, secure: bool) -> PeerResponse:
        """``tasks/get``, ``tasks/update`` and ``tasks/cancel`` from a home (§15.6): signed requests whose user is
        resolved again (steps 1 to 6 of §15.4); a task is found only for the same net, sending participant and
        user that created it, so another member, or another user of the same home, gets ``Unknown taskId``."""
        net, me = self.node.net, self.node.name
        mth = msg['method']
        params = msg.get('params') if isinstance(msg.get('params'), dict) else {}
        pmeta = params.get('_meta') if isinstance(params.get('_meta'), dict) else {}
        trace_id = trace_of(h.get('traceparent') or pmeta.get('traceparent') or '') or ''
        task_id = params.get('taskId')

        def no(reason: str, status: int = 200, retry_after: Optional[int] = None, executed: bool = False, **extra):
            self._log('net.host_refused', v.sender, '', trace_id, reason, executed, method=mth)
            return self._err(rid, refusal(CODES.get(reason, RPC_AUTHORIZATION), reason, 'host', net, me, '', trace_id,
                                          executed=executed, **extra), h, v.sender, status, retry_after)
        admitted = self._admit(h, v, secure, trace_id, pmeta.get(EXTENSION_ID) or {}, no)
        if isinstance(admitted, PeerResponse):
            return admitted
        user = admitted[0]
        owner = mrtr_user(net, v.sender, user)
        if not isinstance(task_id, str) or not task_id:
            return self._respond(200, {'jsonrpc': '2.0', 'id': rid, 'error': {
                'code': RPC_INVALID_PARAMS, 'message': 'taskId must be a non-empty string'}}, h, v.sender)
        try:
            if mth == 'tasks/get':
                result = dict(self.tasks.get(owner, task_id), resultType='complete')
            elif mth == 'tasks/update':
                from sajha.core.mcp_mrtr import validate_input_responses
                try:
                    responses = dict(validate_input_responses(params.get('inputResponses')))
                except (ValueError, TypeError) as e:
                    return self._respond(200, {'jsonrpc': '2.0', 'id': rid, 'error': {
                        'code': RPC_INVALID_PARAMS, 'message': str(e)[:200]}}, h, v.sender)
                self.tasks.update(owner, task_id, responses)
                result = {}
            else:
                self.tasks.cancel(owner, task_id)
                result = {}
        except LookupError:
            self._log('net.host_task', v.sender, '', trace_id, 'unknown_task', None, method=mth, task_id=task_id)
            return self._respond(200, {'jsonrpc': '2.0', 'id': rid, 'error': {
                'code': RPC_INVALID_PARAMS, 'message': f'Unknown taskId: {task_id}'}}, h, v.sender)
        if mth != 'tasks/get':
            self._log('net.host_task', v.sender, '', trace_id, mth.split('/')[1], None, method=mth, task_id=task_id)
        return self._respond(200, {'jsonrpc': '2.0', 'id': rid, 'result': result}, h, v.sender)

    def run_task(self, ctx: CallContext, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Steps 10-12 of §15.4 inside a task held here (§15.6), in the tool context the caller activated: the
        result screened for residency, or :class:`HostRefusal`, or ``InputRequired`` (the task then waits for
        ``tasks/update``). Audited like a call."""
        net, me, tool = self.node.net, self.node.name, ctx.tool
        try:
            result = self.execute(ctx, arguments)
        except HostRefusal as e:
            self._log('net.host_refused', ctx.peer, tool, ctx.trace_id, e.reason, e.executed, ctx, task=True)
            raise
        d = _decide(self.rules, 'residency_result', {'net': net, 'host': me, 'peer': ctx.peer, 'tool': tool,
                                                      'user': ctx.user, 'result': result, 'trace_id': ctx.trace_id})
        if not d.allow:
            self._log('net.host_refused', ctx.peer, tool, ctx.trace_id, 'residency_result', True, ctx, task=True)
            raise HostRefusal('residency_result', executed=True)
        result = dict(d.value if isinstance(d.value, dict) else (result or {}))
        rm = dict((result.get('_meta') or {}).get(EXTENSION_ID) or {})
        rm.setdefault('instance', me)
        result['_meta'] = dict(result.get('_meta') or {}, **{EXTENSION_ID: rm})
        self.paths.add_chain(net, ctx.visited, me, tool)
        self._log('net.host_call', ctx.peer, tool, ctx.trace_id, 'error' if result.get('isError') else 'ok', True, ctx,
                  task=True)
        return result

    def _finish(self, ctx: CallContext, arguments: Dict[str, Any], rid: Any) -> Tuple[Dict[str, Any], tuple]:
        """Steps 10-13 of §15.4: the host's own access, policy and approvals, execution, residency of the
        result. Returns the JSON-RPC answer and the audit call (``_log`` arguments) for it."""
        net, me, tool, trace_id = self.node.net, self.node.name, ctx.tool, ctx.trace_id

        def no(reason: str, executed: bool = False, **extra):
            code = RPC_AUTHORIZATION if reason == 'contract_conflict' else CODES.get(reason, RPC_AUTHORIZATION)
            return ({'jsonrpc': '2.0', 'id': rid,
                     'error': refusal(code, reason, 'host', net, me, tool, trace_id, executed=executed, **extra)},
                    ('net.host_refused', ctx.peer, tool, trace_id, reason, executed))
        # 10, 11: the host's own access, policy and approvals; execution
        from sajha.core.mcp_mrtr import InputRequired, sign_state
        try:
            result = self.execute(ctx, arguments)
        except HostRefusal as e:
            return no(e.reason, executed=e.executed, **(getattr(e, 'extra', None) or {}))
        except InputRequired as ir:
            # §15.6: the tool needs its caller's input: the final answer is an input_required result with
            # this host's requestState (answers so far, the tool's state), bound to net, peer and user
            carried = {k: val for k, val in ctx.input_responses.items() if k not in ir.requests}
            state = sign_state(method='tools/call', target=tool, arguments=arguments,
                               user=mrtr_user(net, ctx.peer, ctx.user), responses=carried,
                               state={**ctx.mrtr_state, **ir.state}, round_no=ctx.mrtr_round + 1)
            result = {'resultType': 'input_required', 'inputRequests': dict(ir.requests), 'requestState': state,
                      '_meta': {EXTENSION_ID: {'instance': me}}}
            return ({'jsonrpc': '2.0', 'id': rid, 'result': result},
                    ('net.host_call', ctx.peer, tool, trace_id, 'input_required', True, ctx))
        # 12: residency of the result
        d = _decide(self.rules, 'residency_result', {'net': net, 'host': me, 'peer': ctx.peer, 'tool': tool,
                                                      'user': ctx.user, 'result': result, 'trace_id': trace_id})
        if not d.allow:
            return no('residency_result', executed=True)
        result = dict(d.value if isinstance(d.value, dict) else (result or {}))
        rm = dict((result.get('_meta') or {}).get(EXTENSION_ID) or {})
        rm.setdefault('instance', me)
        result['_meta'] = dict(result.get('_meta') or {}, **{EXTENSION_ID: rm})
        self.paths.add_chain(net, ctx.visited, me, tool)
        return ({'jsonrpc': '2.0', 'id': rid, 'result': result},
                ('net.host_call', ctx.peer, tool, trace_id, 'error' if result.get('isError') else 'ok', True, ctx))

    def _log(self, what: str, peer: str, tool: str, trace_id: str, outcome: str, executed: Optional[bool], ctx=None,
             **extra: Any) -> None:
        if self.audit is None:
            return
        try:
            d = {'net': self.node.net, 'peer': peer, 'tool': tool, 'trace_id': trace_id, 'outcome': outcome,
                 'executed': executed}
            d.update({k: val for k, val in extra.items() if val is not None})
            if ctx is not None:
                d.update(home=ctx.home, qualified_name=ctx.qualified_name, attempt=ctx.attempt, key_id=ctx.key_id,
                         user=(ctx.user or {}).get('name') if ctx.user else None,
                         identity=(ctx.user or {}).get('identity') if ctx.user else None,
                         mapping=(ctx.user or {}).get('mapping') if ctx.user else None,
                         hop=ctx.hop, visited=list(ctx.visited))
                if ctx.local_tool and ctx.local_tool != tool:
                    d['local_tool'] = ctx.local_tool              # §5.5: the published name is ``tool``
                if ctx.reexport is not None:
                    d['reexport'] = {'origin': ((ctx.reexport.get('_net') or {}).get('origin')),
                                     'source': (ctx.reexport.get('_source') or {}).get('qualified_name')}
            self.audit(what, d)
        except Exception as e:
            logger.debug(f'SAJHA Net audit {what}: {e}')


class _HostStream:
    """The body of a streamed forwarded call at the host (§8.9, §15.10): an iterator of SSE bytes.

    A worker thread runs steps 10-13 (:meth:`HostServer._finish`) with a
    :class:`~sajha.core.mcp_tool_context.ModernToolContext` active around ``execute``, so a registry tool's
    ``report_progress``/``report_log``, a re-exported call's relay and a federated tool's upstream events all
    arrive here. Iterating drains them: progress coalesced to one event per ``progress_min_interval_ms``
    (the last kept), each event signed into the stream's :class:`~sajha.net.httpsig.EventChain`, a heartbeat
    comment when nothing was written for ``heartbeat_seconds``, then the final message bound to the chain
    and signed. :meth:`close` before the final (the home closed the stream) cancels the call: the tool sees
    ``is_cancelled()``."""

    def __init__(self, host: HostServer, ctx: CallContext, arguments: Dict[str, Any], rid: Any, h: Dict[str, str],
                 progress_token: Any, log_level: Optional[str]):
        self.host, self.ctx, self.rid = host, ctx, rid
        self.settings = host.streaming
        self.signer = host.node.signer
        self.chain = httpsig.EventChain(httpsig.request_signature_bytes(h))
        self.nonce = httpsig.request_nonce(h)
        self.q: 'queue.Queue[Tuple[str, Any]]' = queue.Queue()
        self.tctx = ctx.tool_context(progress_token=progress_token, log_level=log_level, emit=self._emit)
        self._out: 'collections.deque[bytes]' = collections.deque()
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self._done = False
        self._pending: Optional[Dict[str, Any]] = None
        self.t0 = time.monotonic()
        self._last_write = self.t0
        self._last_progress = 0.0
        self.events = 0
        self.dropped = 0
        self.first_event_ms: Optional[int] = None
        # residency of streamed content (§15.10): a tool with result data classes, or one a residency rule
        # names, sends progress as numbers only and no log events (before anything is signed)
        d = _decide(host.rules, 'residency_events', {'net': host.node.net, 'host': host.node.name, 'peer': ctx.peer,
                                                     'tool': ctx.local_tool or ctx.tool, 'user': ctx.user,
                                                     'tool_names': [ctx.tool], 'trace_id': ctx.trace_id})
        self.numbers_only = not d.allow
        cv = contextvars.copy_context()
        threading.Thread(target=cv.run, args=(self._work, arguments), name='sajhanet-host-call', daemon=True).start()

    # ── the worker ───────────────────────────────────────────────────

    def _emit(self, message: Dict[str, Any]) -> None:
        if self.numbers_only:
            if message.get('method') != PROGRESS:
                return
            p = message.get('params') if isinstance(message.get('params'), dict) else {}
            message = dict(message, params={k: p[k] for k in ('progressToken', 'progress', 'total') if k in p})
        if not self._closed.is_set():
            self.q.put(('event', message))

    def _work(self, arguments: Dict[str, Any]) -> None:
        token = self.tctx.activate()
        try:
            msg, log = self.host._finish(self.ctx, arguments, self.rid)
        except Exception as e:                           # _finish turns the tool's own failures into results
            logger.warning(f'SAJHA Net: streamed call {self.ctx.tool}: {e}')
            msg = {'jsonrpc': '2.0', 'id': self.rid, 'error': {'code': -32603, 'message': 'the host failed the call'}}
            log = ('net.host_call', self.ctx.peer, self.ctx.tool, self.ctx.trace_id, 'error', None, self.ctx)
        finally:
            self.tctx.deactivate(token)
        self.q.put(('final', (msg, log)))

    # ── the body ─────────────────────────────────────────────────────

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        s = self.settings
        hb = max(0.05, float(s.heartbeat_seconds))
        gap = max(0.0, float(s.progress_min_interval_ms) / 1000.0)
        while True:
            if self._out:
                return self._out.popleft()
            if self._done or self._closed.is_set():
                raise StopIteration
            now = time.monotonic()
            wait = self._last_write + hb - now
            if self._pending is not None:
                wait = min(wait, self._last_progress + gap - now)
            try:
                kind, x = self.q.get(timeout=max(0.0, min(wait, 0.25)))
            except queue.Empty:
                now = time.monotonic()
                if self._pending is not None and now >= self._last_progress + gap:
                    self._flush()
                elif now - self._last_write >= hb:
                    self._out.append(sse.HEARTBEAT)
                    self._last_write = now
                continue
            if kind == 'event':
                if x.get('method') == PROGRESS:
                    self._pending = x
                    if time.monotonic() >= self._last_progress + gap:
                        self._flush()
                else:
                    self._flush()
                    self._write(x)
            elif kind == 'final':
                self._flush()
                self._final(*x)
            else:
                raise StopIteration

    def _flush(self) -> None:
        if self._pending is not None:
            p, self._pending = self._pending, None
            self._last_progress = time.monotonic()
            self._write(p)

    def _write(self, event: Dict[str, Any]) -> None:
        s = self.settings
        try:
            size = len(json.dumps(event, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))
        except (TypeError, ValueError):
            self.dropped += 1
            return
        if self.chain.seq >= s.max_events or size + 512 > s.max_event_bytes:
            self.dropped += 1                            # over this stream's limits: dropped, never sent
            return
        signed = self.chain.sign_event(self.signer, event)
        self.events += 1
        if self.first_event_ms is None:
            self.first_event_ms = int((time.monotonic() - self.t0) * 1000)
        self._out.append(sse.encode(signed))
        self._last_write = time.monotonic()

    def _final(self, msg: Dict[str, Any], log: tuple) -> None:
        with self._lock:
            if self._closed.is_set():
                return
            self._done = True
        final = httpsig.sign_message(self.signer, self.chain.close(msg), self.nonce)
        self._out.append(sse.encode(final))
        self._audit(log)

    def _audit(self, log: tuple) -> None:
        self.host._log(*log, streamed=True, events=self.events, transcript=self.chain.transcript,
                       first_event_ms=self.first_event_ms, dropped=self.dropped or None)

    def close(self) -> None:
        """The home closed the stream (or the transport ended it): cancel the call if it still runs."""
        with self._lock:
            if self._done or self._closed.is_set():
                return
            self._closed.set()
        self.tctx.cancel()
        self.q.put(('close', None))
        self._audit(('net.host_call', self.ctx.peer, self.ctx.tool, self.ctx.trace_id, 'cancelled', None, self.ctx))
