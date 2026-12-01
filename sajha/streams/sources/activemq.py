"""
SAJHA MCP Server — the ``activemq`` source: one topic or queue of an ActiveMQ connection in Data Connectors.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Settings (``stream.source``, written by the connection's generated ``<id>__stream`` tool or by Studio's
Stream creator)::

    {"type": "activemq", "connection": "<connection id>", "topic_argument": "topic"}
    {"type": "activemq", "connection": "<connection id>", "topic": "queue/<name>", "selector": "region = 'EU'"}

plus the optional settings of the generic broker source (``start``, decoder chains, ``key_from``;
sajha/streams/sources/broker.py). The destination is ``topic/<name>`` or ``queue/<name>``, checked
against the connection's allowlist. ``selector`` is a JMS selector pushed to the broker, checked
against a small grammar when the tool is loaded (sajha/streams/brokers/jms_selector.py); it is
configuration, never a tool argument. Without ``key_from``, an event's key is its message id.

This is :class:`~sajha.streams.sources.broker.BrokerSource` over the ActiveMQ driver
(sajha/streams/brokers/activemq.py): a topic through a non-durable subscription from now, a queue
browsed (never consumed) while someone reads. Queues are peek only.
"""

from __future__ import annotations

from sajha.streams.sources import register_source_kind
from sajha.streams.sources.broker import BrokerSource


class ActiveMQSource(BrokerSource):
    kind = 'activemq'
    SUMMARY = ('One topic or queue of an ActiveMQ connection in Data Connectors (read-only: a topic through a '
               'non-durable subscription, a queue browsed; nothing is consumed).')
    FORM = [
        {'name': 'connection', 'label': 'Connection', 'type': 'connection', 'connector_kind': 'activemq',
         'required': True},
        {'name': 'topic', 'label': 'Destination', 'type': 'broker_topic', 'of': 'connection', 'required': True,
         'help': "topic/<name> or queue/<name>, from the connection's allowlist."},
        {'name': 'selector', 'label': 'Selector', 'type': 'text', 'required': False,
         'help': "A JMS selector the broker applies, such as region = 'EU' AND priority > 4 "
                 "(headers and properties compared with literals)."},
    ]
    EVENT_FIELDS = ['$.key', '$.message_id', '$.timestamp']


register_source_kind('activemq', ActiveMQSource)

# the driver registers after the source kind, so the generic source never replaces this one
import sajha.streams.brokers.activemq  # noqa: E402,F401
