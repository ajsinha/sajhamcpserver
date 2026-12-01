"""
SAJHA MCP Server — the stream source base class.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A source fills one topic's event log. Exactly one worker runs it, holding the topic's source lease
(sajha/streams/service.py); the service calls :meth:`start` when it takes the lease, :meth:`tick`
about once a second while it holds it, and :meth:`stop` when it loses or gives up the lease. A
source hands new items to ``emit`` as dicts ``{"id", "time", "data"}`` (``id`` and ``time``
optional) and keeps what it needs to resume in :meth:`position`, which the service stores and
passes back to the next holder.

The base class asks little: start from a stored position, emit events, report health, stop when
told. Everything else (masking, the log, the state view, watches, hints) is the service's.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

Emit = Callable[[List[Dict[str, Any]]], None]


class SourceError(RuntimeError):
    """A source cannot produce (an upstream error); reported in results, never raised to a reader."""


class StreamSource:
    #: the kind name this class is registered under (informational)
    kind: str = ''

    # -- form metadata (optional; read by Studio's Stream creator) -----------
    #: one line saying what the kind streams
    SUMMARY: str = ''
    #: the ``stream.source`` settings a form asks for, each
    #: ``{"name", "label", "type", "required"?, "help"?, "default"?, "choices"?, "min_setting"?}``; ``type`` is
    #: text, integer, number, choice, multichoice, path, tool, arguments, connection, broker_topic or resource.
    #: None: the kind declares no form, and the creator asks for its settings as a JSON object.
    FORM: Optional[List[Dict[str, Any]]] = None
    #: paths into an event's data that make good key fields (the poll source derives them from the tool)
    EVENT_FIELDS: List[str] = []

    @classmethod
    def form(cls) -> Optional[List[Dict[str, Any]]]:
        """The settings form of this kind (a copy of :attr:`FORM`), or None when it declares none."""
        return [dict(f) for f in cls.FORM] if cls.FORM is not None else None

    def __init__(self, topic: Any, settings: Dict[str, Any], emit: Emit,
                 position: Optional[Dict[str, Any]] = None):
        self.topic = topic                  # sajha.streams.service.Topic
        self.settings = dict(settings or {})
        self.emit = emit
        self.state: Dict[str, Any] = dict(position or {})
        self.last_error = ''
        self.last_ok: Optional[float] = None
        self.started: Optional[float] = None

    # -- validation (at tool load, before any run) --------------------------

    @classmethod
    def validate(cls, settings: Dict[str, Any]) -> List[str]:
        """Problems with a ``stream.source`` block ([] when fine)."""
        return []

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self.started = time.time()

    def prime(self) -> None:
        """Fill the log once, synchronously, when it is empty at open (so one call gives a useful
        answer). Default: nothing."""

    def tick(self, now: float) -> None:
        """Called about once a second on the lease holder."""

    def stop(self) -> None:
        pass

    def position(self) -> Dict[str, Any]:
        """What the next holder needs to resume (JSON)."""
        return dict(self.state)

    def health(self) -> Dict[str, Any]:
        return {'kind': self.kind, 'ok': not self.last_error, 'error': self.last_error,
                'last_ok': self.last_ok, 'started': self.started}

    def _ok(self) -> None:
        self.last_error, self.last_ok = '', time.time()

    def _fail(self, error: Any) -> None:
        self.last_error = str(error)[:500]
