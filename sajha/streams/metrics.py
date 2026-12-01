"""
SAJHA MCP Server — stream metric families (``/metrics``; docs/architecture/Observability.md).
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Labelled by streaming tool (a bounded set: the catalog), never by argument or user, so a feed with
many keys or many readers cannot blow up the series count. The one exception is the decode-failure
counter, labelled by topic and decoder: broker topics are bounded by connection allowlists and by an
administrator enabling each one. Opens and reads are also tool
calls and carry the ``sajha_tool_*`` families like any tool.
"""

from __future__ import annotations

from sajha.observability import metrics as _m

EVENTS = _m.Counter(_m.REGISTRY, 'sajha_stream_events_total',
                    'Events appended to stream event logs, by streaming tool.', ('tool',))
READS = _m.Counter(_m.REGISTRY, 'sajha_stream_reads_total',
                   'Stream results served (opens and reads), by streaming tool, mode and stop reason.',
                   ('tool', 'mode', 'stop_reason'))
CONFLATED = _m.Counter(_m.REGISTRY, 'sajha_stream_events_conflated_total',
                       'Events dropped by conflation (a later event for the same key in the interval replaced them), '
                       'by streaming tool.', ('tool',))
GAPS = _m.Counter(_m.REGISTRY, 'sajha_stream_gaps_total',
                  'Stream results that reported a gap, by streaming tool and reason.', ('tool', 'reason'))
WAIT = _m.Histogram(_m.REGISTRY, 'sajha_stream_read_wait_seconds',
                    'Time a stream read waited for events (long-poll), by streaming tool.', ('tool',))
WATCH_FIRES = _m.Counter(_m.REGISTRY, 'sajha_stream_watch_fires_total',
                         'Stream watch fires, by streaming tool.', ('tool',))
SOURCE_ERRORS = _m.Counter(_m.REGISTRY, 'sajha_stream_source_errors_total',
                           'Stream source ticks that ended in an error, by streaming tool.', ('tool',))
SUBSCRIPTIONS = _m.Gauge(_m.REGISTRY, 'sajha_stream_subscriptions',
                         'Open stream subscriptions on the server (as this worker last counted them).')
SOURCES_HERE = _m.Gauge(_m.REGISTRY, 'sajha_stream_sources_here',
                        'Stream sources this worker runs (it holds their source lease).')
LIVE_TOPICS = _m.Gauge(_m.REGISTRY, 'sajha_stream_topics',
                       'Live stream topics (as this worker last counted them).')
DECODE_FAILURES = _m.Counter(_m.REGISTRY, 'sajha_stream_decode_failures_total',
                             'Broker message keys or values that could not be decoded (each became a stub with the '
                             'reason), by stream topic and decoder. Topics are bounded: a broker topic is served only '
                             'when its connection allows it and an administrator enables it.', ('topic', 'decoder'))
