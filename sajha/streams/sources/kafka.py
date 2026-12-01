"""
SAJHA MCP Server — the ``kafka`` source: one topic of a broker connection in Data Connectors.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Settings (``stream.source``, written by the connection's generated ``<id>__stream`` tool)::

    {"type": "kafka", "connection": "<connection id>", "topic_argument": "topic"}
    {"type": "kafka", "connection": "<connection id>", "topic": "<broker topic>"}   # one fixed topic

plus the optional settings of the generic broker source (``start``, decoder chains, ``key_from``;
sajha/streams/sources/broker.py). The broker topic is the fixed ``topic`` when given (a tool over one
topic, as Studio's Stream creator writes), else the subscription's ``topic`` argument; either is
checked against the connection's allowlist.

This is :class:`~sajha.streams.sources.broker.BrokerSource` over the Kafka driver
(sajha/streams/brokers/kafka.py). The source never changes the broker: it assigns partitions by hand
(no consumer-group membership), uses a throwaway group id, never commits, and keeps its offsets in the
stream's stored position so the next lease holder resumes where it stopped.

* **Peek** (a topic without the materialize mark): the source runs only while someone reads; on
  first start it reads the last messages of each partition (up to the topic's retention, at most
  500), then follows the head.
* **Materialized** (an administrator's mark on the Topics page): the stream service keeps the
  source running with no reader, from the earliest offset, so the state view, digests and watches
  cover the topic.

Masking (the connection's rules) is applied to every value, and to headers, before it enters the log.
"""

from __future__ import annotations

from sajha.streams.sources import register_source_kind
from sajha.streams.sources.broker import POLL_BATCH, POLL_SECONDS, TAIL_LIMIT, BrokerSource  # noqa: F401


class KafkaSource(BrokerSource):
    kind = 'kafka'
    SUMMARY = 'One topic of a Kafka connection in Data Connectors (read-only: nothing is committed).'
    FORM = [
        {'name': 'connection', 'label': 'Connection', 'type': 'connection', 'connector_kind': 'kafka',
         'required': True},
        {'name': 'topic', 'label': 'Broker topic', 'type': 'broker_topic', 'of': 'connection', 'required': True,
         'help': "From the connection's topic allowlist."},
    ]
    EVENT_FIELDS = ['$.key', '$.partition', '$.offset', '$.timestamp']


register_source_kind('kafka', KafkaSource)

# the driver registers after the source kind, so the generic source never replaces this one
import sajha.streams.brokers.kafka  # noqa: E402,F401
