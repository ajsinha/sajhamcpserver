"""
SAJHA MCP Server — Data Connectors: broker connections (kind ``kafka``).
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

What a broker connection offers (docs/architecture/Streaming Tools.md §8): the topics its
allowlist names, described from broker metadata, and a stream over one topic (the
``<id>__stream`` streaming tool, whose source is sajha/streams/sources/kafka.py).

Reading never changes the broker: consumers are manually assigned to partitions, use a throwaway
group id, never commit, and close when done. Credentials come from secret references only.
The driver is ``confluent-kafka`` (Apache-2.0), imported only when a broker connection is used.

Connection record fields::

    options: bootstrap_servers*, security_protocol (PLAINTEXT, SSL, SASL_SSL, SASL_PLAINTEXT),
             sasl_mechanism (PLAIN, SCRAM-SHA-256, SCRAM-SHA-512), sasl_username, client_id
    secrets: sasl_password (env:/file:/db: reference)
    allow:   topics (globs; nothing is exposed until named), deny_tables (globs to refuse)
    masking: [{column: <field glob or a.b path>, mode}] applied to every event value before it is stored
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from typing import Any, Dict, List, Optional

from sajha.connectors.model import Connection

MODULE, PIP = 'confluent_kafka', 'confluent-kafka'
_TIMEOUT = 10.0


class BrokerError(RuntimeError):
    quiet_failure = True


def _driver():
    try:
        import confluent_kafka
        import confluent_kafka.admin  # noqa: F401  (AdminClient)
        return confluent_kafka
    except ImportError:
        from sajha.connectors.drivers import DriverMissing
        raise DriverMissing(f'kafka connections need the {PIP} package (pip install "{PIP}>=2.4")')


def client_config(conn: Connection, consumer: bool = True) -> Dict[str, Any]:
    o = conn.options
    cfg: Dict[str, Any] = {'bootstrap.servers': str(o['bootstrap_servers']),
                           'client.id': str(o.get('client_id') or 'sajha-streams'),
                           'socket.timeout.ms': int(conn.timeout_seconds * 1000) if conn.timeout_seconds else 10000}
    if o.get('security_protocol'):
        cfg['security.protocol'] = str(o['security_protocol'])
    if o.get('sasl_mechanism'):
        cfg['sasl.mechanism'] = str(o['sasl_mechanism'])
    if o.get('sasl_username'):
        cfg['sasl.username'] = str(o['sasl_username'])
    if conn.secrets.get('sasl_password'):
        from sajha.federation.security import secrets
        value = secrets().resolve(conn.secrets['sasl_password']) or ''
        if not value:
            raise BrokerError(f'{conn.id}: secrets.sasl_password: the reference resolves to nothing')
        cfg['sasl.password'] = value
    if consumer:
        cfg.update({'group.id': f'sajha-peek-{uuid.uuid4().hex[:12]}',   # throwaway; never committed
                    'enable.auto.commit': False, 'enable.auto.offset.store': False,
                    'auto.offset.reset': 'latest', 'enable.partition.eof': False})
    return cfg


def _metadata(conn: Connection, topic: Optional[str] = None):
    ck = _driver()
    admin = ck.admin.AdminClient(client_config(conn, consumer=False))
    try:
        return admin.list_topics(topic=topic, timeout=conn.timeout_seconds or _TIMEOUT)
    except ck.KafkaException as e:
        raise BrokerError(f'the broker did not answer: {e}')


def list_topics(conn: Connection, pattern: Optional[str] = None, tool: str = '') -> Dict[str, Any]:
    import fnmatch
    md = _metadata(conn)
    out = []
    for name, t in sorted(md.topics.items()):
        if not conn.topic_allowed(name):
            continue
        if pattern and not fnmatch.fnmatchcase(name.lower(), str(pattern).lower()):
            continue
        out.append({'topic': name, 'partitions': len(t.partitions or {})})
    return {'connection': conn.id, 'topics': out, 'count': len(out)}


def describe_topic(conn: Connection, topic: Any, tool: str = '') -> Dict[str, Any]:
    if not isinstance(topic, str) or not conn.topic_allowed(topic):
        raise BrokerError(f'topic {topic!r} is not one this connection offers (see {conn.id}__list_topics)')
    ck = _driver()
    md = _metadata(conn, topic)
    t = md.topics.get(topic)
    if t is None or t.error is not None:
        raise BrokerError(f'topic {topic} does not exist on the broker')
    consumer = ck.Consumer(client_config(conn))
    parts = []
    try:
        for p in sorted(t.partitions):
            lo, hi = consumer.get_watermark_offsets(ck.TopicPartition(topic, p), timeout=_TIMEOUT, cached=False)
            parts.append({'partition': p, 'low': lo, 'high': hi, 'messages': max(0, hi - lo)})
    finally:
        consumer.close()
    from sajha.streams import topics as stream_topics
    base = f'{conn.id}/{topic}'
    return {'connection': conn.id, 'topic': topic, 'partitions': parts,
            'messages': sum(p['messages'] for p in parts), 'stream_tool': f'{conn.id}__stream',
            'stream_topic': base, 'stream_enabled': stream_topics.enabled(base),
            'materialized': stream_topics.materialized(base)}


def test(conn: Connection) -> Dict[str, Any]:
    t0 = time.perf_counter()
    md = _metadata(conn)
    allowed = [n for n in md.topics if conn.topic_allowed(n)]
    return {'success': True, 'connection': conn.id, 'kind': conn.kind, 'brokers': len(md.brokers or {}),
            'topics': len(allowed), 'ms': int((time.perf_counter() - t0) * 1000)}


# ── decoding and masking ─────────────────────────────────────────────

def decode(raw: Optional[bytes], max_bytes: int = 8192) -> Any:
    """A message key or value as JSON when it is JSON, else text, else a size-marked stub. A value in
    the Confluent Schema Registry wire format (magic byte 0 and a schema id) is reported as such:
    registry decoding is a later phase (Roadmap)."""
    if raw is None:
        return None
    if len(raw) >= 5 and raw[0] == 0:
        return {'_encoded': 'schema-registry', 'schema_id': int.from_bytes(raw[1:5], 'big'), 'bytes': len(raw)}
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        return {'_binary': True, 'bytes': len(raw),
                'preview_base64': base64.b64encode(raw[:min(48, max_bytes)]).decode('ascii')}
    s = text.strip()
    if s[:1] in ('{', '[', '"') or s in ('true', 'false', 'null') or _numberish(s):
        try:
            return json.loads(s)
        except ValueError:
            pass
    return text


def _numberish(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def mask_event(conn: Connection, value: Any) -> Any:
    """Apply the connection's masking rules to an event value: a rule's ``column`` is a glob over
    top-level field names, or a dotted path (``customer.email``)."""
    if not conn.masking or not isinstance(value, (dict, list)):
        return value
    from sajha.connectors.masking import mask_value
    import fnmatch

    def walk(v: Any, prefix: str) -> Any:
        if isinstance(v, list):
            return [walk(x, prefix) for x in v]
        if not isinstance(v, dict):
            return v
        out = {}
        for k, x in v.items():
            path = f'{prefix}{k}'.lower()
            rule = next((r for r in conn.masking if fnmatch.fnmatchcase(path, r.pattern)
                         or ('.' not in r.pattern and fnmatch.fnmatchcase(str(k).lower(), r.pattern))), None)
            if rule is None:
                out[k] = walk(x, f'{path}.')
            elif rule.mode != 'hide':
                out[k] = mask_value(conn, rule, x)
        return out
    return walk(value, '')
