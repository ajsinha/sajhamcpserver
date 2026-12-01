"""
SAJHA MCP Server — the built-in decoders: ``confluent``, ``json``, ``text`` and ``binary``.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

``confluent, json, text, binary`` is the default chain; together they decode as SAJHA's Kafka source
always has (docs/architecture/Streaming Tools.md §8), with the JSON hardening of §16.6.

* ``confluent``: the Confluent Schema Registry wire format (magic byte 0, a four-byte schema id).
  Avro (``fastavro``) and JSON Schema decoded as before; Protobuf through decoders/protobuf.py.
  Without a registry, or with an unknown id, a stub ``{"_encoded": "schema-registry", ...}`` with the
  reason (counted as a failure).
* ``json``: text that looks like JSON, in the charset of the content type (UTF-8 when none);
  integers beyond 2^53 and numbers too large for a float kept as text; a depth cap; NaN and Infinity
  are not JSON and stay text. With the ``json_lines`` option, one record per line, as a list.
* ``text``: any text in the charset (UTF-8 when none).
* ``binary``: the end of the chain: a size-marked stub with a short base64 preview.
"""

from __future__ import annotations

import io
import json
import re
import time
from typing import Any, Dict, List

from sajha.streams.decoders import (PASS, DecodeContext, DecodeError, Decoded, Decoder, binary_stub, jsonable,
                                    register_decoder)

_CHARSET = re.compile(r'charset\s*=\s*"?([A-Za-z0-9._:-]+)"?', re.I)
_SAFE_INT = 2 ** 53


def charset_of(ctx: DecodeContext) -> str:
    """The charset a content type names (``application/json; charset=iso-8859-1``), else UTF-8."""
    ct = ctx.content_type or ctx.headers.get('content-type', '') or ''
    m = _CHARSET.search(ct)
    if m:
        import codecs
        try:
            return codecs.lookup(m.group(1)).name
        except LookupError:
            pass
    return 'utf-8'


def _setting(key: str, default: Any) -> Any:
    try:
        from sajha.streams import settings
        return settings.get(key)
    except Exception:
        return default


class ConfluentDecoder(Decoder):
    name = 'confluent'
    SUMMARY = 'The Confluent Schema Registry wire format: Avro, JSON Schema and Protobuf.'

    def decode(self, raw: bytes, ctx: DecodeContext) -> Any:
        if not (len(raw) >= 5 and raw[0] == 0):
            return PASS
        schema_id = int.from_bytes(raw[1:5], 'big')
        stub = {'_encoded': 'schema-registry', 'schema_id': schema_id, 'bytes': len(raw)}
        reg = ctx.registry
        if reg is None:
            note = 'the connection has no schema_registry_url'
            return Decoded(dict(stub, note=note), 'confluent', True, note)
        try:
            t0 = time.perf_counter()
            entry = reg.schema(schema_id)
            ctx.excluded_seconds += time.perf_counter() - t0
            if entry['type'] == 'AVRO':
                import fastavro
                return Decoded(jsonable(fastavro.schemaless_reader(io.BytesIO(raw[5:]), entry['parsed'])),
                               'confluent-avro')
            if entry['type'] == 'JSON':
                return Decoded(json.loads(raw[5:].decode('utf-8')), 'confluent-json')
            if entry['type'] == 'PROTOBUF':
                if not _setting('decoders.protobuf.enabled', True):
                    note = 'Protobuf decoding is off (streams.decoders.protobuf.enabled)'
                    return Decoded(dict(stub, schema_type='PROTOBUF', note=note), 'confluent-protobuf', True, note)
                from sajha.streams.decoders.protobuf import decode_confluent
                msg_class, rest = decode_confluent(reg, schema_id, raw[5:], ctx)
                return Decoded(_to_dict(msg_class, rest), 'confluent-protobuf')
            note = f'schema type {entry["type"]} is not decoded'
            return Decoded(dict(stub, schema_type=entry['type'], note=note), 'confluent', True, note)
        except Exception as e:
            reason = f'{e.__class__.__name__}: {str(e)[:200]}'
            return Decoded(dict(stub, error=reason), 'confluent', True, reason)


def _to_dict(msg_class: Any, payload: bytes) -> Dict[str, Any]:
    from sajha.streams.decoders.protobuf import message_to_json
    msg = msg_class()
    msg.ParseFromString(payload)
    return message_to_json(msg)


class JsonDecoder(Decoder):
    name = 'json'
    SUMMARY = 'JSON text (charset from the content type; size and depth caps; large numbers kept as text).'

    @classmethod
    def validate(cls, options: Dict[str, Any], part: str = 'value') -> List[str]:
        jl = options.get('json_lines')
        return [] if jl in (None, True, False) else ['json_lines: true or false']

    def decode(self, raw: bytes, ctx: DecodeContext) -> Any:
        try:
            text = raw.decode(charset_of(ctx))
        except (UnicodeDecodeError, LookupError):
            return PASS
        if ctx.options.get('json_lines') and ctx.part == 'value':
            lines = [ln for ln in text.splitlines() if ln.strip()]
            if not lines or lines[0].strip()[:1] not in ('{', '['):
                return PASS
            out = []
            for i, ln in enumerate(lines):
                try:
                    out.append(self._loads(ln.strip()))
                except ValueError as e:
                    raise DecodeError(f'JSON Lines: line {i + 1} is not JSON ({str(e)[:100]})')
            return Decoded(out, 'json-lines')
        s = text.strip()
        if s[:1] in ('{', '[', '"') or s in ('true', 'false', 'null') or _numberish(s):
            try:
                return self._loads(s)
            except DecodeError:
                raise
            except ValueError:
                return PASS
        return PASS

    def _loads(self, s: str) -> Any:
        as_text = bool(_setting('decoders.json.big_numbers_as_text', True))

        def parse_int(x: str) -> Any:
            n = int(x)
            return x if as_text and abs(n) > _SAFE_INT else n

        def parse_float(x: str) -> Any:
            f = float(x)
            return x if as_text and f in (float('inf'), float('-inf')) else f

        def parse_constant(x: str) -> Any:
            raise ValueError(f'{x} is not JSON')
        try:
            value = json.loads(s, parse_int=parse_int, parse_float=parse_float, parse_constant=parse_constant)
        except RecursionError:
            raise DecodeError('JSON nested too deeply to parse')
        limit = int(_setting('decoders.max_depth', 64))
        if _depth(value, limit) > limit:
            raise DecodeError(f'JSON nested deeper than streams.decoders.max_depth ({limit})')
        return value


def _depth(value: Any, limit: int) -> int:
    """Nesting depth of a parsed value, stopping once past ``limit``."""
    deepest, stack = 0, [(value, 1)]
    while stack:
        v, d = stack.pop()
        if isinstance(v, (dict, list)):
            deepest = max(deepest, d)
            if deepest > limit:
                return deepest
            stack.extend((x, d + 1) for x in (v.values() if isinstance(v, dict) else v))
    return deepest


def _numberish(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


class TextDecoder(Decoder):
    name = 'text'
    SUMMARY = 'Any text, in the charset of the content type (UTF-8 when none).'

    def decode(self, raw: bytes, ctx: DecodeContext) -> Any:
        try:
            return raw.decode(charset_of(ctx))
        except (UnicodeDecodeError, LookupError):
            return PASS


class BinaryDecoder(Decoder):
    name = 'binary'
    SUMMARY = 'Anything: a size-marked stub with a short base64 preview (the end of a chain).'

    def decode(self, raw: bytes, ctx: DecodeContext) -> Any:
        return Decoded(binary_stub(raw, max(0, min(48, ctx.preview_bytes))), 'binary')


for _cls in (ConfluentDecoder, JsonDecoder, TextDecoder, BinaryDecoder):
    register_decoder(_cls.name, _cls)
