"""
SAJHA MCP Server — broker drivers: a registry keyed by kind, pluggable like source kinds.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A broker kind is a :class:`~sajha.streams.brokers.base.BrokerDriver` subclass registered under its
kind name with :func:`register_broker`. The built-in kinds (``kafka``, ``activemq``) register through that same
call when their modules are imported; a plugin adds one the same way. Registering a driver also
registers a stream source kind of the same name (a :class:`~sajha.streams.sources.broker.BrokerSource`
over that driver) unless one is registered already, so a broker is a plug-in, not a fork
(docs/architecture/Streaming Tools.md §16.4).
"""

from __future__ import annotations

import importlib
import logging
import threading
from typing import Dict, List, Optional, Type

from sajha.streams.brokers.base import (BrokerDriver, BrokerError, BrokerReader, Capabilities, Destination,  # noqa: F401
                                        Option, Profile, QueueReader, RawMessage, Reconnecting, ReaderError,
                                        Start, Subscription, parse_destination, parse_start)

logger = logging.getLogger(__name__)

_DRIVERS: Dict[str, Type[BrokerDriver]] = {}
_lock = threading.Lock()
_builtins_loaded = False

#: modules whose import registers the built-in drivers (each calls register_broker)
_BUILTIN_MODULES = ('sajha.streams.brokers.kafka', 'sajha.streams.brokers.activemq')


def register_broker(kind: str, cls: Type[BrokerDriver], source: bool = True) -> None:
    """Register (or replace) the driver serving broker ``kind``; with ``source``, also a stream source
    kind of that name over it (unless a source kind of that name exists)."""
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError('a broker kind needs a name')
    if not (isinstance(cls, type) and issubclass(cls, BrokerDriver)):
        raise TypeError(f'broker kind {kind!r}: {cls!r} is not a BrokerDriver subclass')
    with _lock:
        _DRIVERS[kind.strip()] = cls
    try:                                    # a Data Connectors kind of the stream family
        from sajha.connectors.model import KINDS
        KINDS.setdefault(kind.strip(), 'stream')
    except Exception as e:
        logger.debug(f'broker {kind}: not added to the connector kinds: {e}')
    if source:
        from sajha.streams.sources.broker import register_broker_source
        register_broker_source(kind.strip())
    logger.debug(f'broker driver registered: {kind}')


def unregister_broker(kind: str) -> None:
    with _lock:
        _DRIVERS.pop(kind, None)


def _load_builtins() -> None:
    global _builtins_loaded
    if _builtins_loaded:
        return
    _builtins_loaded = True
    for mod in _BUILTIN_MODULES:
        try:
            importlib.import_module(mod)
        except Exception as e:
            logger.warning(f'broker driver module {mod} not loaded: {e}')


def kinds() -> List[str]:
    _load_builtins()
    with _lock:
        return sorted(_DRIVERS)


def driver_class(kind: str) -> Optional[Type[BrokerDriver]]:
    _load_builtins()
    with _lock:
        return _DRIVERS.get(kind)


def driver(kind: str) -> BrokerDriver:
    cls = driver_class(kind)
    if cls is None:
        raise BrokerError(f'no broker driver for kind {kind!r} (known: {", ".join(kinds()) or "none"})')
    return cls()
