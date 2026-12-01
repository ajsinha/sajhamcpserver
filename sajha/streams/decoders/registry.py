"""
SAJHA MCP Server — a Confluent-compatible Schema Registry client for the decoders.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

The registry of a broker connection: ``options.schema_registry_url``, basic auth with
``options.schema_registry_user`` and ``secrets.schema_registry_password``. Schemas are fetched by id
once per process (an id never changes) through the connector's own HTTP client: the administrator
sets the URL, as for the vector stores. Protobuf schemas are fetched as serialized descriptors
(``?format=serialized``) with their references (decoders/protobuf.py).
"""

from __future__ import annotations

import json
import threading
from typing import Any, Dict, Optional, Tuple

from sajha.streams.brokers.base import BrokerError

_TIMEOUT = 10.0


class Registry:
    _cache: Dict[Tuple[str, int], Dict[str, Any]] = {}
    _lock = threading.Lock()

    def __init__(self, conn: Any):
        self.conn = conn
        self.url = str(conn.options.get('schema_registry_url') or '').rstrip('/')

    def _auth(self):
        user = self.conn.options.get('schema_registry_user')
        ref = self.conn.secrets.get('schema_registry_password')
        if not user and not ref:
            return None
        from sajha.federation.security import secrets
        return (str(user or ''), (secrets().resolve(ref) or '') if ref else '')

    def _get(self, path: str) -> Any:
        import httpx
        r = httpx.get(self.url + path, auth=self._auth(), timeout=getattr(self.conn, 'timeout_seconds', 0) or _TIMEOUT,
                      headers={'Accept': 'application/vnd.schemaregistry.v1+json'})
        if r.status_code >= 400:
            raise BrokerError(f'the schema registry answered {r.status_code} for {path}')
        return r.json()

    def schema(self, schema_id: int) -> Dict[str, Any]:
        key = (self.url, int(schema_id))
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            return hit
        doc = self._get(f'/schemas/ids/{int(schema_id)}')
        kind = str(doc.get('schemaType') or 'AVRO').upper()
        entry: Dict[str, Any] = {'type': kind, 'raw': doc.get('schema')}
        if kind == 'AVRO':
            import fastavro
            entry['parsed'] = fastavro.parse_schema(json.loads(doc['schema']))
        with self._lock:
            if len(self._cache) > 2000:
                self._cache.clear()
            self._cache[key] = entry
        return entry

    def latest(self, subject: str) -> Optional[Dict[str, Any]]:
        try:
            doc = self._get(f'/subjects/{subject}/versions/latest')
        except BrokerError:
            return None
        kind = str(doc.get('schemaType') or 'AVRO').upper()
        out: Dict[str, Any] = {'subject': subject, 'version': doc.get('version'), 'id': doc.get('id'), 'type': kind}
        if kind == 'AVRO':
            try:
                s = json.loads(doc.get('schema') or '{}')
                out['name'] = s.get('name')
                out['fields'] = [{'name': f.get('name'), 'type': f.get('type')} for f in (s.get('fields') or [])][:100]
            except Exception:
                pass
        elif kind == 'PROTOBUF':
            try:
                from sajha.streams.decoders.protobuf import registry_message_names
                out['messages'] = registry_message_names(self, int(doc.get('id')))
            except Exception:
                pass
        return out


def registry_for(conn: Any) -> Optional[Registry]:
    return Registry(conn) if conn.options.get('schema_registry_url') else None
