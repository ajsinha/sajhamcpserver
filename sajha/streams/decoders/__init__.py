"""
SAJHA MCP Server — message decoders: a registry keyed by name, and decoder chains.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A decoder turns the bytes of a broker message's key or value (with its headers and content type)
into a JSON value. A :class:`Decoder` subclass is registered under its name with
:func:`register_decoder`; the built-in decoders (``confluent``, ``json``, ``protobuf``, ``text``,
``binary``) register through that same call when their modules are imported, so a plugin adds a
format the same way (docs/architecture/Streaming Tools.md §16.6).

A **decoder chain** is an ordered list of decoder names. Each decoder in turn either claims the
message (returns a value) or passes it on (returns :data:`PASS`). A broker connection names the chain
for values and the chain for keys, per connection or per topic; a chain is given as a list, a comma
list, or the name of a chain configured under ``streams.decoders.chains.<name>``. The default chain,
``confluent, json, text, binary``, decodes exactly as SAJHA decoded Kafka messages before the registry
existed, with the JSON hardening of §16.6 (caps, charset, large integers kept as text).

Every chain runs within ``streams.decoders.max_bytes`` (a larger message is not given to a decoder)
and ``streams.decoders.max_ms`` (checked when a decoder returns: a decoder is not interrupted, so the
size cap is what bounds the work). A failure becomes a size-marked stub with the reason, counted in
``sajha_stream_decode_failures_total{topic, decoder}`` and on the Topics page.
"""

from __future__ import annotations

import base64
import difflib
import importlib
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple, Type, Union

logger = logging.getLogger(__name__)

#: returned by a decoder that does not claim a message
PASS = object()

#: the chain used when a connection or topic names none
DEFAULT_CHAIN: Tuple[str, ...] = ('confluent', 'json', 'text', 'binary')

#: decoders whose output needs no ``_decoded_by`` marker (plain JSON or text)
PLAIN = ('json', 'text')

_BUILTIN_MODULES = ('sajha.streams.decoders.builtin', 'sajha.streams.decoders.protobuf')


class DecodeError(ValueError):
    """A decoder claimed a message and could not decode it: the message becomes a stub with this reason."""


@dataclass
class Decoded:
    """What a chain produced: the value, which decoder produced it, and whether it is a failure stub."""
    value: Any
    by: str = ''
    failed: bool = False
    reason: str = ''


@dataclass
class DecodeContext:
    """What a decoder may look at besides the bytes."""
    part: str = 'value'                       # 'key' or 'value'
    topic: str = ''                           # the stream topic base (metrics and the Topics page)
    destination: str = ''                     # the broker destination (``orders``)
    headers: Dict[str, str] = field(default_factory=dict)   # lower-cased names, text values
    content_type: str = ''
    registry: Any = None                      # a Schema Registry client (decoders/registry.py) or None
    options: Dict[str, Any] = field(default_factory=dict)   # decoder options (message types, json_lines, ...)
    preview_bytes: int = 48
    excluded_seconds: float = 0.0             # time a decoder spent fetching schemas (not decode time)


class Decoder:
    """One format. Subclasses set :attr:`name` and implement :meth:`decode`."""

    #: the name a chain uses
    name: str = ''
    #: one line saying what it decodes
    SUMMARY: str = ''

    def __init__(self, options: Optional[Dict[str, Any]] = None):
        self.options = dict(options or {})

    @classmethod
    def validate(cls, options: Dict[str, Any], part: str = 'value') -> List[str]:
        """Problems with the options this decoder reads ([] when fine). Run when a connection is saved."""
        return []

    def decode(self, raw: bytes, ctx: DecodeContext) -> Any:
        """The decoded value, a :class:`Decoded`, or :data:`PASS`; raise :class:`DecodeError` to fail."""
        return PASS


# ── the registry ───────────────────────────────────────────────────────

_DECODERS: Dict[str, Type[Decoder]] = {}
_lock = threading.Lock()
_builtins_loaded = False


def register_decoder(name: str, cls: Type[Decoder]) -> None:
    """Register (or replace) the class serving decoder ``name``."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError('a decoder needs a name')
    if not (isinstance(cls, type) and issubclass(cls, Decoder)):
        raise TypeError(f'decoder {name!r}: {cls!r} is not a Decoder subclass')
    with _lock:
        _DECODERS[name.strip()] = cls


def unregister_decoder(name: str) -> None:
    with _lock:
        _DECODERS.pop(name, None)


def _load_builtins() -> None:
    global _builtins_loaded
    if _builtins_loaded:
        return
    _builtins_loaded = True
    for mod in _BUILTIN_MODULES:
        try:
            importlib.import_module(mod)
        except Exception as e:                  # an optional package missing must not stop the rest
            logger.warning(f'decoder module {mod} not loaded: {e}')


def names() -> List[str]:
    _load_builtins()
    with _lock:
        return sorted(_DECODERS)


def decoder_class(name: str) -> Type[Decoder]:
    _load_builtins()
    with _lock:
        cls = _DECODERS.get(name)
    if cls is None:
        raise ValueError(f'unknown decoder {name!r}{did_you_mean(name, names())}')
    return cls


def did_you_mean(word: str, choices: Sequence[str]) -> str:
    near = difflib.get_close_matches(str(word), list(choices), n=1, cutoff=0.6)
    return f' (did you mean {near[0]!r}?)' if near else (f' (known: {", ".join(choices)})' if choices else '')


# ── chains ─────────────────────────────────────────────────────────────

def configured_chain(name: str) -> Optional[List[str]]:
    """A chain configured under ``streams.decoders.chains.<name>`` (a comma list), or None."""
    from sajha.core.config import _get
    raw = _get(f'streams.decoders.chains.{name}', '')
    if isinstance(raw, str) and raw.startswith('[') and raw.endswith(']'):
        raw = raw[1:-1].replace("'", '').replace('"', '')
    parts = [p.strip() for p in str(raw or '').split(',') if p.strip()]
    return parts or None


def chain_names(spec: Union[None, str, Sequence[str]]) -> List[str]:
    """The decoder names a chain spec means: None or ``default`` is the default chain; one name that is
    a configured chain is that chain; otherwise a list or comma list of decoder names."""
    if spec is None or spec == '' or spec == []:
        return list(configured_chain('default') or DEFAULT_CHAIN)
    if isinstance(spec, str):
        items = [p.strip() for p in spec.split(',') if p.strip()]
    elif isinstance(spec, (list, tuple)):
        items = [str(p).strip() for p in spec if str(p).strip()]
    else:
        raise ValueError(f'a decoder chain is a list of decoder names, not {type(spec).__name__}')
    if len(items) == 1 and items[0] not in names():
        named = configured_chain(items[0]) or (list(DEFAULT_CHAIN) if items[0] == 'default' else None)
        if named:
            return named
    return items


def check_chain(spec: Any, options: Optional[Dict[str, Any]] = None, part: str = 'value',
                where: str = 'decoders') -> List[str]:
    """Problems with a chain spec and the options its decoders read ([] when fine)."""
    try:
        items = chain_names(spec)
    except ValueError as e:
        return [f'{where}: {e}']
    out = []
    known = names()
    for n in items:
        if n not in known:
            out.append(f'{where}: unknown decoder {n!r}{did_you_mean(n, known)}')
            continue
        try:
            out.extend(f'{where}: {p}' for p in decoder_class(n).validate(dict(options or {}), part))
        except Exception as e:
            out.append(f'{where}: {n}: {e}')
    return out


class Chain:
    """An ordered list of decoders with the caps of ``streams.decoders.*``."""

    def __init__(self, spec: Union[None, str, Sequence[str]] = None, options: Optional[Dict[str, Any]] = None):
        self.names = chain_names(spec)
        self.options = dict(options or {})
        self.decoders = [decoder_class(n)(self.options) for n in self.names]

    def decode(self, raw: Optional[bytes], ctx: Optional[DecodeContext] = None) -> Decoded:
        if raw is None:
            return Decoded(None)
        ctx = ctx or DecodeContext()
        if not ctx.options:
            ctx.options = self.options
        if isinstance(raw, str):
            raw = raw.encode('utf-8')
        max_bytes, max_ms = _caps()
        if len(raw) > max_bytes and any(d.name != 'binary' for d in self.decoders):
            return self._failed(ctx, 'size', raw, f'{len(raw)} bytes, over streams.decoders.max_bytes ({max_bytes})')
        for d in self.decoders:
            t0 = time.perf_counter()
            ctx.excluded_seconds = 0.0
            try:
                out = d.decode(raw, ctx)
            except DecodeError as e:
                return self._failed(ctx, d.name, raw, str(e))
            except Exception as e:                      # a decoder's bug is a failure, never a crash
                return self._failed(ctx, d.name, raw, f'{e.__class__.__name__}: {str(e)[:200]}')
            if out is PASS:
                continue
            took = (time.perf_counter() - t0 - ctx.excluded_seconds) * 1000
            if took > max_ms:
                return self._failed(ctx, d.name, raw, f'took {int(took)} ms, over streams.decoders.max_ms ({max_ms})')
            if not isinstance(out, Decoded):
                out = Decoded(out, d.name)
            if not out.by:
                out.by = d.name
            if out.failed:
                _record_failure(ctx.topic, out.by, out.reason)
            return out
        return Decoded(binary_stub(raw, ctx.preview_bytes), 'binary')

    @staticmethod
    def _failed(ctx: DecodeContext, decoder: str, raw: bytes, reason: str) -> Decoded:
        _record_failure(ctx.topic, decoder, reason)
        return Decoded({'_encoded': decoder, 'bytes': len(raw), 'error': reason[:300]}, decoder, True, reason)


def _caps() -> Tuple[int, int]:
    try:
        from sajha.streams import settings
        return int(settings.get('decoders.max_bytes')), int(settings.get('decoders.max_ms'))
    except Exception:
        return 1048576, 1000


def binary_stub(raw: bytes, preview: int = 48) -> Dict[str, Any]:
    return {'_binary': True, 'bytes': len(raw), 'preview_base64': base64.b64encode(raw[:preview]).decode('ascii')}


def jsonable(v: Any) -> Any:
    """A decoded structure as JSON values: bytes as a size-marked stub, other objects as text."""
    if isinstance(v, dict):
        return {str(k): jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [jsonable(x) for x in v]
    if isinstance(v, (bytes, bytearray)):
        return {'_binary': True, 'bytes': len(v), 'preview_base64': base64.b64encode(bytes(v[:48])).decode('ascii')}
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    return str(v)                      # decimals, dates, UUIDs


# ── failures: the metric, the Topics page and a notice ────────────────

_failures: Dict[str, Dict[str, Dict[str, Any]]] = {}
_flock = threading.Lock()
_noticed: Dict[str, float] = {}
NOTICE_EVERY_SECONDS = 300


def _record_failure(topic: str, decoder: str, reason: str) -> None:
    topic = topic or '(none)'
    try:
        from sajha.streams import metrics as M
        M.DECODE_FAILURES.inc((topic, decoder))
    except Exception:
        pass
    now = time.time()
    with _flock:
        per = _failures.setdefault(topic, {})
        entry = per.setdefault(decoder, {'count': 0, 'last_reason': '', 'last_at': 0.0})
        entry['count'] += 1
        entry['last_reason'] = reason[:300]
        entry['last_at'] = now
        if len(_failures) > 2000:                       # bounded: forget the oldest topics
            for t in sorted(_failures, key=lambda k: max(e['last_at'] for e in _failures[k].values()))[:500]:
                _failures.pop(t, None)
        due = now - _noticed.get(topic, 0.0) >= NOTICE_EVERY_SECONDS
        if due:
            _noticed[topic] = now
    if due and topic != '(none)':
        try:
            from sajha import notices
            notices.raise_notice(f'streams.decode_failures:{topic}', severity='info', source='streams',
                                 title=f'Messages of {topic} could not be decoded',
                                 detail=(f'The {decoder} decoder failed: {reason[:300]}. The events carry a stub with '
                                         'the reason; check the decoder chain and the schema (Streams > Topics).'),
                                 link='/admin/streams/topics', ttl_minutes=60)
        except Exception:
            pass


def failures(topic: Optional[str] = None) -> Dict[str, Any]:
    """Decode failures this worker counted: ``{topic: {decoder: {count, last_reason, last_at}}}``."""
    with _flock:
        if topic is not None:
            return {k: dict(v) for k, v in (_failures.get(topic) or {}).items()}
        return {t: {k: dict(v) for k, v in per.items()} for t, per in _failures.items()}


def reset_for_tests() -> None:
    with _flock:
        _failures.clear()
        _noticed.clear()
