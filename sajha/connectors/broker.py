"""
SAJHA MCP Server — Data Connectors: broker connections (the ``stream`` family: kinds ``kafka``, ``activemq``).
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

What a broker connection offers (docs/architecture/Streaming Tools.md §8 and §16): the destinations
its allowlist names, described from broker metadata, and a stream over one (the ``<id>__stream``
streaming tool, whose source is sajha/streams/sources/broker.py). The broker work is the kind's
driver (sajha/streams/brokers/, ``register_broker``); decoding is the decoder registry
(sajha/streams/decoders/). This module is what the connector tools and the admin page call, and the
connection's field masking.

Reading never changes the broker. Credentials come from secret references only. The connection's
options are declared by its driver (``BrokerDriver.OPTIONS``; for Kafka see
sajha/streams/brokers/kafka.py, for ActiveMQ sajha/streams/brokers/activemq.py), which also checks them when the record is saved.

    allow:   topics (globs; nothing is exposed until named), deny_tables (globs to refuse)
    masking: [{column: <field glob or a.b path>, mode}] applied to every event value and its headers
             before it is stored
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from sajha.connectors.model import Connection
from sajha.streams.brokers.base import BrokerError  # noqa: F401  (raised to the connector tools)
from sajha.streams.decoders.registry import Registry, registry_for  # noqa: F401

_TIMEOUT = 10.0


def _broker(conn: Connection):
    from sajha.streams.brokers import driver
    return driver(conn.kind)


# Kafka helpers kept for callers of the original module
def _driver():
    from sajha.streams.brokers.kafka import _driver as kafka_client
    return kafka_client()


def client_config(conn: Connection, consumer: bool = True) -> Dict[str, Any]:
    from sajha.streams.brokers.kafka import client_config as kafka_config
    return kafka_config(conn, consumer)


def list_topics(conn: Connection, pattern: Optional[str] = None, tool: str = '') -> Dict[str, Any]:
    out = _broker(conn).list_destinations(conn, pattern)
    return {'connection': conn.id, 'topics': out, 'count': len(out)}


def _stream_topic_name(conn: Connection, topic: str) -> str:
    """The stream topic the connection's ``<id>__stream`` tool keeps for one broker topic."""
    from sajha.streams.service import topic_for
    return topic_for(f'{conn.id}__stream', {'topic': f'{conn.id}/{{topic}}', 'key': ['topic']}, {'topic': topic}).name


def describe_topic(conn: Connection, topic: Any, tool: str = '') -> Dict[str, Any]:
    drv = _broker(conn)
    try:
        dest = drv.destination(topic) if isinstance(topic, str) else None
    except ValueError as e:
        raise BrokerError(str(e))
    if dest is None or not conn.topic_allowed(drv.allowlist_name(dest)):
        raise BrokerError(f'topic {topic!r} is not one this connection offers (see {conn.id}__list_topics)')
    described = drv.describe_destination(conn, dest)
    from sajha.streams import topics as stream_topics
    base = f'{conn.id}/{topic}'
    out = {'connection': conn.id, 'topic': topic, 'destination': dest.uri}
    out.update(described)
    out.update({'stream_tool': f'{conn.id}__stream', 'stream_topic': base, 'stream_enabled': stream_topics.enabled(base),
                'materialized': stream_topics.materialized(base)})
    _add_lag(conn, topic, out)
    from sajha.streams.brokers.decoding import decoding_for
    from sajha.streams.decoders import chain_names, failures
    value_spec, key_spec, _ = decoding_for(conn.options, topic)
    try:
        out['decoders'] = {'value': chain_names(value_spec), 'key': chain_names(key_spec)}
    except ValueError:
        pass
    f = failures(base)
    if f:
        out['decode_failures'] = f
    reg = registry_for(conn)
    if reg is not None:                      # the topic's schemas, by the default subject naming
        out['schemas'] = {part: reg.latest(f'{topic}-{part}') for part in ('key', 'value')}
    return out


def _add_lag(conn: Connection, topic: str, out: Dict[str, Any]) -> None:
    """Per-partition lag: the high offset minus the next offset SAJHA's stream of the topic will read
    (its stored position), when a stream has read it."""
    parts = out.get('partitions')
    if not isinstance(parts, list) or not parts or 'high' not in parts[0]:
        return
    try:
        from sajha.core.state import get_state_store
        pos = get_state_store().get(f'stream:pos:{_stream_topic_name(conn, topic)}') or {}
    except Exception:
        pos = {}
    offsets = (pos or {}).get('offsets') if isinstance(pos, dict) else None
    if not offsets:
        return
    for p in parts:
        nxt = offsets.get(str(p['partition']))
        if nxt is not None:
            p['stream_offset'] = int(nxt)
            p['lag'] = max(0, int(p['high']) - int(nxt))
    out['lag'] = sum(p.get('lag', 0) for p in parts)


def test(conn: Connection) -> Dict[str, Any]:
    return _broker(conn).test(conn)


# ── decoding and masking ─────────────────────────────────────────────

def decode(raw: Optional[bytes], max_bytes: int = 8192, registry: Optional[Registry] = None) -> Any:
    """A message key or value through the default decoder chain (``confluent, json, text, binary``):
    JSON when it is JSON, else text, else a size-marked stub; the Confluent wire format through the
    connection's registry when it has one (Avro, JSON Schema, Protobuf)."""
    from sajha.streams.decoders import Chain, DecodeContext
    return Chain().decode(raw, DecodeContext(registry=registry, preview_bytes=min(48, max_bytes))).value


def mask_event(conn: Connection, value: Any) -> Any:
    """Apply the connection's masking rules to an event value (or its headers): a rule's ``column`` is a
    glob over top-level field names, or a dotted path (``customer.email``)."""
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
