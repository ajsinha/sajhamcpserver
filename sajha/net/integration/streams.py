# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
Streaming tools across SAJHA Net (docs/architecture/Streaming Tools.md §15; protocol §15.11; Roadmap L63).

A stream stays where its data is. The **host** keeps the event log, the subscription, the source lease and
the cursor secret, as for a local caller; the **home** keeps only a small record saying "this handle of this
user is a subscription on that host" and forwards every read to that one host as an ordinary signed call.
Nothing here relays events as a long-lived stream: each read is one bounded forwarded call.

* **Offer (host).** A streaming tool is offered only while ``sajhanet.streams.serve`` is on, only to a peer
  that lists the feature flag ``streams``, and only when an export rule with ``streams: true`` names it by its
  exact name (a pattern never exports a stream). :meth:`NetStreams.offer` writes the stream offer into the
  tool's ``_meta["io.sajha/net"].stream``: the modes offered to that peer (raw ``events`` only with
  ``raw_events: true`` on the rule), the classified-stream policy (``redact`` or ``digest_only`` from the
  rule; otherwise a classified stream is not offered), whether watches may be armed, the longest wait.
  The shared ``sajha_stream_*`` tools are never exported.
* **Open (home).** Calling the proxy of a remote streaming tool (:meth:`NetStreams.open_remote`) forwards the
  call with ``_meta["io.sajha/net"].subscribe = {handle}``: the home issues the handle (``sn_...``) and pins it
  to the host that answered. The host's cursor is wrapped in the home's signed envelope (:func:`wrap`),
  bound to the home user and the handle, so a forged or foreign cursor is refused without a hop.
* **Continue (home).** ``sajha_stream_read`` and ``sajha_stream_close`` with a remote handle go to the pinned
  host by the streaming tool's qualified name (import rules, blocks and residency apply to it; no fallback),
  as a call of the shared tool with ``_meta["io.sajha/net"].continues = {subscription, handle}``. A waiting
  read uses the forwarded call's signed event stream (heartbeats and progress, then the result), its wait
  clamped below the hop's deadline; both sides cap waiting reads. ``sajha_stream_list`` answers from the
  home's records with no hop. When the host has left, is blocked, or has withdrawn or quarantined the tool,
  the stream ends with the reason and a suggested ``start`` for opening it again; an unreachable host fails
  the read retryably and the handle stays valid.
* **Serve (host).** :meth:`NetStreams.admit` (from :class:`~sajha.net.routing.HostServer`, before steps 8 and
  9 of §15.4) checks the marker: the subscription must be held for this net, sending instance and resolved
  user (``<net>/<peer>/<user>``, never mixed with local subscriptions) and the home's handle; otherwise
  ``stream_unknown``, ``stream_closed`` or ``stream_misaddressed``. Steps 8 and 9 then apply to the streaming
  tool. :meth:`NetStreams.host_call` (step 10) applies the stream rule again, refuses the test admin key
  (``sajhanet.streams.allow_test_admin_key``), caps subscriptions per sending instance and per user (lower for
  guests), and runs the shared tool under the stream service's net binding
  (:func:`sajha.streams.service.bind_net`): the owner, the modes, redaction, shorter lifetimes, the wait.
* **Watches** are armed and evaluated at the host under the net binding (not by guests, not on classified
  streams, and without hand-off at the host unless ``sajhanet.streams.watches.host_handoff``). The home
  follows them with one signed ``sajha_stream_watch {action: list}`` call per host and owner every
  ``sajhanet.streams.watches.follow_interval_seconds`` (:meth:`NetStreams.follow_once`) and runs any workflow
  hand-off itself, as the home user.
* **Audit** on both sides is linked by each call's trace id, the pair of handles (home handle, host
  subscription) recorded at both ends, and the transcript digest the host returns with every read and at
  close (``net.stream`` records, :func:`~sajha.net.integration.authz.linked_audit`).

Everything is off by default (``sajhanet.streams.serve`` and ``.consume``); with both off, today's guard holds:
no stream tool in any catalog and every stream call forwarded from another instance refused.

Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
import weakref
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from sajha.net import EXTENSION_ID
from sajha.net.routing import MODERN, HostRefusal, mrtr_user

logger = logging.getLogger(__name__)

FEATURE = 'streams'
READ, CLOSE, LIST, WATCH = 'sajha_stream_read', 'sajha_stream_close', 'sajha_stream_list', 'sajha_stream_watch'
HANDLE = 'sn_'                   # a remote subscription's handle at the home
WATCH_ID = 'wn_'                 # a remote watch's id at the home
SUB_KEY = 'stream:h:'            # home records (in the net's state store namespace)
WATCH_KEY = 'stream:hw:'
FIRES_KEY = 'stream:hwf:'
FOLLOW_KEY = 'stream:hfollow'
MODES = ('state', 'digest', 'events')
CLASSIFIED = ('refuse', 'redact', 'digest_only')
READ_ARGS = ('mode', 'max_events', 'max_rows', 'max_bytes', 'filter', 'fields', 'order_by', 'window_seconds',
             'since', 'wait_ms')
WATCH_ARGS = ('arguments', 'condition', 'max_fires', 'cooldown_seconds', 'ttl_seconds', 'label')
BROKER_KINDS = ('kafka', 'pulsar', 'activemq', 'broker')
ENVELOPE = 'n1'
_GRACE = 300


# ── settings (sajhanet.streams.*) ───────────────────────────────────

@dataclass
class NetStreamSettings:
    serve: bool = False                      # offer streaming tools to peers (host)
    consume: bool = False                    # use other instances' streaming tools; lists the ``streams`` flag (home)
    modes: List[str] = field(default_factory=lambda: list(MODES))   # ceiling; raw events need raw_events on the rule
    classified: str = 'refuse'               # refuse | redact | digest_only (a rule's ``classified`` wins)
    max_per_instance: int = 50               # host: open subscriptions per sending instance
    max_per_user: int = 5                    # host and home: per user
    max_per_guest: int = 1                   # host: per guest user (map_roles)
    max_waiting_reads_per_instance: int = 4  # host: waiting reads at once per sending instance
    max_waiting_reads: int = 8               # home: waiting remote reads at once
    max_wait_ms: int = 10000                 # longest wait of one read across a net (below the hop's deadline)
    idle_seconds: int = 300                  # shorter than streams.ttl.subscription_idle_seconds
    max_seconds: int = 3600                  # shorter than streams.ttl.subscription_max_seconds
    watches: bool = False                    # arm watches across the net (host and home)
    host_handoff: bool = False               # host: a watch armed from another instance may start a workflow here
    follow_interval_seconds: float = 15.0    # home: how often it asks each host about its watches
    allow_test_admin_key: bool = False       # host: open streams under the test admin key (development only)


def load_settings() -> NetStreamSettings:
    from sajha.net.integration.config import _bool, _g, _num
    d = NetStreamSettings()

    def i(key: str, default: int, floor: int = 0) -> int:
        return max(floor, int(_num(_g(f'streams.{key}', default), default)))
    modes = _g('streams.modes', ','.join(d.modes))
    modes = modes if isinstance(modes, list) else str(modes).split(',')
    classified = str(_g('streams.classified', d.classified)).strip().lower()
    return NetStreamSettings(
        serve=_bool(_g('streams.serve', 'false'), False),
        consume=_bool(_g('streams.consume', 'false'), False),
        modes=[m for m in (str(x).strip() for x in modes) if m in MODES],
        classified=classified if classified in CLASSIFIED else 'refuse',
        max_per_instance=i('limits.max_per_instance', d.max_per_instance, 1),
        max_per_user=i('limits.max_per_user', d.max_per_user, 1),
        max_per_guest=i('limits.max_per_guest', d.max_per_guest, 0),
        max_waiting_reads_per_instance=i('limits.max_waiting_reads_per_instance', d.max_waiting_reads_per_instance),
        max_waiting_reads=i('limits.max_waiting_reads', d.max_waiting_reads),
        max_wait_ms=i('max_wait_ms', d.max_wait_ms),
        idle_seconds=i('ttl.subscription_idle_seconds', d.idle_seconds, 10),
        max_seconds=i('ttl.subscription_max_seconds', d.max_seconds, 10),
        watches=_bool(_g('streams.watches.enabled', 'false'), False),
        host_handoff=_bool(_g('streams.watches.host_handoff', 'false'), False),
        follow_interval_seconds=max(1.0, _num(_g('streams.watches.follow_interval_seconds',
                                                 d.follow_interval_seconds), d.follow_interval_seconds)),
        allow_test_admin_key=_bool(_g('streams.allow_test_admin_key', 'false'), False))


# ── helpers ─────────────────────────────────────────────────────────

def is_streaming(tool: Any) -> bool:
    """A streaming tool (a ``stream`` block that is not a shared tool's role)."""
    cfg = getattr(tool, 'config', None)
    block = cfg.get('stream') if isinstance(cfg, dict) else None
    return isinstance(block, dict) and not block.get('shared')


def _list(v: Any) -> List[str]:
    from sajha.net.integration.authz import _list as lst
    return lst(v)


def _truthy(v: Any) -> bool:
    from sajha.core.config import parse_bool
    return parse_bool(v, False) if not isinstance(v, bool) else v


def stream_rule(rules: List[Dict[str, Any]], peer: Optional[str], tool_names: List[str],
                roles: Optional[List[str]]) -> Optional[Dict[str, Any]]:
    """The export rule that exports a streaming tool known by ``tool_names`` to ``peer`` (None: any peer) for a
    user with ``roles`` (None: catalog time): it carries ``streams: true`` and names the tool exactly. A
    pattern (``*``, ``quakes_*``) never exports a stream, and neither does a rule without ``streams``."""
    from sajha.net.integration.authz import _any, _roles_ok
    for r in rules or []:
        if not isinstance(r, dict) or not _truthy(r.get('streams')):
            continue
        if not any(n in _list(r.get('tools')) for n in tool_names if n):
            continue
        to = r.get('to_instances')
        if to is not None and not _list(to):
            continue
        if peer is not None and not _any(peer, _list(to) or ['*']):
            continue
        if not _roles_ok(roles, r.get('for_roles')):
            continue
        return r
    return None


def event_marks(tool: Any) -> Dict[str, List[str]]:
    """The data-class marks of a streaming tool's events: its result classes (declared ``data_classes.results``,
    operator configuration, ``outputSchema`` marks) and the marks of its ``stream.event_schema``."""
    from sajha.net import residency as R
    from sajha.net.integration.residency import classes_of_tool
    try:
        marks = classes_of_tool(tool).results
    except Exception:
        marks = {}
    block = (getattr(tool, 'config', None) or {}).get('stream') or {}
    return R.merge_marks(marks, R.schema_marks(block.get('event_schema')))


def _local_modes(block: Dict[str, Any]) -> List[str]:
    from sajha.streams import settings
    declared = [m for m in (block.get('modes') or ['digest', 'events']) if m in MODES]
    if not block.get('key_field'):
        declared = [m for m in declared if m != 'state']
    return [m for m in declared if settings.get(f'modes.{m}')]


def offer_base(tool: Any) -> Dict[str, Any]:
    """A streaming tool's stream offer before the per-peer rule (NativeCatalog, ``_net.stream``)."""
    block = tool.config['stream']
    out: Dict[str, Any] = {'modes': _local_modes(block), 'key_arguments': [str(k) for k in block.get('key') or []]}
    if block.get('default_mode') in MODES:
        out['default_mode'] = block['default_mode']
    if event_marks(tool):
        out['_classified'] = True
    return out


def _payload(result: Any) -> Optional[Dict[str, Any]]:
    """A tool result's value: ``structuredContent``, else its first text block parsed as JSON."""
    if not isinstance(result, dict):
        return None
    if isinstance(result.get('structuredContent'), dict):
        return dict(result['structuredContent'])
    for b in result.get('content') or []:
        if isinstance(b, dict) and b.get('type') == 'text':
            try:
                v = json.loads(b.get('text') or '')
            except (TypeError, ValueError):
                return None
            return v if isinstance(v, dict) else None
    return None


def _with_payload(result: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(result)
    out['content'] = [{'type': 'text', 'text': json.dumps(payload, indent=2, ensure_ascii=False, default=str)}]
    out['structuredContent'] = payload
    return out


def _text(result: Dict[str, Any]) -> str:
    for b in (result or {}).get('content') or []:
        if isinstance(b, dict) and b.get('type') == 'text':
            return str(b.get('text') or '')
    return 'the call failed'


def _refusal(result: Dict[str, Any]) -> Dict[str, Any]:
    return (((result or {}).get('_meta') or {}).get(EXTENSION_ID) or {}).get('refusal') or {}


def _stream_error(msg: str):
    from sajha.streams.service import StreamError
    return StreamError(msg)


def _service():
    from sajha.streams.service import get_service
    return get_service()


def _audit(event: str, details: Dict[str, Any], actor: str) -> None:
    from sajha.net.integration.authz import linked_audit
    linked_audit(event, details, actor=actor)


# ── the home's cursor envelope ──────────────────────────────────────

def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def _key() -> bytes:
    from sajha.streams.cursor import _secret
    return hmac.new(_secret(), b'sajha/net/streams/envelope/v1', hashlib.sha256).digest()


def wrap(handle: str, owner: str, host_cursor: Any) -> str:
    """The host's cursor in the home's signed envelope, bound to the home user and the home handle. It protects
    integrity, not secrecy (the host's cursor is readable inside it)."""
    body = _b64e(json.dumps({'h': handle, 'o': owner, 'c': host_cursor, 'x': int(time.time())},
                            separators=(',', ':'), sort_keys=True).encode('utf-8'))
    mac = hmac.new(_key(), f'{ENVELOPE}.{body}'.encode('ascii'), hashlib.sha256).digest()
    return f'{ENVELOPE}.{body}.{_b64e(mac)}'


def unwrap(token: Any, handle: str, owner: str) -> Any:
    """The host's cursor inside a home envelope, or :class:`~sajha.streams.service.StreamError` (never a hop)."""
    if not isinstance(token, str) or len(token) > 8192 or token.count('.') != 2:
        raise _stream_error('the cursor is malformed')
    prefix, body, mac = token.split('.')
    if prefix != ENVELOPE:
        raise _stream_error('the cursor is not a cursor of this stream')
    try:
        given = _b64d(mac)
        payload = json.loads(_b64d(body))
    except Exception:
        raise _stream_error('the cursor is malformed')
    expected = hmac.new(_key(), f'{prefix}.{body}'.encode('ascii', 'replace'), hashlib.sha256).digest()
    if not hmac.compare_digest(given, expected):
        raise _stream_error('the cursor failed integrity verification')
    if payload.get('o') != owner:
        raise _stream_error('the cursor belongs to another caller')
    if payload.get('h') != handle:
        raise _stream_error('the cursor belongs to another subscription')
    return payload.get('c')


# ── the host hook (sajha/net/routing.py HostServer.streams) ─────────

class _HostHook:
    def __init__(self, ns: 'NetStreams', net: str):
        self.ns = ns
        self.net = net

    def admit(self, peer: str, user: Optional[Dict[str, Any]], tool: str, nmeta: Dict[str, Any],
              arguments: Dict[str, Any], era: str) -> Dict[str, Any]:
        return self.ns.admit(self.net, peer, user, tool, nmeta, arguments, era)


# ── the service part ────────────────────────────────────────────────

_instances: 'weakref.WeakSet[NetStreams]' = weakref.WeakSet()


class NetStreams:
    """Streams across the nets of one :class:`~sajha.net.integration.catalogs.NetCatalogs` (see the module)."""

    def __init__(self, catalogs):
        self.catalogs = catalogs
        self.override: Optional[NetStreamSettings] = None        # tests: fixed settings for this instance
        self._lock = threading.Lock()
        self._host_waiting: Dict[str, int] = {}
        self._home_waiting = 0
        self._last_follow = 0.0
        _instances.add(self)

    @property
    def settings(self) -> NetStreamSettings:
        return self.override if self.override is not None else load_settings()

    def hook(self, net: str) -> _HostHook:
        return _HostHook(self, net)

    def attach(self, net: str, node, book) -> None:
        """List the ``streams`` feature (consume on) and install the per-peer stream offer on the catalog."""
        if self.settings.consume and FEATURE not in node.extra_features:
            node.extra_features.append(FEATURE)
        book.offer = lambda peer, raw, net=net: self.offer(net, peer, raw)
        book.offer_version = lambda net=net: self.offer_version(net)

    def offer_version(self, net: str) -> str:
        """What the stream offers depend on besides the tools (the digest changes with it, so peers pull again)."""
        s = self.settings
        rules = [r for r in self.export_rules(net) if isinstance(r, dict) and _truthy(r.get('streams'))]
        raw = json.dumps([s.serve, s.watches, s.modes, s.classified, s.max_wait_ms, rules], sort_keys=True, default=str)
        return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]

    # ── rules ──────────────────────────────────────────────────────

    def export_rules(self, net: str) -> List[Dict[str, Any]]:
        a = getattr(self.catalogs.svc, 'authz', None)
        st = (getattr(a, 'nets', None) or {}).get(net) if a is not None else None
        s = getattr(st, 'settings', None)
        if s is not None and hasattr(s, 'export'):
            return list(s.export or [])
        from sajha.net.integration.authz import settings_for
        return list(settings_for(net).export or [])

    def _rule_for(self, net: str, peer: Optional[str], names: List[str],
                  roles: Optional[List[str]]) -> Optional[Dict[str, Any]]:
        return stream_rule(self.export_rules(net), peer, names, roles)

    def offered_modes(self, base_modes: List[str], rule: Dict[str, Any], classified: Optional[str]) -> List[str]:
        s = self.settings
        modes = [m for m in base_modes if m in s.modes and (m != 'events' or _truthy(rule.get('raw_events')))]
        if classified == 'digest_only':
            modes = [m for m in modes if m == 'digest']
        return modes

    def _classified_policy(self, rule: Dict[str, Any]) -> str:
        p = str(rule.get('classified') or self.settings.classified).strip().lower()
        return p if p in CLASSIFIED else 'refuse'

    def offer(self, net: str, peer: Optional[str], raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The tool as offered to ``peer`` (None: any peer), with its stream offer, or None: not offered."""
        s = self.settings
        if not s.serve:
            return None
        book = self.catalogs.books.get(net)
        if book is None:
            return None
        if peer is not None:
            m = book.node.member(peer)
            if FEATURE not in (((m or {}).get('record') or {}).get('features') or []):
                return None                        # an instance that does not list ``streams`` never sees one
        names = book.tool_names(raw['name'])
        rule = self._rule_for(net, peer, names, None)
        if rule is None:
            return None
        base = dict((raw.get('_net') or {}).get('stream') or {})
        classified = None
        if base.pop('_classified', False):
            classified = self._classified_policy(rule)
            if classified == 'refuse':
                return None
        modes = self.offered_modes(base.get('modes') or [], rule, classified)
        if not modes:
            return None
        offer = dict(base, modes=modes, watches=bool(s.watches and classified is None),
                     max_wait_ms=int(s.max_wait_ms))
        if offer.get('default_mode') not in modes:
            offer.pop('default_mode', None)
        if classified:
            offer['classified'] = classified
        return dict(raw, _net=dict(raw.get('_net') or {}, stream=offer))

    # ── host: admission (before steps 8 and 9) ─────────────────────

    def admit(self, net: str, peer: str, user: Optional[Dict[str, Any]], tool: str, nmeta: Dict[str, Any],
              arguments: Dict[str, Any], era: str) -> Dict[str, Any]:
        s = self.settings
        if not s.serve:
            raise HostRefusal('stream_unknown')
        if era != MODERN:
            raise HostRefusal('unsupported_version')          # defined for 2026-07-28 hops only
        book = self.catalogs.books.get(net)
        reg = self.catalogs.registry
        if book is None or reg is None:
            raise HostRefusal('stream_unknown')
        owner = mrtr_user(net, peer, user)
        if 'subscribe' in nmeta:
            sub = nmeta.get('subscribe')
            handle = sub.get('handle') if isinstance(sub, dict) else None
            if not isinstance(handle, str) or not handle.startswith(HANDLE) or len(handle) > 64:
                raise HostRefusal('stream_misaddressed')
            local = book.local_name(tool)
            if not local or not is_streaming(reg.get_tool(local)):
                raise HostRefusal('stream_misaddressed')
            return {'kind': 'open', 'handle': handle, 'tool': local, 'published': tool}
        cont = nmeta.get('continues')
        if not isinstance(cont, dict):
            raise HostRefusal('stream_misaddressed')
        from sajha.streams.service import K
        store = _service().store
        if 'subscription' in cont:
            sid = cont.get('subscription')
            if tool not in (READ, CLOSE) or not isinstance(sid, str) or arguments.get('stream_id') != sid:
                raise HostRefusal('stream_misaddressed')
            rec = store.get(K.sub(sid)) if sid.startswith('st_') and len(sid) <= 64 else None
            if not isinstance(rec, dict) or rec.get('owner') != owner:
                raise HostRefusal('stream_unknown')           # another instance or user: as if it did not exist
            if (rec.get('net') or {}).get('home_handle') != cont.get('handle'):
                raise HostRefusal('stream_misaddressed')
            if rec.get('closed'):
                store.delete(K.sub(sid))
                raise HostRefusal('stream_closed', detail=str(rec['closed'])[:300])
            pub = book.published_name(rec['tool']) or rec['tool']
            return {'kind': 'read' if tool == READ else 'close', 'sub': sid, 'tool': rec['tool'], 'published': pub,
                    'handle': cont.get('handle')}
        if 'watch' in cont:
            w = cont.get('watch')
            action = arguments.get('action') or 'create'
            if tool != WATCH or not isinstance(w, str):
                raise HostRefusal('stream_misaddressed')
            if w in ('new', '*'):
                if (w == 'new') != (action == 'create') or (w == '*' and action != 'list'):
                    raise HostRefusal('stream_misaddressed')
                pub = str(arguments.get('tool') if w == 'new' else cont.get('tool') or '')
                local = book.local_name(pub) if pub else None
                if not local or not is_streaming(reg.get_tool(local)):
                    raise HostRefusal('export')
                return {'kind': 'watch', 'action': action, 'tool': local, 'published': pub}
            if action not in ('get', 'pause', 'resume', 'delete') or arguments.get('watch_id') != w:
                raise HostRefusal('stream_misaddressed')
            from sajha.streams.watches import K as WK
            rec = store.get(WK(w)) if w.startswith('sw_') and len(w) <= 64 else None
            if not isinstance(rec, dict) or rec.get('owner') != owner:
                raise HostRefusal('stream_unknown')
            pub = book.published_name(rec['tool']) or rec['tool']
            return {'kind': 'watch', 'action': action, 'tool': rec['tool'], 'published': pub, 'watch': w}
        raise HostRefusal('stream_misaddressed')

    # ── host: the call (step 10) ───────────────────────────────────

    def _binding(self, ctx, stool, rule: Dict[str, Any], marker: Dict[str, Any]) -> Dict[str, Any]:
        from sajha.net import residency as R
        s = self.settings
        marks = event_marks(stool)
        classified, redact = None, None
        if marks:
            classified = self._classified_policy(rule)
            if classified == 'refuse':
                raise HostRefusal('residency_result', detail='this stream carries classified data and is not '
                                                             'offered across the net')
            if classified == 'redact':
                if R.WHOLE in marks:
                    raise HostRefusal('residency_result', detail='the whole event is classified; it cannot be '
                                                                 'redacted field by field')
                redact = (lambda data, m=marks: R.redact_fields(data, m, ['*'])[0])
        modes = self.offered_modes(_local_modes(stool.config['stream']), rule, classified)
        if not modes:
            raise HostRefusal('export', detail='no read mode of this stream is offered to you across the net')
        user = ctx.user or {}
        return {'owner': mrtr_user(ctx.net, ctx.peer, ctx.user), 'modes': modes, 'redact': redact,
                'classified': classified, 'idle_seconds': s.idle_seconds, 'max_seconds': s.max_seconds,
                'max_wait_ms': s.max_wait_ms,
                'watches': bool(s.watches and not user.get('guest') and not marks),
                'record': {'net': ctx.net, 'peer': ctx.peer, 'user': str(user.get('name') or user.get('user_id') or ''),
                           'local_user': str(user.get('user_id') or ''), 'guest': bool(user.get('guest')),
                           'home_handle': str(marker.get('handle') or ''), 'trace_id': ctx.trace_id}}

    def host_call(self, ctx, arguments: Dict[str, Any], tool) -> Dict[str, Any]:
        """Steps 10 and 11 of §15.4 for a stream call admitted by :meth:`admit`."""
        m = ctx.stream
        s = self.settings
        if m is None:
            raise HostRefusal('stream_misaddressed')          # a streaming tool opened without ``subscribe``
        if not s.serve:
            raise HostRefusal('export')
        if ctx.era != MODERN:
            raise HostRefusal('unsupported_version')
        user = ctx.user
        if not user:
            raise HostRefusal('anonymous')                    # a stream is owned by a resolved user
        if user.get('test_admin_key') and not s.allow_test_admin_key:
            raise HostRefusal('access', detail='streams are not opened under the test admin key here')
        reg = self.catalogs.registry
        stool = reg.get_tool(m['tool']) if reg is not None else None
        book = self.catalogs.books.get(ctx.net)
        if not is_streaming(stool) or book is None or tool is None:
            raise HostRefusal('export')
        names = list(dict.fromkeys(book.tool_names(m['published']) + [m['tool']]))
        rule = self._rule_for(ctx.net, ctx.peer, names, list(user.get('roles') or []))
        if rule is None:
            raise HostRefusal('export')
        binding = self._binding(ctx, stool, rule, m)
        kind = m['kind']
        args = dict(arguments or {})
        if kind == 'open':
            self._check_open(ctx, stool, args, binding)
        elif kind == 'watch':
            if not binding['watches']:
                raise HostRefusal('access', detail='watches on this stream are not offered to you across the net')
            if m['action'] == 'create':
                if args.get('workflow') and not s.host_handoff:
                    raise HostRefusal('policy', detail='a watch armed from another instance does not start a '
                                                       'workflow here; the home hands off')
                args['tool'] = m['tool']
        held = False
        if kind == 'read' and int(args.get('wait_ms') or 0) > 0:
            with self._lock:
                n = self._host_waiting.get(ctx.peer, 0)
                if n >= s.max_waiting_reads_per_instance:
                    args['wait_ms'] = 0                       # over the cap: answer at once
                else:
                    self._host_waiting[ctx.peer] = n + 1
                    held = True
        from sajha.streams.service import bind_net, unbind_net
        token = bind_net(binding)
        try:
            result = self.catalogs.execute_tool(ctx, args, tool, local_name=m['tool'])
        finally:
            unbind_net(token)
            if held:
                with self._lock:
                    self._host_waiting[ctx.peer] = max(0, self._host_waiting.get(ctx.peer, 1) - 1)
        return self._host_after(ctx, m, binding, result)

    def _check_open(self, ctx, stool, args: Dict[str, Any], binding: Dict[str, Any]) -> None:
        from sajha.streams import topics
        from sajha.streams.service import K, StreamError, topic_for
        s = self.settings
        block = stool.config['stream']
        kind = str((block.get('source') or {}).get('type') or '')
        if kind in BROKER_KINDS or (stool.config.get('connector') or {}).get('connection'):
            try:
                topic = topic_for(stool.name, block, args)
            except StreamError as e:
                raise HostRefusal('export', detail=str(e)[:300])
            if not topics.materialized(topic.base):               # owner decision 6: no peek reads for peers
                raise HostRefusal('export', detail='a broker topic is offered to other instances only while it '
                                                   'is materialized here')
        prefix = f'{ctx.net}/{ctx.peer}/'
        subs = [r for _, r in _service().store.scan(K.sub())
                if isinstance(r, dict) and not r.get('closed') and str(r.get('owner') or '').startswith(prefix)]
        if len(subs) >= s.max_per_instance:
            raise HostRefusal('policy', detail='this instance has as many streams open here as it may '
                                               '(sajhanet.streams.limits.max_per_instance)')
        guest = bool((ctx.user or {}).get('guest'))
        cap = s.max_per_guest if guest else s.max_per_user
        if sum(1 for r in subs if r.get('owner') == binding['owner']) >= cap:
            raise HostRefusal('policy', detail='you have as many streams open here as you may '
                                               f'(sajhanet.streams.limits.max_per_{"guest" if guest else "user"})')

    def _host_after(self, ctx, m: Dict[str, Any], binding: Dict[str, Any], result: Dict[str, Any]) -> Dict[str, Any]:
        """The transcript digest with every read and at open; the linked audit record."""
        payload = _payload(result) if not (result or {}).get('isError') else None
        if payload is None:
            return result
        sid = payload.get('stream_id') if m['kind'] == 'open' else m.get('sub')
        transcript = ''
        if m['kind'] in ('open', 'read') and isinstance(sid, str):
            from sajha.streams.service import K
            rec = _service().store.get(K.sub(sid))
            transcript = str((rec or {}).get('transcript') or '')
            payload['transcript_digest'] = transcript
        elif m['kind'] == 'close':
            transcript = str((payload.get('totals') or {}).get('transcript_digest') or '')
        if m['kind'] != 'watch' or m.get('action') != 'list':
            _audit('net.stream', {'side': 'host', 'action': m['kind'] if m['kind'] != 'watch' else
                                  f'watch.{m.get("action")}', 'net': ctx.net, 'peer': ctx.peer,
                                  'tool': m['tool'], 'trace_id': ctx.trace_id, 'home_handle': m.get('handle'),
                                  'subscription': sid if m['kind'] != 'watch' else None,
                                  'watch': m.get('watch') or (payload.get('watch_id') if m['kind'] == 'watch' else None),
                                  'transcript': transcript or None, 'user': binding['record']['user'],
                                  'outcome': 'ok'}, binding['owner'])
        return _with_payload(result, payload)

    # ── home: finding records ──────────────────────────────────────

    def _router(self):
        r = self.catalogs.router
        if r is None:
            raise _stream_error('SAJHA Net is not running here')
        return r

    def _find(self, key: str, rid: Any) -> Tuple[Optional[Dict[str, Any]], Any]:
        if not isinstance(rid, str) or len(rid) > 64:
            return None, None
        for book in list(self.catalogs.books.values()):
            rec = book.kv.get(key + rid)
            if isinstance(rec, dict):
                return rec, book
        return None, None

    def records(self, key: str = SUB_KEY, owner: Optional[str] = None) -> List[Tuple[Dict[str, Any], Any]]:
        out = []
        for book in list(self.catalogs.books.values()):
            for _, rec in book.kv.scan(key):
                if isinstance(rec, dict) and (owner is None or rec.get('owner') == owner):
                    out.append((rec, book))
        return out

    @staticmethod
    def _caller():
        from sajha.observability.caller import current
        return current()

    @staticmethod
    def _user() -> Dict[str, Any]:
        from sajha.net.integration.catalogs import _caller_user
        return _caller_user()

    def _ended(self, net: str, host: str, qualified: str) -> Optional[str]:
        """Why a stream on ``host`` has ended (``host_left``, ``blocked``, ``tool_withdrawn``, ``quarantined``),
        ``retry`` when the host is only unreachable now, or None."""
        book = self.catalogs.books.get(net)
        if book is None:
            return 'host_left'
        m = book.node.member(host)
        if m is None or m.get('state') == 'left':
            return 'host_left'
        try:
            d = self._router().rules.decide('block_peer', {'net': net, 'peer': host, 'direction': 'outbound'})
            if not d.allow:
                return 'blocked'
        except Exception:
            pass
        row = next((r for r in book.rows() if r['qualified_name'] == qualified), None)
        if row is None:
            return 'retry' if m.get('state') in ('dead', 'suspect') else 'tool_withdrawn'
        state = row.get('state')
        if state == 'unavailable':
            return 'retry'
        if state == 'quarantined':
            return 'quarantined'
        if state == 'blocked':
            return 'blocked'
        if state != 'active':
            return 'tool_withdrawn'
        return None

    def _governed(self, qualified: str) -> None:
        """The home re-checks access and policy on every read (import rules, blocks and residency apply on the
        forwarded call itself)."""
        caller = self._caller()
        if caller.can_execute(qualified) is False:
            raise _stream_error(f'you may no longer call {qualified}')
        proxy = self.catalogs._proxies.get(qualified)
        if proxy is None:
            return
        try:
            from sajha.policy import get_engine
            from sajha.policy.context import source as _source
            if get_engine().denies(proxy, _source()) is not None:
                raise _stream_error(f'policy now denies {qualified}')
        except ValueError:
            raise
        except Exception:
            pass

    def _hop_wait(self, requested: Any) -> int:
        """A waiting read's wait: at most ``sajhanet.streams.max_wait_ms`` and below the hop's deadline."""
        try:
            w = max(0, int(requested or 0))
        except (TypeError, ValueError):
            w = 0
        r = self._router()
        deadline = min(float(r.default_timeout), float(r.peer.timeout_seconds))
        return max(0, min(w, int(self.settings.max_wait_ms), int(deadline * 1000) - 2000))

    def _call(self, qualified: str, args: Dict[str, Any], user: Dict[str, Any], net_meta: Dict[str, Any],
              as_tool: Optional[str] = None) -> Dict[str, Any]:
        from sajha.core import inner_calls
        from sajha.net.integration.catalogs import stream_hooks
        from sajha.observability import tracing
        try:
            tp = tracing.current_traceparent()
        except Exception:
            tp = None
        hop_in, depth = inner_calls.outgoing()
        return self._router().call(qualified, args, user=user, traceparent=tp, hop_in=hop_in, depth=depth,
                                   net_meta=net_meta, as_tool=as_tool,
                                   **stream_hooks(self.catalogs._event_rule(qualified, user)))

    # ── home: open ─────────────────────────────────────────────────

    def open_remote(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """The proxy of a remote streaming tool was called: open the stream at a host and pin the handle."""
        s = self.settings
        user = self._user()

        def error(text: str) -> Dict[str, Any]:
            return {'content': [{'type': 'text', 'text': text}], 'isError': True}
        if not s.consume:
            return error(f'{name} is a stream of another instance; using one is switched off here '
                         f'(sajhanet.streams.consume)')
        if not user.get('authenticated'):
            return error('a stream of another instance needs a signed-in user')
        mine = self.records(SUB_KEY, user['user_id'])
        if len(mine) >= s.max_per_user:
            return error(f'you have {len(mine)} streams of other instances open, the most allowed '
                         f'(sajhanet.streams.limits.max_per_user); close one with sajha_stream_close')
        handle = HANDLE + secrets.token_urlsafe(12)
        out = self._call(name, dict(arguments or {}), user, {'subscribe': {'handle': handle}})
        if not isinstance(out, dict) or out.get('isError'):
            return out
        meta = (out.get('_meta') or {}).get(EXTENSION_ID) or {}
        net, host, qn = str(meta.get('net') or ''), str(meta.get('instance') or ''), str(meta.get('qualified_name') or '')
        book = self.catalogs.books.get(net)
        payload = _payload(out)
        if book is None or not payload or not isinstance(payload.get('stream_id'), str):
            return out
        arrived = self.catalogs._arrived(name, out, user)          # this server's residency on arrival
        if arrived.get('isError'):
            self._close_at_host(qn, payload['stream_id'], handle, user)
            return arrived
        payload = _payload(arrived) or payload
        now = time.time()
        expires = min(float(payload.get('expires_at') or now + s.idle_seconds), now + s.idle_seconds)
        rec = {'id': handle, 'owner': user['user_id'], 'user': _safe_user(user), 'net': net, 'host': host,
               'qualified_name': qn, 'opened_as': name, 'host_tool': str((self.catalogs._proxies.get(qn).meta
                                                                          if self.catalogs._proxies.get(qn) else {}
                                                                          ).get('host_tool') or ''),
               'host_subscription': payload['stream_id'], 'mode': payload.get('mode'), 'created': now,
               'last_read': now, 'expires_max': now + s.max_seconds, 'reads': 0, 'as_of': payload.get('as_of') or now,
               'transcript': payload.get('transcript_digest') or '', 'trace_id': meta.get('trace_id')}
        book.kv.set(SUB_KEY + handle, rec, ttl=s.idle_seconds + _GRACE)
        payload.update(stream_id=handle, cursor=wrap(handle, user['user_id'], payload.get('cursor')),
                       origin={'net': net, 'instance': host}, expires_at=int(expires),
                       read_with='sajha_stream_read', close_with='sajha_stream_close')
        _audit('net.stream', {'side': 'home', 'action': 'open', 'net': net, 'host': host, 'tool': qn,
                              'trace_id': meta.get('trace_id'), 'home_handle': handle,
                              'subscription': rec['host_subscription'], 'transcript': rec['transcript'] or None,
                              'outcome': 'ok'}, user['user_id'])
        return _with_payload(arrived, payload)

    # ── home: read, close, list ────────────────────────────────────

    def _own(self, handle: Any) -> Tuple[Dict[str, Any], Any]:
        rec, book = self._find(SUB_KEY, handle)
        if rec is None or rec.get('owner') != self._caller().user_id:
            raise _stream_error('unknown or expired stream_id; open the stream again')
        return rec, book

    def _end(self, rec: Dict[str, Any], book, reason: str) -> Dict[str, Any]:
        book.kv.delete(SUB_KEY + rec['id'])
        _audit('net.stream', {'side': 'home', 'action': 'ended', 'net': rec['net'], 'host': rec['host'],
                              'tool': rec['qualified_name'], 'home_handle': rec['id'],
                              'subscription': rec.get('host_subscription'), 'reason': reason,
                              'transcript': rec.get('transcript') or None, 'outcome': reason}, rec['owner'])
        return {'stream_id': rec['id'], 'ended': True, 'end_reason': reason, 'stop_reason': 'ended',
                'suggested_start': {'time': int(float(rec.get('as_of') or time.time()))},
                'reopen_with': rec.get('opened_as') or rec['qualified_name'],
                'how': 'Open the stream again (by its plain name another host may serve it) with this start to '
                       'continue from where this one stopped.'}

    def read_remote(self, args: Dict[str, Any]) -> Dict[str, Any]:
        s = self.settings
        handle = args.get('stream_id')
        rec, book = self._own(handle)
        host_cursor = unwrap(args.get('cursor'), handle, rec['owner'])      # forged or foreign: no hop
        if time.time() > float(rec.get('expires_max') or 0):
            self._close_at_host(rec['qualified_name'], rec['host_subscription'], handle, rec.get('user') or {})
            return self._end(rec, book, 'ttl')
        why = self._ended(rec['net'], rec['host'], rec['qualified_name'])
        if why == 'retry':
            raise _stream_error(f'{rec["host"]} cannot be reached now; the stream is kept, read it again later '
                                f'(retryable)')
        if why:
            return self._end(rec, book, why)
        self._governed(rec['qualified_name'])
        fwd = {k: args[k] for k in READ_ARGS if k in args and args[k] is not None}
        fwd.update(stream_id=rec['host_subscription'], cursor=host_cursor)
        held = False
        if fwd.get('wait_ms'):
            fwd['wait_ms'] = self._hop_wait(fwd['wait_ms'])
            with self._lock:
                if self._home_waiting >= s.max_waiting_reads:
                    fwd['wait_ms'] = 0
                elif fwd['wait_ms']:
                    self._home_waiting += 1
                    held = True
        user = self._user()
        try:
            out = self._call(rec['qualified_name'], fwd, user,
                             {'continues': {'subscription': rec['host_subscription'], 'handle': handle}}, READ)
        finally:
            if held:
                with self._lock:
                    self._home_waiting = max(0, self._home_waiting - 1)
        if out.get('isError'):
            reason = _refusal(out).get('reason')
            if reason in ('stream_unknown', 'stream_closed'):
                return self._end(rec, book, 'closed_at_host' if reason == 'stream_closed' else 'expired_at_host')
            raise _stream_error(_text(out))
        meta = (out.get('_meta') or {}).get(EXTENSION_ID) or {}
        out = self.catalogs._arrived(rec['qualified_name'], out, user)
        if out.get('isError'):
            raise _stream_error(_text(out))
        payload = _payload(out)
        if payload is None:
            raise _stream_error('the host\'s answer could not be read')
        payload.update(stream_id=handle, cursor=wrap(handle, rec['owner'], payload.get('cursor')),
                       origin={'net': rec['net'], 'instance': rec['host']})
        transcript = str(payload.get('transcript_digest') or '')
        now = time.time()

        def fn(cur):
            if not isinstance(cur, dict):
                return None
            return dict(cur, last_read=now, reads=int(cur.get('reads') or 0) + 1,
                        as_of=payload.get('as_of') or now, transcript=transcript or cur.get('transcript') or '')
        book.kv.update(SUB_KEY + handle, fn, ttl=s.idle_seconds + _GRACE)
        _audit('net.stream', {'side': 'home', 'action': 'read', 'net': rec['net'], 'host': rec['host'],
                              'tool': rec['qualified_name'], 'trace_id': meta.get('trace_id'), 'home_handle': handle,
                              'subscription': rec['host_subscription'], 'transcript': transcript or None,
                              'outcome': 'ok'}, rec['owner'])
        return payload

    def _close_at_host(self, qualified: str, sub: str, handle: str, user: Dict[str, Any]) -> Dict[str, Any]:
        try:
            out = self._call(qualified, {'stream_id': sub}, dict(user or {}),
                             {'continues': {'subscription': sub, 'handle': handle}}, CLOSE)
        except Exception as e:
            logger.debug(f'SAJHA Net streams: close at host: {e}')
            return {}
        return (_payload(out) or {}) if not out.get('isError') else {}

    def close_remote(self, args: Dict[str, Any]) -> Dict[str, Any]:
        handle = args.get('stream_id')
        rec, book = self._own(handle)
        answer = self._close_at_host(rec['qualified_name'], rec['host_subscription'], handle, self._user())
        book.kv.delete(SUB_KEY + handle)
        totals = dict(answer.get('totals') or {})
        _audit('net.stream', {'side': 'home', 'action': 'close', 'net': rec['net'], 'host': rec['host'],
                              'tool': rec['qualified_name'], 'home_handle': handle,
                              'subscription': rec['host_subscription'],
                              'transcript': totals.get('transcript_digest') or rec.get('transcript') or None,
                              'outcome': 'ok' if answer else 'closed_here'}, rec['owner'])
        return {'closed': True, 'stream_id': handle, 'totals': totals, 'origin': {'net': rec['net'],
                                                                                  'instance': rec['host']}}

    def list_remote(self) -> List[Dict[str, Any]]:
        me = self._caller().user_id
        out = []
        for rec, _ in self.records(SUB_KEY, me):
            out.append({'id': rec['id'], 'tool': rec['qualified_name'], 'mode': rec.get('mode'),
                        'created': rec.get('created'), 'last_read': rec.get('last_read'), 'reads': rec.get('reads'),
                        'expires_max': rec.get('expires_max'), 'origin': {'net': rec['net'], 'instance': rec['host']}})
        return out

    # ── home: watches ──────────────────────────────────────────────

    def watch_create(self, args: Dict[str, Any]) -> Dict[str, Any]:
        from sajha.streams import settings as local
        s = self.settings
        if not (s.consume and s.watches):
            raise _stream_error('watches on streams of other instances are switched off here '
                                '(sajhanet.streams.watches.enabled)')
        name = str(args.get('tool') or '')
        user = self._user()
        res = self._router().resolve(name, user)
        if not res.candidates:
            raise _stream_error(f'{name} is not available to you now')
        c = res.candidates[0]                                    # pinned to one host
        proxy = self.catalogs._proxies.get(c.qualified_name)
        if not ((proxy.meta.get('stream') or {}) if proxy is not None else {}).get('watches'):
            raise _stream_error(f'{c.host} does not offer watches on {name} to this server')
        workflow = args.get('workflow')
        if workflow:
            if not local.get('watches.workflow_handoff'):
                raise _stream_error('starting a workflow from a watch is switched off (streams.watches.workflow_handoff)')
            if not isinstance(workflow, dict) or not workflow.get('name'):
                raise _stream_error('workflow: {name, input?} is required to start a workflow')
        mine = self.records(WATCH_KEY, user['user_id'])
        if len(mine) >= local.get('watches.max_per_user'):
            raise _stream_error(f'you have {len(mine)} watches, the most allowed (streams.watches.max_per_user)')
        fwd = {k: args[k] for k in WATCH_ARGS if k in args}
        fwd.update(action='create', tool=c.host_tool)
        out = self._call(c.qualified_name, fwd, user, {'continues': {'watch': 'new'}}, WATCH)
        if out.get('isError'):
            raise _stream_error(_text(out))
        meta = (out.get('_meta') or {}).get(EXTENSION_ID) or {}
        payload = _payload(self.catalogs._arrived(c.qualified_name, out, user)) or {}
        if not isinstance(payload.get('watch_id'), str):
            raise _stream_error('the host\'s answer could not be read')
        now = time.time()
        wid = WATCH_ID + secrets.token_urlsafe(10)
        book = c.book
        rec = {'id': wid, 'owner': user['user_id'], 'user': _safe_user(user), 'net': c.net, 'host': c.host,
               'qualified_name': c.qualified_name, 'host_tool': c.host_tool, 'host_watch': payload['watch_id'],
               'state': payload.get('state') or 'armed', 'created': now,
               'expires': float(payload.get('expires_at') or now + 3600), 'fires': 0, 'seen': 0,
               'workflow': workflow or None, 'label': str(args.get('label') or '')[:200],
               'condition': args.get('condition'), 'trace_id': meta.get('trace_id')}
        book.kv.set(WATCH_KEY + wid, rec, ttl=max(60.0, rec['expires'] - now) + 3600)
        _audit('net.stream', {'side': 'home', 'action': 'watch.create', 'net': c.net, 'host': c.host,
                              'tool': c.qualified_name, 'trace_id': meta.get('trace_id'), 'home_watch': wid,
                              'watch': payload['watch_id'], 'outcome': 'ok'}, user['user_id'])
        from sajha.streams.watches import URI
        return {'watch_id': wid, 'state': rec['state'], 'expires_at': int(rec['expires']), 'resource': URI + wid,
                'origin': {'net': c.net, 'instance': c.host},
                'how': f'The watch is evaluated at {c.host}; this server asks about it every '
                       f'{int(s.follow_interval_seconds)} s. Poll with sajha_stream_watch {{action: "get", watch_id}}.'}

    def view_watch(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        out = {k: rec.get(k) for k in ('id', 'label', 'state', 'condition', 'fires', 'created', 'expires', 'ended')}
        out.update(tool=rec.get('qualified_name'), origin={'net': rec.get('net'), 'instance': rec.get('host')},
                   workflow=(rec.get('workflow') or {}).get('name'), last_fire=rec.get('last_fire'))
        return out

    def watch_action(self, args: Dict[str, Any]) -> Dict[str, Any]:
        wid = args.get('watch_id')
        rec, book = self._find(WATCH_KEY, wid)
        if rec is None or rec.get('owner') != self._caller().user_id:
            raise _stream_error('unknown watch_id')
        action = args.get('action') or 'get'
        if action == 'get':
            return dict(self.view_watch(rec), recent_fires=list(book.kv.get(FIRES_KEY + wid) or [])[-5:])
        if action not in ('pause', 'resume', 'delete'):
            raise _stream_error('action must be create, list, get, pause, resume or delete')
        out = {}
        if not rec.get('ended'):
            out = self._call(rec['qualified_name'], {'action': action, 'watch_id': rec['host_watch']}, self._user(),
                             {'continues': {'watch': rec['host_watch']}}, WATCH)
            if out.get('isError') and action != 'delete':
                raise _stream_error(_text(out))
        if action == 'delete':
            book.kv.delete(WATCH_KEY + wid)
            book.kv.delete(FIRES_KEY + wid)
        else:
            book.kv.update(WATCH_KEY + wid, lambda c: dict(c, state='paused' if action == 'pause' else 'armed')
                           if isinstance(c, dict) else None)
        _audit('net.stream', {'side': 'home', 'action': f'watch.{action}', 'net': rec['net'], 'host': rec['host'],
                              'tool': rec['qualified_name'], 'home_watch': wid, 'watch': rec['host_watch'],
                              'outcome': 'ok' if not out.get('isError') else 'host_refused'}, rec['owner'])
        return {'watch_id': wid, 'action': action, 'done': True}

    def list_watches(self) -> List[Dict[str, Any]]:
        me = self._caller().user_id
        return [self.view_watch(rec) for rec, _ in self.records(WATCH_KEY, me)]

    def maybe_follow(self) -> None:
        """Called from the net's agent loop: follow the watches once per follow interval (one worker)."""
        s = self.settings
        if not (s.consume and s.watches) or time.time() - self._last_follow < s.follow_interval_seconds:
            return
        self._last_follow = time.time()
        books = list(self.catalogs.books.values())
        if not books or not books[0].kv.add(FOLLOW_KEY, 1, ttl=max(1.0, s.follow_interval_seconds * 0.8)):
            return
        try:
            self.follow_once()
        except Exception as e:
            logger.warning(f'SAJHA Net streams: following watches failed: {e}')

    def follow_once(self) -> int:
        """One signed ``sajha_stream_watch {action: list}`` per host and owner; new fires recorded here, handed
        off here as the home user, and announced on the watch's resource. Returns the fires seen."""
        groups: Dict[Tuple[str, str, str], List[Tuple[Dict[str, Any], Any]]] = {}
        for rec, book in self.records(WATCH_KEY):
            if rec.get('ended'):
                continue
            groups.setdefault((rec['net'], rec['host'], rec['owner']), []).append((rec, book))
        seen = 0
        for (net, host, owner), items in groups.items():
            first = items[0][0]
            why = self._ended(net, host, first['qualified_name'])
            if why == 'retry':
                continue
            if why:
                for rec, book in items:
                    self._end_watch(rec, book, why)
                continue
            user = dict(first.get('user') or {'user_id': owner, 'authenticated': True})
            from sajha.observability.caller import Caller, reset, set_caller
            token = set_caller(Caller(owner, '', tuple(user.get('roles') or ()), 'sajhanet-follow', None,
                                      bool(user.get('is_admin'))))
            try:
                out = self._call(first['qualified_name'], {'action': 'list'}, user,
                                 {'continues': {'watch': '*', 'tool': first['host_tool']}}, WATCH)
            finally:
                reset(token)
            if out.get('isError'):
                logger.info(f'SAJHA Net streams: {host} did not answer about watches: {_text(out)[:200]}')
                continue
            listed = {w.get('id'): w for w in (_payload(out) or {}).get('watches') or [] if isinstance(w, dict)}
            for rec, book in items:
                w = listed.get(rec['host_watch'])
                if w is None:
                    self._end_watch(rec, book, 'gone_at_host')
                    continue
                seen += self._new_fires(rec, book, w)
        return seen

    def _new_fires(self, rec: Dict[str, Any], book, w: Dict[str, Any]) -> int:
        fires = int(w.get('fires') or 0)
        before = int(rec.get('seen') or 0)
        new = [f for f in (w.get('recent_fires') or []) if isinstance(f, dict) and int(f.get('n') or 0) > before]
        if fires <= before and not new:
            if w.get('state') != rec.get('state'):
                book.kv.update(WATCH_KEY + rec['id'], lambda c: dict(c, state=w.get('state')) if isinstance(c, dict)
                               else None)
            return 0
        if not new and fires > before:                   # more fired than the host's recent history holds
            new = [{'n': fires, 'at': w.get('last_fire'), 'hit': None}]
        from sajha.streams import settings as local
        entries = []
        for f in new:
            entry = {'n': int(f.get('n') or 0), 'at': f.get('at'), 'hit': f.get('hit'), 'host': rec['host']}
            if rec.get('workflow') and local.get('watches.workflow_handoff'):
                entry['workflow'] = _start_workflow(rec, entry['n'], f.get('hit'))    # the home hands off
            entries.append(entry)
        hist = local.get('watches.fire_history')
        book.kv.update(FIRES_KEY + rec['id'], lambda cur: ((cur if isinstance(cur, list) else []) + entries)[-hist:],
                       ttl=max(60.0, float(rec.get('expires') or 0) - time.time()) + 3600)
        book.kv.update(WATCH_KEY + rec['id'], lambda c: dict(c, seen=max(fires, before), fires=fires,
                                                               state=w.get('state'), last_fire=w.get('last_fire'))
                       if isinstance(c, dict) else None)
        for e in entries:
            _audit('net.stream', {'side': 'home', 'action': 'watch.fire', 'net': rec['net'], 'host': rec['host'],
                                  'tool': rec['qualified_name'], 'home_watch': rec['id'], 'watch': rec['host_watch'],
                                  'fire': e['n'], 'workflow': e.get('workflow'), 'outcome': 'ok'}, rec['owner'])
        try:
            from sajha.core.change_bus import RESOURCE_UPDATED, get_change_bus
            from sajha.streams.watches import URI
            get_change_bus().publish(RESOURCE_UPDATED, URI + rec['id'])
        except Exception as e:
            logger.debug(f'SAJHA Net streams: watch hint: {e}')
        return len(entries)

    def _end_watch(self, rec: Dict[str, Any], book, reason: str) -> None:
        book.kv.update(WATCH_KEY + rec['id'], lambda c: dict(c, state='ended', ended=reason)
                       if isinstance(c, dict) else None)
        _audit('net.stream', {'side': 'home', 'action': 'watch.ended', 'net': rec['net'], 'host': rec['host'],
                              'tool': rec['qualified_name'], 'home_watch': rec['id'], 'watch': rec.get('host_watch'),
                              'reason': reason, 'outcome': reason}, rec['owner'])

    # ── the console ────────────────────────────────────────────────

    def admin_remote(self) -> List[Dict[str, Any]]:
        """Remote handles held here (the Streams > Subscriptions page)."""
        out = []
        for rec, _ in self.records(SUB_KEY):
            out.append({k: rec.get(k) for k in ('id', 'owner', 'net', 'host', 'qualified_name', 'host_subscription',
                                                 'mode', 'created', 'last_read', 'reads', 'expires_max')})
        return sorted(out, key=lambda r: r.get('created') or 0)


def _safe_user(user: Dict[str, Any]) -> Dict[str, Any]:
    """What the home keeps of a user to call on their behalf later (the watch follower): never a key."""
    return {k: user.get(k) for k in ('user_id', 'roles', 'is_admin', 'auth_type', 'api_key_name', 'authenticated')}


def _start_workflow(rec: Dict[str, Any], n: int, hit: Any) -> Dict[str, Any]:
    """A watch fire handed off at the home, as the home user (idempotent per fire)."""
    try:
        from sajha.workflows.service import get_service as _wf
        svc = _wf()
        if svc is None:
            raise RuntimeError('workflows are not running here')
        wf = rec['workflow']
        payload = dict(wf.get('input') or {}, watch={'id': rec['id'], 'fire': n, 'host': rec['host'],
                                                      'tool': rec['qualified_name'], 'hit': hit})
        run = svc.start_run(wf['name'], payload, trigger_type='event', trigger_id=rec['id'],
                            trigger_detail={'stream_watch': rec['id'], 'fire': n, 'host': rec['host']},
                            started_by=rec.get('owner'), idempotency_key=f'stream-watch:{rec["id"]}:{n}')
        rid = run.get('id') if isinstance(run, dict) else getattr(run, 'id', None)
        return {'name': wf['name'], 'run_id': rid}
    except Exception as e:
        logger.warning(f'SAJHA Net watch {rec["id"]}: workflow not started: {e}')
        return {'name': (rec.get('workflow') or {}).get('name'), 'error': str(e)[:300]}


# ── the shared stream tools at the home (sajha/streams/tool.py) ─────

def _owner_of(key: str, rid: Any) -> Optional['NetStreams']:
    for ns in list(_instances):
        rec, _ = ns._find(key, rid)
        if rec is not None:
            return ns
    return None


def _proxy_owner(name: Any) -> Optional['NetStreams']:
    if not isinstance(name, str) or not name:
        return None
    for ns in list(_instances):
        p = ns.catalogs._proxies.get(name)
        if p is not None and isinstance(p.meta.get('stream'), dict):
            return ns
    return None


def dispatch(role: str, args: Dict[str, Any]) -> Optional[Any]:
    """A shared stream tool's call when it concerns a stream of another instance (a remote handle, a remote
    watch, or a watch on a remote streaming tool); None: a local call. Never while serving a forwarded call."""
    from sajha.streams.service import net_binding
    if net_binding() is not None:
        return None
    sid, wid = args.get('stream_id'), args.get('watch_id')
    if role in ('read', 'close', 'sql') and isinstance(sid, str) and sid.startswith(HANDLE):
        if role == 'sql':
            raise _stream_error('SQL over a stream of another instance is not offered; read it instead')
        ns = _owner_of(SUB_KEY, sid)
        if ns is None:
            raise _stream_error('unknown or expired stream_id; open the stream again')
        return ns.read_remote(args) if role == 'read' else ns.close_remote(args)
    if role == 'watch':
        action = args.get('action') or 'create'
        if isinstance(wid, str) and wid.startswith(WATCH_ID):
            ns = _owner_of(WATCH_KEY, wid)
            if ns is None:
                raise _stream_error('unknown watch_id')
            return ns.watch_action(args)
        if action == 'create':
            ns = _proxy_owner(args.get('tool'))
            if ns is not None:
                return ns.watch_create(args)
    return None


def remote_subscriptions() -> List[Dict[str, Any]]:
    """The caller's subscriptions held at other instances (``sajha_stream_list``; no hop)."""
    from sajha.streams.service import net_binding
    if net_binding() is not None:
        return []
    out: List[Dict[str, Any]] = []
    for ns in list(_instances):
        out.extend(ns.list_remote())
    return out


def remote_watches() -> List[Dict[str, Any]]:
    from sajha.streams.service import net_binding
    if net_binding() is not None:
        return []
    out: List[Dict[str, Any]] = []
    for ns in list(_instances):
        out.extend(ns.list_watches())
    return out


def admin_remote() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for ns in list(_instances):
        out.extend(ns.admin_remote())
    return out
