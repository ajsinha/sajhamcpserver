"""
SAJHA MCP Server — the ActiveMQ broker driver: ActiveMQ Classic (5.x, 6.x) and ActiveMQ Artemis.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

The ``activemq`` kind of Data Connectors (docs/architecture/Streaming Tools.md §16.5). Topics are read
over STOMP (``stomp.py``) on both brokers; Classic queues are browsed over STOMP; Artemis queues are
browsed over AMQP 1.0 (``python-qpid-proton``). Both libraries are imported only here, and only when a
connection is used.

SAJHA observes; it does not process. Nothing here consumes from a queue, creates a durable
subscription, or acknowledges in a way that removes a message:

* **Topics**: a non-durable subscription SAJHA owns (``ack: auto`` on that subscription only), from now.
  Classic's retroactive consumers (``activemq.retroactive``) are an opt-in per topic
  (``retroactive_topics``), for brokers whose recovery policy keeps recent messages.
* **Queues**: browsed, never consumed. Classic: a STOMP subscription with ``browser: true``. Artemis: an
  AMQP receiver in "copy" distribution mode, which Artemis serves as a browser, never settled. A queue
  stream re-browses while someone reads (at most every ``browse_interval_seconds``) and emits message
  ids it has not emitted; it is peek only.
* **Selectors** (``stream.source.selector``) are checked against a small grammar
  (sajha/streams/brokers/jms_selector.py) and pushed to the broker in their canonical form.
* **Management** (Jolokia on Classic, the Artemis management API, which is Jolokia too) is optional and
  used read-only (``read`` and ``search``; never ``exec`` or ``write``): with it, listing shows every
  destination the allowlist lets through, with depth and consumer and enqueue counts; without it,
  listing shows the destinations the allowlist names literally.

A destination is ``topic/<name>`` or ``queue/<name>`` (or the URI ``activemq://queue/<name>``); the
allowlist (``allow.topics``) matches that typed name, so ``queue/orders.*`` allows browsing those
queues and nothing else.
"""

from __future__ import annotations

import collections
import hashlib
import json
import re
import ssl
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from sajha.streams.brokers import register_broker
from sajha.streams.brokers.base import (BrokerDriver, BrokerError, BrokerReader, Capabilities, Destination, Option,
                                        Profile, QueueReader, RawMessage, ReaderError, Subscription, as_bool, as_list,
                                        check_options, parse_destination)
from sajha.streams.brokers.decoding import DECODING_OPTIONS, check_decoding

MODULE, PIP = 'stomp', 'stomp.py'
AMQP_MODULE, AMQP_PIP = 'proton', 'python-qpid-proton'
STOMP_PORT, AMQP_PORT = 61613, 5672
_TIMEOUT = 10.0
#: Java serialization's stream magic: an ObjectMessage body, which is never deserialized
JAVA_SERIALIZED = b'\xac\xed\x00\x05'
#: STOMP frame headers that are plumbing, not message headers or properties
_FRAME_HEADERS = {'subscription', 'ack', 'content-length', 'message-id', 'destination', 'browser', 'timestamp',
                  'redelivered', 'content-type'}
#: internal destinations never listed (advisories, management, MQTT sessions)
_INTERNAL = ('activemq.', '$sys.')
_WILDCARD = re.compile(r'[*>#]')

PROFILES = (
    Profile('plain', 'No TLS (a local or private network)', {'tls': False}),
    Profile('tls', 'TLS: the broker certificate and host name are verified', {'tls': True},
            help='tls_ca_file names the CA bundle when the broker certificate is not publicly trusted.'),
    Profile('mtls', 'Mutual TLS: a client certificate and key', {'tls': True},
            needs=('tls_cert_file', 'tls_key_file'),
            help='The key file is a path on the server (a mounted secret); tls_key_password when it is encrypted.'),
)

OPTIONS = (
    Option('servers', 'list', required=True, label='STOMP servers',
           help='host:port, ... of the brokers\' STOMP acceptors (port 61613 by default), tried in order: a failover list.'),
    Option('flavor', 'choice', default='auto', choices=('auto', 'classic', 'artemis'),
           help='ActiveMQ Classic or Artemis; auto reads it from the broker\'s STOMP CONNECTED frame.'),
    Option('user', group='auth', help='The STOMP user (read-only rights are enough).'),
    Option('password', secret=True, group='auth', help='The STOMP password, as a reference.'),
    Option('vhost', help='The STOMP host header (a virtual host), when the broker needs one.'),
    Option('heartbeat_ms', 'integer', default=10000,
           help='STOMP heart-beats both ways, in milliseconds (0: none). A broker that falls silent for '
                'longer is treated as gone, and the reader reconnects.'),
    Option('auth_profile', 'choice', choices=tuple(p.name for p in PROFILES), group='auth',
           help='Sets tls and says which options a profile needs.'),
    Option('tls', 'boolean', default=False, group='tls', help='Connect with TLS (STOMP, AMQP and management).'),
    Option('tls_ca_file', 'path', group='tls', help='CA bundle (PEM) to verify the brokers.'),
    Option('tls_cert_file', 'path', group='tls', help='Client certificate (PEM), for mutual TLS.'),
    Option('tls_key_file', 'path', group='tls', help='Client key (PEM), for mutual TLS: a path on the server.'),
    Option('tls_key_password', secret=True, group='tls'),
    Option('tls_verify', 'boolean', default=True, group='tls',
           help='Verify the broker certificate and its host name (the default). false turns both off.'),
    Option('management_url', group='management', label='Management URL',
           help='Jolokia: http://host:8161/api/jolokia (Classic) or http://host:8161/console/jolokia (Artemis). '
                'Optional; used read-only, for listing every destination with its depth and counts.'),
    Option('management_user', group='management', help='A read-only management user.'),
    Option('management_password', secret=True, group='management'),
    Option('broker_name', group='management', help='The broker name in management (empty: any).'),
    Option('amqp_servers', 'list', group='connection', label='AMQP servers',
           help='Artemis only: host:port, ... of the AMQP acceptors used to browse queues (empty: the STOMP hosts '
                'on port 5672).'),
    *DECODING_OPTIONS,
    Option('headers', 'boolean', default=True, group='reading', help='Put message headers and properties on events.'),
    Option('start', group='reading',
           help='Topics start now (an ActiveMQ topic has no history; another start is treated as now and said so, '
                'unless the topic is retroactive). Queues: now (skip what is waiting), earliest (all of it), '
                'last:N, or time:T (filtered by message time).'),
    Option('retroactive_topics', 'list', group='reading',
           help='Topic globs subscribed with activemq.retroactive (Classic): the broker replays what its '
                'subscription recovery policy keeps. Off by default.'),
    Option('prefetch', 'integer', default=1000, group='reading',
           help='How many messages the broker sends ahead (Classic activemq.prefetchSize).'),
    Option('queue_capacity', 'integer', default=10000, group='reading',
           help='Messages held between the broker and the stream; beyond it the oldest are dropped and counted.'),
    Option('browse_interval_seconds', 'integer', default=5, group='reading',
           help='A queue stream re-browses at most this often while someone reads.'),
    Option('browse_max_messages', 'integer', default=1000, group='reading',
           help='The most messages one browse reads from a queue.'),
    Option('seen_ids_max', 'integer', default=50000, group='reading',
           help='The most message ids a queue stream remembers so as not to emit a message twice.'),
)


# ── client libraries ───────────────────────────────────────────────────

def _missing(pip: str, what: str):
    from sajha.connectors.drivers import DriverMissing
    return DriverMissing(f'{what} need the {pip} package (pip install {pip})')


def _stomp():
    try:
        import stomp
        return stomp
    except ImportError:
        raise _missing(PIP, 'activemq connections')


def _proton():
    try:
        import proton
        import proton.reactor  # noqa: F401
        import proton.utils  # noqa: F401
        return proton
    except ImportError:
        raise _missing(AMQP_PIP, 'Artemis queue browsing')


# ── options ────────────────────────────────────────────────────────────

def _opt(conn: Any, name: str) -> Any:
    return ActiveMQDriver.option(conn, name)


def _int_opt(conn: Any, name: str) -> int:
    try:
        return int(_opt(conn, name))
    except (TypeError, ValueError):
        return int(next(o.default for o in OPTIONS if o.name == name))


def _secret(conn: Any, name: str) -> str:
    ref = conn.secrets.get(name)
    if not ref:
        return ''
    from sajha.federation.security import secrets
    value = secrets().resolve(ref) or ''
    if not value:
        raise BrokerError(f'{conn.id}: secrets.{name}: the reference resolves to nothing')
    return value


def _hosts(values: Any, default_port: int) -> List[Tuple[str, int]]:
    out = []
    for v in as_list(values):
        v = re.sub(r'^[a-z+]+://', '', v.strip()).strip('/')
        host, _, port = v.rpartition(':') if ':' in v else (v, '', '')
        if not host:
            host, port = v, ''
        try:
            out.append((host.strip('[]'), int(port) if port else default_port))
        except ValueError:
            raise BrokerError(f'{v}: host:port expected')
    return out


def _tls_on(conn: Any) -> bool:
    prof = next((p for p in PROFILES if p.name == conn.options.get('auth_profile')), None)
    if prof is not None and 'tls' in prof.sets:
        return bool(prof.sets['tls'])
    return as_bool(_opt(conn, 'tls'))


def _matches(name: str, globs: Any) -> bool:
    import fnmatch
    return any(fnmatch.fnmatchcase(name.lower(), g.lower()) for g in as_list(globs))


# ── destinations ───────────────────────────────────────────────────────

def destination_of(value: str) -> Destination:
    """``topic/<name>``, ``queue/<name>``, ``activemq://queue/<name>`` or a bare name (a topic)."""
    s = str(value or '').strip()
    if not s:
        raise ValueError('a destination needs a name')
    if '://' in s:
        return parse_destination(s, 'activemq', ('topic', 'queue'))
    dtype, sep, rest = s.partition('/')
    if sep and dtype in ('topic', 'queue') and rest:
        return Destination('activemq', dtype, rest)
    return Destination('activemq', 'topic', s)


def typed(dest: Destination) -> str:
    return f'{dest.type}/{dest.name}'


def _stomp_name(flavor: str, dest: Destination) -> str:
    """The STOMP destination: Classic takes /topic/ and /queue/ prefixes; Artemis takes the address name
    (its default STOMP acceptor has no prefixes; the routing type goes in a header)."""
    return f'/{dest.type}/{dest.name}' if flavor == 'classic' else dest.name


def _name_from_stomp(header: str, dtype: str) -> str:
    for p in ('/topic/', '/queue/', 'topic://', 'queue://'):
        if header.startswith(p):
            return header[len(p):]
    return header


# ── STOMP sessions ─────────────────────────────────────────────────────

_FLAVORS: Dict[str, str] = {}


class _Listener:
    """stomp.py listener: CONNECTED headers, messages, errors and disconnects to a handler."""

    def __init__(self, on_message=None):
        self.connected: Dict[str, str] = {}
        self.connected_event = threading.Event()
        self.error = ''
        self.disconnected = False
        self.on_message_cb = on_message

    def on_connected(self, frame):
        self.connected = dict(frame.headers or {})
        self.connected_event.set()

    def on_message(self, frame):
        if self.on_message_cb is not None:
            self.on_message_cb(dict(frame.headers or {}), frame.body)

    def on_error(self, frame):
        body = frame.body.decode('utf-8', 'replace') if isinstance(frame.body, (bytes, bytearray)) else str(frame.body)
        self.error = ((frame.headers or {}).get('message') or '') + (f': {body.strip()[:300]}' if body.strip() else '')

    def on_disconnected(self):
        self.disconnected = True

    # stomp.py calls these too
    def on_connecting(self, host_and_port): pass
    def on_send(self, frame): pass
    def on_heartbeat(self): pass
    def on_heartbeat_timeout(self): self.disconnected = True
    def on_before_message(self, frame): pass
    def on_receipt(self, frame): pass
    def on_receiver_loop_completed(self, frame): pass


def stomp_connect(conn: Any, on_message=None):
    """A connected stomp.py connection over the failover list, and its listener. TLS verifies the
    certificate and the host name (``ssl.PROTOCOL_TLS_CLIENT``), and the wrapped socket is checked
    after connecting, so a stomp.py that would wrap without verification is refused."""
    stomp = _stomp()
    hosts = _hosts(_opt(conn, 'servers'), STOMP_PORT)
    if not hosts:
        raise BrokerError(f'{conn.id}: options.servers names no broker')
    hb = max(0, _int_opt(conn, 'heartbeat_ms'))
    c = stomp.Connection12(hosts, heartbeats=(hb, hb), auto_decode=False, reconnect_attempts_max=1,
                           timeout=float(conn.timeout_seconds or _TIMEOUT), vhost=_opt(conn, 'vhost') or None)
    tls, verify = _tls_on(conn), as_bool(_opt(conn, 'tls_verify'))
    if tls:
        import inspect
        kw: Dict[str, Any] = dict(for_hosts=hosts, ca_certs=_opt(conn, 'tls_ca_file') or None,
                                  cert_file=_opt(conn, 'tls_cert_file') or None,
                                  key_file=_opt(conn, 'tls_key_file') or None,
                                  password=_secret(conn, 'tls_key_password') or None,
                                  ssl_version=ssl.PROTOCOL_TLS_CLIENT)
        if 'verify' in inspect.signature(c.set_ssl).parameters:
            kw['verify'] = verify
        elif not verify:
            raise BrokerError(f'{conn.id}: this stomp.py cannot turn verification off; upgrade it (pip install -U stomp.py)')
        c.set_ssl(**kw)
    listener = _Listener(on_message)
    c.set_listener('sajha', listener)
    try:
        c.connect(_opt(conn, 'user') or None, _secret(conn, 'password') or None, wait=True)
    except Exception as e:
        try:
            c.disconnect()
        except Exception:
            pass
        where = ', '.join(f'{h}:{p}' for h, p in hosts)
        raise BrokerError(f'the broker at {where} did not accept a STOMP connection: '
                          f'{listener.error or e.__class__.__name__ + (": " + str(e) if str(e) else "")} '
                          f'(check servers, the STOMP acceptor, the user and password reference'
                          f'{", and TLS" if tls else ""})')
    listener.connected_event.wait(float(conn.timeout_seconds or _TIMEOUT))   # the CONNECTED frame's headers
    if tls and verify:
        sock = getattr(getattr(c, 'transport', None), 'socket', None)
        ctx = getattr(sock, 'context', None)
        if ctx is None or not ctx.check_hostname or ctx.verify_mode != ssl.CERT_REQUIRED:
            try:
                c.disconnect()
            except Exception:
                pass
            raise BrokerError(f'{conn.id}: the TLS connection was made without verifying the broker\'s certificate '
                              f'and host name; refused (upgrade stomp.py)')
    server = listener.connected.get('server', '')
    _FLAVORS[_flavor_key(conn)] = 'artemis' if 'artemis' in server.lower() else 'classic'
    return c, listener


def _flavor_key(conn: Any) -> str:
    try:
        return f'{conn.id}:{conn.fingerprint()}'
    except Exception:
        return str(conn.id)


def flavor(conn: Any) -> str:
    f = str(_opt(conn, 'flavor') or 'auto')
    if f in ('classic', 'artemis'):
        return f
    key = _flavor_key(conn)
    if key not in _FLAVORS:
        c, _ = stomp_connect(conn)
        try:
            c.disconnect()
        except Exception:
            pass
    return _FLAVORS.get(key, 'classic')


def _disconnect(c: Any) -> None:
    if c is None:
        return
    try:
        c.disconnect()
    except Exception:
        pass


# ── messages ───────────────────────────────────────────────────────────

def _object_stub(n: int) -> bytes:
    return json.dumps({'_encoded': 'java-serialized', 'bytes': n,
                       'note': 'an ObjectMessage (Java serialization) is never deserialized'}).encode()


def message_from_stomp(headers: Dict[str, str], body: Any, dtype: str) -> RawMessage:
    raw = body if isinstance(body, (bytes, bytearray)) else (str(body).encode('utf-8') if body is not None else b'')
    raw = bytes(raw)
    ct = headers.get('content-type', '')
    if raw.startswith(JAVA_SERIALIZED):
        raw, ct = _object_stub(len(raw)), 'application/json'
    ts = headers.get('timestamp')
    try:
        tsf = int(ts) / 1000.0 if ts and int(ts) > 0 else None
    except ValueError:
        tsf = None
    name = _name_from_stomp(headers.get('destination', ''), dtype)
    hdrs = [(k, str(v).encode('utf-8')) for k, v in headers.items() if k not in _FRAME_HEADERS]
    return RawMessage(destination=f'{dtype}/{name}', value=raw, message_id=headers.get('message-id', ''),
                      timestamp=tsf, headers=hdrs, content_type=ct,
                      redelivered=headers.get('redelivered') == 'true')


def message_from_amqp(m: Any, dtype: str, name: str) -> RawMessage:
    """An AMQP message (Artemis) as the envelope: text as UTF-8, bytes as they are, a map or list as JSON,
    an ObjectMessage as a stub."""
    body = m.body
    ann = {str(k): v for k, v in (m.annotations or {}).items()}
    jms_type = ann.get('x-opt-jms-msg-type')
    ct = str(m.content_type or '') if m.content_type not in (None, 'None') else ''
    if isinstance(body, memoryview):
        body = body.tobytes()
    if body is None:
        raw: Optional[bytes] = None
    elif isinstance(body, str):
        raw, ct = body.encode('utf-8'), ct or 'text/plain'
    elif isinstance(body, (bytes, bytearray)):
        raw = bytes(body)
    else:
        raw, ct = json.dumps(body, default=str).encode('utf-8'), 'application/json'
    if raw is not None and (raw.startswith(JAVA_SERIALIZED) or (jms_type is not None and int(jms_type) == 1)
                            or ct == 'application/x-java-serialized-object'):
        raw, ct = _object_stub(len(raw)), 'application/json'
    props = {str(k): v for k, v in (m.properties or {}).items() if v is not None}
    hdrs = [(k, str(v).encode('utf-8')) for k, v in props.items() if k not in _FRAME_HEADERS]
    for k, attr in (('correlation-id', 'correlation_id'), ('subject', 'subject')):
        v = getattr(m, attr, None)
        if v:
            hdrs.append((k, str(v).encode('utf-8')))
    mid = str(m.id) if m.id is not None else ''
    if not mid:      # a message sent without an id (STOMP into Artemis): a content hash stands in
        h = hashlib.sha256()
        stable = sorted((k, v) for k, v in props.items() if k != 'JMSXDeliveryCount')   # changes per browse
        h.update(repr((m.creation_time, stable)).encode())
        h.update(raw or b'')
        mid = 'sha256:' + h.hexdigest()[:32]
    ts = m.creation_time if m.creation_time and m.creation_time > 0 else None
    return RawMessage(destination=f'{dtype}/{name}', value=raw, message_id=mid, timestamp=ts, headers=hdrs,
                      content_type=ct)


# ── management (read-only) ─────────────────────────────────────────────

_MBEAN_PROP = re.compile(r'([\w-]+)=("(?:[^"\\]|\\.)*"|[^,]*)')


def _mbean_props(name: str) -> Dict[str, str]:
    _, _, rest = name.partition(':')
    return {k: (v[1:-1] if v.startswith('"') else v) for k, v in _MBEAN_PROP.findall(rest)}


class Management:
    """Jolokia over HTTP, read and search only."""

    def __init__(self, conn: Any):
        self.conn = conn
        self.url = str(_opt(conn, 'management_url') or '').rstrip('/') + '/'
        self.broker = str(_opt(conn, 'broker_name') or '') or '*'

    def _post(self, body: Dict[str, Any]) -> Any:
        if body.get('type') not in ('read', 'search'):
            raise BrokerError('management is used read-only')
        import httpx
        from urllib.parse import urlsplit
        u = urlsplit(self.url)
        auth = None
        if _opt(self.conn, 'management_user'):
            auth = (str(_opt(self.conn, 'management_user')), _secret(self.conn, 'management_password'))
        verify: Any = True
        if u.scheme == 'https':
            verify = as_bool(_opt(self.conn, 'tls_verify'))
            ca = _opt(self.conn, 'tls_ca_file')
            if verify and ca:
                verify = ssl.create_default_context(cafile=str(ca))
        try:
            r = httpx.post(self.url, json=body, auth=auth, timeout=float(self.conn.timeout_seconds or _TIMEOUT),
                           headers={'Origin': f'{u.scheme}://{u.netloc}'}, verify=verify)
        except Exception as e:
            raise BrokerError(f'management at {self.url} did not answer: {e.__class__.__name__}: {e}')
        try:
            data = r.json()
        except ValueError:
            raise BrokerError(f'management at {self.url} answered HTTP {r.status_code}, not Jolokia '
                              f'(check management_url and the user)')
        if 'InstanceNotFoundException' in str(data.get('error_type') or data.get('error') or ''):
            return {}                          # a pattern that matches no bean: nothing there
        if r.status_code != 200 or data.get('status') not in (200, None):
            raise BrokerError(f'management at {self.url}: {data.get("error") or r.status_code}')
        return data.get('value')

    def read(self, mbean: str, attributes: List[str]) -> Dict[str, Dict[str, Any]]:
        v = self._post({'type': 'read', 'mbean': mbean, 'attribute': attributes})
        if isinstance(v, dict) and v and not all(isinstance(x, dict) for x in v.values()):
            return {mbean: v}           # a single bean (no pattern)
        return v or {}

    def destinations(self, fl: str) -> List[Dict[str, Any]]:
        """Every destination: {type, name, depth, consumers, enqueued, dequeued}."""
        out: List[Dict[str, Any]] = []
        if fl == 'classic':
            beans = self.read(f'org.apache.activemq:type=Broker,brokerName={self.broker},destinationType=*,'
                              f'destinationName=*', ['QueueSize', 'ConsumerCount', 'EnqueueCount', 'DequeueCount'])
            for mbean, a in beans.items():
                p = _mbean_props(mbean)
                dt = {'Queue': 'queue', 'Topic': 'topic'}.get(p.get('destinationType', ''))
                name = p.get('destinationName', '')
                if not dt or not name or name.lower().startswith(_INTERNAL):
                    continue
                row = {'type': dt, 'name': name, 'consumers': a.get('ConsumerCount'), 'enqueued': a.get('EnqueueCount'),
                       'dequeued': a.get('DequeueCount')}
                if dt == 'queue':
                    row['depth'] = a.get('QueueSize')
                out.append(row)
            return out
        queues = self.read(f'org.apache.activemq.artemis:broker={self._q(self.broker)},component=addresses,address=*,'
                           f'subcomponent=queues,routing-type=*,queue=*',
                           ['MessageCount', 'ConsumerCount', 'MessagesAdded', 'MessagesAcknowledged'])
        addrs = self.read(f'org.apache.activemq.artemis:broker={self._q(self.broker)},component=addresses,address=*',
                          ['RoutingTypes'])
        topics: Dict[str, Dict[str, Any]] = {}
        for mbean, a in addrs.items():
            p = _mbean_props(mbean)
            if 'subcomponent' in p:
                continue
            name = p.get('address', '')
            if name and not name.lower().startswith(_INTERNAL) and 'MULTICAST' in [str(x).upper() for x in
                                                                                    (a.get('RoutingTypes') or [])]:
                topics[name] = {'type': 'topic', 'name': name, 'consumers': 0, 'subscriptions': 0, 'enqueued': None}
        for mbean, a in queues.items():
            p = _mbean_props(mbean)
            addr, q, rt = p.get('address', ''), p.get('queue', ''), p.get('routing-type', '')
            if not q or addr.lower().startswith(_INTERNAL) or q.lower().startswith(_INTERNAL):
                continue
            if rt == 'anycast':
                out.append({'type': 'queue', 'name': q if q == addr else f'{addr}::{q}', 'depth': a.get('MessageCount'),
                            'consumers': a.get('ConsumerCount'), 'enqueued': a.get('MessagesAdded'),
                            'dequeued': a.get('MessagesAcknowledged')})
            elif rt == 'multicast' and addr in topics:
                t = topics[addr]
                t['consumers'] += int(a.get('ConsumerCount') or 0)
                t['subscriptions'] += 1
        return out + list(topics.values())

    @staticmethod
    def _q(v: str) -> str:
        return v if v == '*' else f'"{v}"'


def _management(conn: Any) -> Optional[Management]:
    return Management(conn) if _opt(conn, 'management_url') else None


# ── the driver ─────────────────────────────────────────────────────────

class ActiveMQDriver(BrokerDriver):
    kind = 'activemq'
    title = 'Apache ActiveMQ (Classic and Artemis)'
    PACKAGE = (MODULE, PIP)
    OPTIONS = OPTIONS
    PROFILES = PROFILES
    CAPABILITIES = Capabilities(replay=False, start_at_time=False, resume=False, server_side_filter=True, keys=False,
                                headers=True, lag=False, depth=True, browse=True, partitions=False, push=True,
                                tombstones=False, destination_types=('topic', 'queue'))
    SHARED_FIELDS = {'servers': 'servers', 'servers_label': 'STOMP servers', 'user': 'user', 'user_label': 'STOMP user',
                     'password': 'password', 'example': 'broker1:61613,broker2:61613'}

    @classmethod
    def validate(cls, options: Dict[str, Any], secrets: Dict[str, Any]) -> List[str]:
        out = check_options(options, secrets, cls.OPTIONS, cls.PROFILES)
        if options.get('start'):
            from sajha.streams.brokers.base import parse_start
            try:
                parse_start(options['start'])
            except ValueError as e:
                out.append(f'options.start: {e}')
        try:
            _hosts(options.get('servers'), STOMP_PORT)
            _hosts(options.get('amqp_servers'), AMQP_PORT)
        except BrokerError as e:
            out.append(f'options.servers: {e}')
        if options.get('management_url') and not re.match(r'^https?://', str(options['management_url'])):
            out.append('options.management_url: an http:// or https:// Jolokia URL')
        for name in ('queue_capacity', 'browse_max_messages', 'seen_ids_max', 'browse_interval_seconds', 'prefetch'):
            v = options.get(name)
            if v not in (None, '') and str(v).lstrip('-').isdigit() and int(v) < 1:
                out.append(f'options.{name}: at least 1')
        return out + check_decoding(options)

    @staticmethod
    def check_selector(selector: str) -> Tuple[str, List[str]]:
        from sajha.streams.brokers.jms_selector import check
        return check(selector)

    def destination(self, value: str) -> Destination:
        return destination_of(value)

    def allowlist_name(self, dest: Destination) -> str:
        return typed(dest)

    # -- operations -------------------------------------------------------

    def test(self, conn: Any) -> Dict[str, Any]:
        t0 = time.perf_counter()
        c, listener = stomp_connect(conn)
        _disconnect(c)
        fl = flavor(conn)
        out: Dict[str, Any] = {'success': True, 'connection': conn.id, 'kind': conn.kind, 'flavor': fl,
                               'server': listener.connected.get('server', ''),
                               'heart_beat': listener.connected.get('heart-beat', '')}
        if _tls_on(conn) and not as_bool(_opt(conn, 'tls_verify')):
            out['warning'] = 'tls_verify is off: the broker certificate and host name are not checked'
        mgmt = _management(conn)
        if mgmt is not None:
            try:
                out['destinations'] = len([d for d in mgmt.destinations(fl) if conn.topic_allowed(f'{d["type"]}/{d["name"]}')])
                out['management'] = 'ok'
            except BrokerError as e:
                out['management'] = str(e)
        if fl == 'artemis':
            try:
                amqp_check(conn)
                out['amqp'] = 'ok'
            except Exception as e:
                out['amqp'] = f'{e.__class__.__name__}: {e} (queues cannot be browsed until it answers)'
        out['ms'] = int((time.perf_counter() - t0) * 1000)
        return out

    def list_destinations(self, conn: Any, pattern: Optional[str] = None) -> List[Dict[str, Any]]:
        import fnmatch
        mgmt = _management(conn)
        rows: List[Dict[str, Any]] = []
        if mgmt is not None:
            for d in mgmt.destinations(flavor(conn)):
                rows.append(dict(d, topic=f'{d["type"]}/{d["name"]}', listed_from='management'))
        else:                                   # without management: the names the allowlist spells out
            for t in conn.allow_tables:
                if t == '__none__' or any(ch in t for ch in '*?[') or not conn.topic_allowed(t):
                    continue
                d = destination_of(t)
                row = {'topic': typed(d), 'type': d.type, 'name': d.name, 'listed_from': 'allowlist'}
                if _WILDCARD.search(d.name):
                    row['wildcard'] = True      # a topic wildcard the allowlist names: streamable as one
                rows.append(row)
        out = []
        for r in sorted(rows, key=lambda x: x['topic']):
            if not conn.topic_allowed(r['topic']):
                continue
            if pattern and not fnmatch.fnmatchcase(r['topic'].lower(), str(pattern).lower()) \
                    and not fnmatch.fnmatchcase(r['name'].lower(), str(pattern).lower()):
                continue
            out.append(r)
        return out

    def describe_destination(self, conn: Any, dest: Destination) -> Dict[str, Any]:
        """Depth and counts from management when configured; else, for a queue, a browse count."""
        out: Dict[str, Any] = {'type': dest.type, 'name': dest.name, 'browse': dest.type == 'queue'}
        mgmt = _management(conn)
        fl = flavor(conn)
        out['flavor'] = fl
        if mgmt is not None:
            row = next((d for d in mgmt.destinations(fl) if d['type'] == dest.type and d['name'] == dest.name), None)
            if row is None:
                out['exists'] = False
                out['note'] = f'management does not list {typed(dest)}'
            else:
                out.update({k: v for k, v in row.items() if k not in ('type', 'name')}, exists=True,
                           described_from='management')
                if row.get('depth') is not None:
                    out['messages'] = row['depth']
            return out
        if dest.type == 'queue':
            n, truncated = browse_count(conn, dest, fl)
            out.update(messages=n, depth=n, truncated=truncated, described_from='browse',
                       note='a browse of what is waiting now (no management endpoint is configured)')
        else:
            out.update(described_from='none',
                       note='a topic has no depth, and no management endpoint is configured for its counts')
        return out

    def open(self, conn: Any, subscription: Subscription) -> BrokerReader:
        dest = subscription.destination
        fl = flavor(conn)
        if dest.type == 'queue':
            if subscription.materialized:
                raise BrokerError(f'{typed(dest)}: queues are peek only (a queue topic is not materialized; '
                                  f'stop materializing it on the Topics page)')
            if _WILDCARD.search(dest.name):
                raise BrokerError(f'{typed(dest)}: a queue is browsed by its own name; wildcards are for topics')
            if fl == 'artemis':
                return AmqpBrowseReader(conn, subscription)
            return StompBrowseReader(conn, subscription)
        return StompTopicReader(conn, subscription, fl)


def _selector(sub: Subscription) -> str:
    if not sub.selector:
        return ''
    canon, problems = ActiveMQDriver.check_selector(sub.selector)
    if problems:
        raise BrokerError(f'selector: {"; ".join(problems)}')
    return canon


# ── readers ────────────────────────────────────────────────────────────

class StompTopicReader(QueueReader):
    """A topic, through a non-durable STOMP subscription SAJHA owns, from now (or retroactive)."""

    def __init__(self, conn: Any, subscription: Subscription, fl: str):
        super().__init__(subscription, capacity=_int_opt(conn, 'queue_capacity'))
        self.conn, self.flavor = conn, fl
        self.dest = subscription.destination
        self.selector = _selector(subscription)
        self.retroactive = _matches(self.dest.name, _opt(conn, 'retroactive_topics')) and fl == 'classic'
        self.wildcard = bool(_WILDCARD.search(self.dest.name))
        self.filtered = 0
        self._c = None
        self._listener: Optional[_Listener] = None
        self.sub_id = f'sajha-{uuid.uuid4().hex[:12]}'
        start = subscription.start
        self.start_note = ''
        if start.kind != 'now' and not self.retroactive:
            self.start_note = (f'an ActiveMQ topic has no history: the stream started now (start {start.spec} '
                               f'does not apply)'
                               + (' (retroactive consumers are an ActiveMQ Classic feature)'
                                  if _matches(self.dest.name, _opt(conn, 'retroactive_topics')) else ''))
        prev = (subscription.position or {}).get('seen_until')
        self.gap = ({'reason': 'resubscribed', 'since': prev,
                     'note': 'messages published while no subscription was open were not seen'}
                    if prev else None)
        self.seen_until: Optional[float] = None

    def _open(self) -> None:
        self._c, self._listener = stomp_connect(self.conn, on_message=self._on_message)
        headers: Dict[str, str] = {}
        if self.selector:
            headers['selector'] = self.selector
        if self.flavor == 'classic':
            headers['activemq.prefetchSize'] = str(max(1, _int_opt(self.conn, 'prefetch')))
            if self.retroactive:
                headers['activemq.retroactive'] = 'true'
        else:
            headers['subscription-type'] = 'MULTICAST'
        try:
            self._c.subscribe(_stomp_name(self.flavor, self.dest), id=self.sub_id, ack='auto', headers=headers)
        except Exception as e:
            _disconnect(self._c)
            raise BrokerError(f'{typed(self.dest)}: the subscription was refused: {e}')
        self.seen_until = time.time()

    def _on_message(self, headers: Dict[str, str], body: Any) -> None:
        if headers.get('subscription') not in (None, self.sub_id):
            return
        m = message_from_stomp(headers, body, 'topic')
        if self.wildcard and not self.conn.topic_allowed(m.destination):
            self.filtered += 1                 # a wildcard reaches only what the allowlist lets through
            return
        self.offer(m)

    def _poll(self, max_messages: int, timeout: float) -> List[RawMessage]:
        lst = self._listener
        out = super()._poll(max_messages, timeout)
        if out:
            self.seen_until = max(m.timestamp or time.time() for m in out)
        if lst is not None and (lst.disconnected or lst.error):
            raise ReaderError(f'{typed(self.dest)}: the broker connection was lost'
                              + (f' ({lst.error})' if lst.error else ''), out, reconnect=True)
        return out

    def position(self) -> Dict[str, Any]:
        # not a position to resume from: when the next subscription opens, it says what it missed
        return {'seen_until': self.seen_until} if self.seen_until else {}

    def health(self) -> Dict[str, Any]:
        out = super().health()
        out.update(destination_type='topic', flavor=self.flavor, subscription=self.sub_id, durable=False,
                   retroactive=self.retroactive)
        if self.selector:
            out['selector'] = self.selector
        if self.start_note:
            out['start'] = self.start_note
        if self.gap:
            out['gap'] = self.gap
        if self.dropped:
            out['gap_dropped'] = self.dropped
        if self.wildcard:
            out['filtered_by_allowlist'] = self.filtered
        return out

    def _close(self) -> None:
        c, self._c = self._c, None
        if c is not None:
            try:
                c.unsubscribe(self.sub_id)       # the non-durable subscription ends with it
            except Exception:
                pass
            _disconnect(c)


class _BrowseMemory:
    """The message ids a queue stream has emitted, bounded; after a complete browse, only the ids still
    waiting are kept (an id that has left the queue never comes back)."""

    def __init__(self, cap: int):
        self.cap = max(1, cap)
        self.ids: 'collections.OrderedDict[str, None]' = collections.OrderedDict()

    def __contains__(self, mid: str) -> bool:
        return mid in self.ids

    def add(self, mid: str) -> None:
        self.ids[mid] = None
        self.ids.move_to_end(mid)
        while len(self.ids) > self.cap:
            self.ids.popitem(last=False)

    def replace(self, mids: List[str]) -> None:
        self.ids = collections.OrderedDict((m, None) for m in mids[-self.cap:])


class _Browser:
    """What browse readers share: the first browse applies the start; later ones emit unseen ids."""

    def _browse_init(self, conn: Any, sub: Subscription) -> None:
        self.conn = conn
        self.dest = sub.destination
        self.selector = _selector(sub)
        self.interval = max(1, _int_opt(conn, 'browse_interval_seconds'))
        self.max_browse = max(1, _int_opt(conn, 'browse_max_messages'))
        self.memory = _BrowseMemory(_int_opt(conn, 'seen_ids_max'))
        self.browses = 0
        self.last_browse_at: Optional[float] = None
        self.depth: Optional[int] = None
        self.truncated = False
        self.start = sub.start
        self.start_note = ''
        if self.start.kind == 'time':
            self.start_note = 'start at a time: the first browse keeps messages whose time is at or after it'

    def _first(self, msgs: List[RawMessage]) -> List[RawMessage]:
        s = self.start
        if s.kind == 'now':
            return []
        if s.kind == 'earliest':
            return msgs
        if s.kind == 'time':
            return [m for m in msgs if (m.timestamp or 0) >= s.at]
        return msgs[-s.n:] if s.n else []

    def _settle(self, msgs: List[RawMessage], complete: bool) -> List[RawMessage]:
        """The messages of one browse to emit, and the memory updated."""
        first = self.browses == 1
        fresh = [m for m in msgs if m.message_id not in self.memory]
        emit = self._first(fresh) if first else fresh
        if complete:
            self.memory.replace([m.message_id for m in msgs])
        else:
            for m in msgs:
                self.memory.add(m.message_id)
        self.depth, self.truncated = len(msgs), not complete
        return emit

    def _browse_health(self) -> Dict[str, Any]:
        out = {'destination_type': 'queue', 'browse': True, 'browses': self.browses,
               'last_browse_at': self.last_browse_at, 'depth': self.depth, 'depth_truncated': self.truncated,
               'seen_ids': len(self.memory.ids), 'browse_interval_seconds': self.interval}
        if self.selector:
            out['selector'] = self.selector
        if self.start_note:
            out['start'] = self.start_note
        return out


class StompBrowseReader(QueueReader, _Browser):
    """An ActiveMQ Classic queue, browsed (``browser: true``): nothing is consumed."""

    BROWSE_TIMEOUT = 30.0

    def __init__(self, conn: Any, subscription: Subscription):
        QueueReader.__init__(self, subscription, capacity=_int_opt(conn, 'queue_capacity'))
        self._browse_init(conn, subscription)
        self._c = None
        self._listener: Optional[_Listener] = None
        self._lock = threading.Lock()
        self._sid = ''
        self._got: List[RawMessage] = []
        self._done = False
        self._ended = threading.Event()
        self._started = 0.0

    def _open(self) -> None:
        self._c, self._listener = stomp_connect(self.conn, on_message=self._on_message)
        self._begin()
        # the first browse is waited for, so the call that opens a stream sees what is waiting
        if self._ended.wait(min(self.BROWSE_TIMEOUT, float(self.conn.timeout_seconds or _TIMEOUT))):
            self._finish()

    def _begin(self) -> None:
        with self._lock:
            self.browses += 1
            self._sid = f'sajha-browse-{uuid.uuid4().hex[:10]}'
            self._got, self._done, self._started = [], False, time.time()
            self._ended.clear()
        headers = {'browser': 'true'}
        if self.selector:
            headers['selector'] = self.selector
        self._c.subscribe(_stomp_name('classic', self.dest), id=self._sid, ack='auto', headers=headers)

    def _on_message(self, headers: Dict[str, str], body: Any) -> None:
        with self._lock:
            if headers.get('subscription') != self._sid or self._done:
                return
            if headers.get('browser') == 'end':
                self._done = True
                self._ended.set()
                return
            self._got.append(message_from_stomp(headers, body, 'queue'))
            if len(self._got) >= self.max_browse:
                self._done = True
                self._ended.set()

    def _finish(self) -> None:
        with self._lock:
            got, sid = list(self._got), self._sid
            complete = len(got) < self.max_browse
            self._sid = ''
        try:
            self._c.unsubscribe(sid)
        except Exception:
            pass
        self.last_browse_at = time.time()
        for m in self._settle(got, complete):
            self.offer(m)

    def _poll(self, max_messages: int, timeout: float) -> List[RawMessage]:
        lst = self._listener
        if lst is not None and (lst.disconnected or lst.error):
            raise ReaderError(f'{typed(self.dest)}: the broker connection was lost'
                              + (f' ({lst.error})' if lst.error else ''), reconnect=True)
        if self._sid and (self._done or time.time() - self._started > self.BROWSE_TIMEOUT):
            self._finish()
        elif not self._sid and time.time() - (self.last_browse_at or 0) >= self.interval:
            self._begin()
        return QueueReader._poll(self, max_messages, timeout)

    def health(self) -> Dict[str, Any]:
        out = QueueReader.health(self)
        out.update(self._browse_health(), flavor='classic')
        return out

    def _close(self) -> None:
        c, self._c = self._c, None
        if c is not None:
            if self._sid:
                try:
                    c.unsubscribe(self._sid)
                except Exception:
                    pass
            _disconnect(c)


def amqp_connect(conn: Any):
    """A blocking AMQP connection to the first Artemis AMQP acceptor that answers."""
    proton = _proton()
    from proton.utils import BlockingConnection
    hosts = _hosts(_opt(conn, 'amqp_servers'), AMQP_PORT) or [(h, AMQP_PORT) for h, _ in
                                                               _hosts(_opt(conn, 'servers'), STOMP_PORT)]
    tls = _tls_on(conn)
    domain = None
    if tls:
        domain = proton.SSLDomain(proton.SSLDomain.MODE_CLIENT)
        if _opt(conn, 'tls_ca_file'):
            domain.set_trusted_ca_db(str(_opt(conn, 'tls_ca_file')))
        if _opt(conn, 'tls_cert_file'):
            domain.set_credentials(str(_opt(conn, 'tls_cert_file')), str(_opt(conn, 'tls_key_file') or ''),
                                   _secret(conn, 'tls_key_password') or None)
        domain.set_peer_authentication(proton.SSLDomain.VERIFY_PEER_NAME if as_bool(_opt(conn, 'tls_verify'))
                                       else proton.SSLDomain.ANONYMOUS_PEER)
    user, password = _opt(conn, 'user') or None, _secret(conn, 'password') or None
    errors = []
    for h, p in hosts:
        url = f'{"amqps" if tls else "amqp"}://{h}:{p}'
        try:
            kw: Dict[str, Any] = {'timeout': float(conn.timeout_seconds or _TIMEOUT), 'ssl_domain': domain}
            if user:
                kw.update(user=user, password=password or '', allowed_mechs='PLAIN')
            return BlockingConnection(url, **kw)
        except Exception as e:
            errors.append(f'{h}:{p}: {e.__class__.__name__}: {e}')
    raise BrokerError('no Artemis AMQP acceptor answered (' + '; '.join(errors) + '); set amqp_servers')


#: Qpid Proton is not thread-safe: every use of it (connect, browse, close, and the collection of its
#: objects) runs under this one lock, so two sources browsing Artemis queues never overlap in it.
_PROTON_LOCK = threading.Lock()


def amqp_browse(conn: Any, address: str, selector: str, limit: int, idle: float = 0.5) -> Tuple[List[RawMessage], bool]:
    """One browse of an Artemis queue: connect, open a receiver in copy distribution mode (Artemis serves
    it as a browser), read until it is idle or ``limit`` is reached, close without settling anything, and
    convert the messages, all under :data:`_PROTON_LOCK`. Returns (messages, complete)."""
    import gc
    with _PROTON_LOCK:
        c = amqp_connect(conn)
        out: List[RawMessage] = []
        try:
            from proton.reactor import Copy, Selector
            opts: List[Any] = [Copy()]
            if selector:
                opts.append(Selector(selector))
            rcv = c.create_receiver(address, options=opts, credit=min(limit, 1000))
            try:
                while len(out) < limit:
                    try:
                        m = rcv.receive(timeout=idle)
                    except Exception as e:
                        if e.__class__.__name__ == 'Timeout':
                            break
                        raise
                    out.append(message_from_amqp(m, 'queue', address))
                    del m
            finally:
                try:
                    rcv.close()
                except Exception:
                    pass
                del rcv
        finally:
            try:
                c.close()
            except Exception:
                pass
            del c
            gc.collect()                       # proton's objects are freed here, under the lock
    return out, len(out) < limit


def amqp_check(conn: Any) -> None:
    """Connect to an Artemis AMQP acceptor and close again (the connection test)."""
    import gc
    with _PROTON_LOCK:
        c = amqp_connect(conn)
        try:
            c.close()
        finally:
            del c
            gc.collect()


def browse_count(conn: Any, dest: Destination, fl: str) -> Tuple[int, bool]:
    """How many messages a browse sees now (capped at browse_max_messages)."""
    limit = max(1, _int_opt(conn, 'browse_max_messages'))
    if fl == 'artemis':
        msgs, complete = amqp_browse(conn, dest.name, '', limit)
        return len(msgs), not complete
    done = threading.Event()
    n = [0]
    sid = f'sajha-browse-{uuid.uuid4().hex[:10]}'

    def on_message(headers, body):
        if headers.get('subscription') != sid:
            return
        if headers.get('browser') == 'end':
            done.set()
            return
        n[0] += 1
        if n[0] >= limit:
            done.set()
    c, _ = stomp_connect(conn, on_message=on_message)
    try:
        c.subscribe(_stomp_name('classic', dest), id=sid, ack='auto', headers={'browser': 'true'})
        done.wait(float(conn.timeout_seconds or _TIMEOUT))
        try:
            c.unsubscribe(sid)
        except Exception:
            pass
    finally:
        _disconnect(c)
    return n[0], n[0] >= limit


class AmqpBrowseReader(BrokerReader, _Browser):
    """An Artemis queue, browsed over AMQP 1.0 in copy distribution mode: nothing is consumed or settled.
    Each browse makes its own short connection (see :func:`amqp_browse`)."""

    def __init__(self, conn: Any, subscription: Subscription):
        BrokerReader.__init__(self, subscription)
        self._browse_init(conn, subscription)
        self._buf: 'collections.deque[RawMessage]' = collections.deque()

    def _browse(self) -> None:
        self.browses += 1
        try:
            msgs, complete = amqp_browse(self.conn, self.dest.name, self.selector, self.max_browse)
        except Exception as e:
            self.last_browse_at = time.time()
            raise ReaderError(f'{typed(self.dest)}: the browse failed: {e.__class__.__name__}: {e}', reconnect=True)
        self.last_browse_at = time.time()
        self._buf.extend(self._settle(msgs, complete))

    def _poll(self, max_messages: int, timeout: float) -> List[RawMessage]:
        if not self._buf and time.time() - (self.last_browse_at or 0) >= self.interval:
            self._browse()
        return [self._buf.popleft() for _ in range(min(max_messages, len(self._buf)))]

    def health(self) -> Dict[str, Any]:
        out = BrokerReader.health(self)
        out.update(self._browse_health(), flavor='artemis', queued=len(self._buf))
        return out


register_broker('activemq', ActiveMQDriver)
