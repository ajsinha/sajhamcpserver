"""
SAJHA MCP Server — stream source kinds: a registry keyed by kind, pluggable like tools.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A source kind is a :class:`~sajha.streams.sources.base.StreamSource` subclass registered under
its kind name with :func:`register_source_kind`. The built-in kinds (``internal``, ``poll``,
``kafka``, ``activemq``, ``federated``, ``change_feed``) register through that same call when their modules are imported; core keeps no list of
kinds to edit. A third party adds a kind either by naming its class in a streaming tool's
``stream.source.implementation`` (a dotted path resolved with importlib, as a tool's
``implementation`` is) or by shipping a plugin whose Python files call
:func:`register_source_kind` when the plugin loader executes them
(docs/architecture/Streaming Tools.md §1A).
"""

from __future__ import annotations

import importlib
import logging
import threading
from typing import Dict, List, Optional, Type

from sajha.streams.sources.base import StreamSource

logger = logging.getLogger(__name__)

_KINDS: Dict[str, Type[StreamSource]] = {}
_lock = threading.Lock()
_builtins_loaded = False

#: modules whose import registers the built-in kinds (each calls register_source_kind)
_BUILTIN_MODULES = ('sajha.streams.sources.internal', 'sajha.streams.sources.poll',
                    'sajha.streams.sources.kafka', 'sajha.streams.sources.activemq',
                    'sajha.streams.sources.federated',
                    'sajha.streams.sources.change_feed')


def register_source_kind(kind: str, cls: Type[StreamSource]) -> None:
    """Register (or replace) the class serving ``kind``."""
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError('a source kind needs a name')
    if not (isinstance(cls, type) and issubclass(cls, StreamSource)):
        raise TypeError(f'source kind {kind!r}: {cls!r} is not a StreamSource subclass')
    with _lock:
        _KINDS[kind.strip()] = cls
    logger.debug(f'stream source kind registered: {kind}')


def unregister_source_kind(kind: str) -> None:
    with _lock:
        _KINDS.pop(kind, None)


def _load_builtins() -> None:
    global _builtins_loaded
    if _builtins_loaded:
        return
    _builtins_loaded = True
    for mod in _BUILTIN_MODULES:
        try:
            importlib.import_module(mod)
        except Exception as e:                  # an optional driver missing must not stop the rest
            logger.warning(f'stream source module {mod} not loaded: {e}')


def kinds() -> List[str]:
    _load_builtins()
    with _lock:
        return sorted(_KINDS)


def source_class(source: dict) -> Type[StreamSource]:
    """The class for a ``stream.source`` block: its ``implementation`` (dotted path) when given,
    else the class registered for its ``type``."""
    impl = source.get('implementation') if isinstance(source, dict) else None
    if impl:
        module_path, _, class_name = str(impl).rpartition('.')
        if not module_path:
            raise ValueError(f'stream.source.implementation {impl!r} is not a dotted path')
        cls = getattr(importlib.import_module(module_path), class_name)
        if not (isinstance(cls, type) and issubclass(cls, StreamSource)):
            raise TypeError(f'{impl} is not a StreamSource subclass')
        return cls
    _load_builtins()
    kind = str((source or {}).get('type') or '')
    with _lock:
        cls: Optional[Type[StreamSource]] = _KINDS.get(kind)
    if cls is None:
        raise ValueError(f'unknown stream source kind {kind!r} (known: {", ".join(kinds()) or "none"})')
    return cls
