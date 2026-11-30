"""
SAJHA MCP Server — stream cursors: the read position, held by the client, signed by the server.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A cursor is ``c1.<body>.<mac>``: the body names the subscription, its topic, the owner, the last
sequence number delivered and the issue time; the MAC is HMAC-SHA256 under the cursor secret, in
the style of MRTR request state (sajha/core/mcp_mrtr.py). Any worker can verify one, so a read
continues on whichever worker takes it, and the stateless 2026-07-28 path needs no per-consumer
server state to resume.

The secret is ``streams.cursor_secret``. With the memory state backend (one process) and no secret
configured, one is derived from the server's session secret; with a shared backend the gate keeps
streams off until a secret is set (sajha/streams/gate.py), since every worker must share it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any, Dict, Optional

PREFIX = 'c1'
_MAX_LEN = 4096
_secret_cache: Optional[bytes] = None


class CursorError(ValueError):
    """A cursor that is malformed, tampered with, expired or not the caller's."""


def _secret() -> bytes:
    global _secret_cache
    if _secret_cache is None:
        from sajha.streams import settings
        configured = (settings.configured('cursor_secret') or '').strip()
        if configured:
            seed = configured.encode('utf-8')
        else:
            try:
                from sajha.core.config import get_settings
                base = (get_settings().secret_key or '').strip()
            except Exception:
                base = ''
            seed = base.encode('utf-8') if base else os.urandom(32)
        _secret_cache = hmac.new(seed, b'sajha/streams/cursor/v1', hashlib.sha256).digest()
    return _secret_cache


def reset_secret_cache() -> None:
    global _secret_cache
    _secret_cache = None


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def sign(*, sub: str, topic: str, owner: str, seq: int) -> str:
    body = _b64e(json.dumps({'i': sub, 't': topic, 'o': owner, 's': int(seq), 'x': int(time.time())},
                            separators=(',', ':'), sort_keys=True).encode('utf-8'))
    mac = hmac.new(_secret(), f'{PREFIX}.{body}'.encode('ascii'), hashlib.sha256).digest()
    return f'{PREFIX}.{body}.{_b64e(mac)}'


def verify(token: Any, *, owner: str, max_age_seconds: int, sub: Optional[str] = None) -> Dict[str, Any]:
    """The cursor's payload ``{i, t, o, s, x}``, or :class:`CursorError`."""
    if not isinstance(token, str) or len(token) > _MAX_LEN or token.count('.') != 2:
        raise CursorError('the cursor is malformed')
    prefix, body, mac = token.split('.')
    if prefix != PREFIX:
        raise CursorError('the cursor is from an unsupported version')
    try:
        given = _b64d(mac)
    except Exception:
        raise CursorError('the cursor is malformed')
    expected = hmac.new(_secret(), f'{prefix}.{body}'.encode('ascii', 'replace'), hashlib.sha256).digest()
    if not hmac.compare_digest(given, expected):
        raise CursorError('the cursor failed integrity verification')
    try:
        payload = json.loads(_b64d(body))
    except Exception:
        raise CursorError('the cursor is malformed')
    if payload.get('o') != owner:
        raise CursorError('the cursor belongs to another caller')
    if sub is not None and payload.get('i') != sub:
        raise CursorError('the cursor belongs to another subscription')
    if time.time() - float(payload.get('x') or 0) > max_age_seconds:
        raise CursorError('the cursor has expired; open the stream again')
    return payload
