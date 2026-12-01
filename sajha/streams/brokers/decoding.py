"""
SAJHA MCP Server — the decoding options every broker kind shares, and the chains of one destination.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Decoding is separate from brokers (docs/architecture/Streaming Tools.md §16.2): every driver includes
:data:`DECODING_OPTIONS` in its ``OPTIONS``, and the generic source asks :func:`decoding_for` which
value chain, key chain and decoder options apply to one destination. Precedence, most specific first:
the stream source's own settings (a tool over one topic), a per-topic entry of the connection
(``topic_value_decoders``, ``topic_key_decoders``, ``topic_message_types``, ``json_lines_topics``,
globs over destination names), the connection's ``value_decoders`` and ``key_decoders``, the default chain.
"""

from __future__ import annotations

import fnmatch
from typing import Any, Dict, List, Optional, Tuple

from sajha.streams.brokers.base import Option, as_bool, as_list

DECODING_OPTIONS = (
    Option('value_decoders', 'list', group='decoding',
           help='The decoder chain for values: decoder names, or a chain named in streams.decoders.chains. '
                'Empty: confluent, json, text, binary.'),
    Option('key_decoders', 'list', group='decoding', help='The decoder chain for keys (empty: the default chain).'),
    Option('topic_value_decoders', 'object', group='decoding',
           help='{"<topic glob>": "<chain>"}: a value chain per topic.'),
    Option('topic_key_decoders', 'object', group='decoding', help='{"<topic glob>": "<chain>"}: a key chain per topic.'),
    Option('json_lines_topics', 'list', group='decoding', help='Topic globs whose values are JSON Lines (one record per line).'),
    Option('protobuf_descriptor_file', 'path', group='decoding',
           help='A descriptor set (.desc, protoc --descriptor_set_out) for the protobuf decoder.'),
    Option('protobuf_message_type', group='decoding', help='The message type of values (package.Message).'),
    Option('protobuf_key_message_type', group='decoding', help='The message type of keys.'),
    Option('topic_message_types', 'object', group='decoding', help='{"<topic glob>": "<package.Message>"} per topic.'),
)

#: settings a stream source may carry to override the connection for its one destination
SOURCE_DECODING_KEYS = ('value_decoders', 'key_decoders', 'json_lines', 'protobuf_message_type',
                        'protobuf_key_message_type')


def _match(mapping: Any, name: str) -> Optional[str]:
    if not isinstance(mapping, dict):
        return None
    for glob, value in mapping.items():
        if fnmatch.fnmatchcase(name.lower(), str(glob).lower()):
            return value
    return None


def decoding_for(options: Dict[str, Any], destination: str,
                 settings: Optional[Dict[str, Any]] = None) -> Tuple[Any, Any, Dict[str, Any]]:
    """(value chain spec, key chain spec, decoder options) for one destination."""
    s = settings or {}
    value = s.get('value_decoders') or _match(options.get('topic_value_decoders'), destination) \
        or options.get('value_decoders') or None
    key = s.get('key_decoders') or _match(options.get('topic_key_decoders'), destination) \
        or options.get('key_decoders') or None
    jl = s.get('json_lines')
    if jl is None:
        jl = any(fnmatch.fnmatchcase(destination.lower(), g.lower()) for g in as_list(options.get('json_lines_topics')))
    dec: Dict[str, Any] = {'json_lines': as_bool(jl)}
    if options.get('protobuf_descriptor_file'):
        dec['protobuf_descriptor_file'] = str(options['protobuf_descriptor_file'])
    mtype = s.get('protobuf_message_type') or _match(options.get('topic_message_types'), destination) \
        or options.get('protobuf_message_type')
    if mtype:
        dec['protobuf_message_type'] = str(mtype)
    ktype = s.get('protobuf_key_message_type') or options.get('protobuf_key_message_type')
    if ktype:
        dec['protobuf_key_message_type'] = str(ktype)
    return value, key, dec


def check_decoding(options: Dict[str, Any], settings: Optional[Dict[str, Any]] = None,
                   where: str = 'options') -> List[str]:
    """Problems with the decoder chains and decoder options of a connection (or a source's overrides)."""
    from sajha.streams.decoders import check_chain
    out: List[str] = []
    s = settings or {}
    base = dict(options)
    if s:
        base.update({k: v for k, v in s.items() if k in ('protobuf_message_type', 'protobuf_key_message_type')})
    dec = {k: base.get(k) for k in ('protobuf_descriptor_file', 'protobuf_message_type', 'protobuf_key_message_type')
           if base.get(k)}
    src = s if s else options
    if src.get('value_decoders'):
        out += check_chain(src['value_decoders'], dec, 'value', f'{where}.value_decoders')
    if src.get('key_decoders'):
        out += check_chain(src['key_decoders'], dec, 'key', f'{where}.key_decoders')
    if not s:
        for part, opt in (('value', 'topic_value_decoders'), ('key', 'topic_key_decoders')):
            for glob, chain in (options.get(opt) or {}).items() if isinstance(options.get(opt), dict) else ():
                d = dict(dec)
                t = _match(options.get('topic_message_types'), str(glob))
                if t and part == 'value':
                    d['protobuf_message_type'] = t
                out += check_chain(chain, d, part, f'{where}.{opt}.{glob}')
        for glob, mtype in (options.get('topic_message_types') or {}).items() \
                if isinstance(options.get('topic_message_types'), dict) else ():
            if not options.get('protobuf_descriptor_file'):
                out.append(f'{where}.topic_message_types: needs protobuf_descriptor_file')
                break
            from sajha.streams.decoders.protobuf import ProtobufDecoder
            out += [f'{where}.topic_message_types.{glob}: {p}' for p in
                    ProtobufDecoder.validate(dict(dec, protobuf_message_type=mtype), 'value')]
    return out
