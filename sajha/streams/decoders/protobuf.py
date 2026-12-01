"""
SAJHA MCP Server — Protobuf decoding, with no compiler.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Two ways a message's schema is found (docs/architecture/Streaming Tools.md §16.6):

* **Through the Confluent Schema Registry** (the ``confluent`` decoder, schema type ``PROTOBUF``): the
  message-index prefix after the schema id is read first (zig-zag varints; a single 0 means the first
  message); the schema is fetched as a serialized ``FileDescriptorProto`` (``?format=serialized``), its
  references fetched the same way and well-known imports (``google/protobuf/*.proto``) taken from the
  ``protobuf`` package, all added to a descriptor pool of its own, and the message class built at run
  time (``message_factory.GetMessageClass``), cached by registry URL and schema id.
* **With a fixed schema** (the ``protobuf`` decoder): a descriptor set file (``.desc``, made by
  ``protoc --descriptor_set_out``) named by the connection's ``protobuf_descriptor_file`` option and the
  message type by ``protobuf_message_type`` (values) or ``protobuf_key_message_type`` (keys), loaded once
  and checked when the connection is saved.

Output follows the standard JSON mapping, with the schema's field names: 64-bit integers as text, enums
by name, and fields with no value included at their defaults so the state view has stable columns.
"""

from __future__ import annotations

import base64
import importlib
import os
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from sajha.streams.decoders import PASS, DecodeContext, DecodeError, Decoded, Decoder, jsonable, register_decoder

_lock = threading.Lock()
_REGISTRY_FILES: Dict[Tuple[str, int], Tuple[Any, Any]] = {}     # (url, schema id) -> (pool, FileDescriptor)
_CLASSES: Dict[Tuple[str, int, Tuple[int, ...]], Any] = {}
_FIXED: Dict[Tuple[str, float], Any] = {}                       # (path, mtime) -> pool
_MAX_CACHE = 2000


def _pb():
    try:
        from google.protobuf import descriptor_pb2, descriptor_pool, json_format, message_factory
        return descriptor_pb2, descriptor_pool, json_format, message_factory
    except ImportError:
        raise DecodeError('Protobuf decoding needs the protobuf package (pip install "protobuf>=4.21")')


def message_to_json(msg: Any) -> Dict[str, Any]:
    _, _, json_format, _ = _pb()
    return jsonable(json_format.MessageToDict(msg, preserving_proto_field_name=True,
                                              always_print_fields_with_no_presence=True))


# ── the message-index prefix ───────────────────────────────────────────

def _varint(buf: bytes, pos: int) -> Tuple[int, int]:
    shift = result = 0
    while True:
        if pos >= len(buf):
            raise DecodeError('the Protobuf message-index prefix is truncated')
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise DecodeError('the Protobuf message-index prefix is malformed')


def _zigzag(n: int) -> int:
    return (n >> 1) ^ -(n & 1)


def message_indexes(payload: bytes) -> Tuple[List[int], bytes]:
    """The message indexes after the schema id, and the rest (the message bytes)."""
    count, pos = _varint(payload, 0)
    count = _zigzag(count)
    if count == 0:
        return [0], payload[pos:]
    if count < 0 or count > 100:
        raise DecodeError(f'the Protobuf message-index prefix names {count} indexes')
    out = []
    for _ in range(count):
        v, pos = _varint(payload, pos)
        out.append(_zigzag(v))
    return out, payload[pos:]


# ── descriptor pools ──────────────────────────────────────────────────

def _well_known(name: str) -> Optional[bytes]:
    """The serialized descriptor of a well-known import (``google/protobuf/timestamp.proto``)."""
    if not name.startswith('google/protobuf/') or not name.endswith('.proto'):
        return None
    try:
        mod = importlib.import_module('google.protobuf.' + name[len('google/protobuf/'):-len('.proto')] + '_pb2')
        return mod.DESCRIPTOR.serialized_pb
    except Exception:
        return None


def _add_file(pool: Any, data: bytes, resolve: Callable[[str], Optional[bytes]], seen: Optional[set] = None,
              name: Optional[str] = None) -> Any:
    """Add one serialized FileDescriptorProto to ``pool``, its imports first (``resolve(name)`` gives an
    import's bytes). ``name`` renames the file (a reference is imported by its reference name)."""
    descriptor_pb2, _, _, _ = _pb()
    fdp = descriptor_pb2.FileDescriptorProto.FromString(data)
    if name:
        fdp.name = name
    seen = seen if seen is not None else set()
    if fdp.name in seen:
        return pool.FindFileByName(fdp.name)
    seen.add(fdp.name)
    for dep in fdp.dependency:
        try:
            pool.FindFileByName(dep)
            continue
        except KeyError:
            pass
        dep_bytes = _well_known(dep) or resolve(dep)
        if dep_bytes is None:
            raise DecodeError(f'the Protobuf schema imports {dep}, which could not be found')
        _add_file(pool, dep_bytes, resolve, seen, name=dep)
    try:
        return pool.FindFileByName(fdp.name)
    except KeyError:
        return pool.AddSerializedFile(fdp.SerializeToString())


def _serialized(doc: Dict[str, Any], what: str) -> bytes:
    """The serialized FileDescriptorProto of a registry answer (base64), or a DecodeError saying the
    registry did not give one (a registry without ``?format=serialized`` answers with .proto text)."""
    try:
        return base64.b64decode(doc.get('schema') or '', validate=True)
    except Exception:
        raise DecodeError(f'the schema registry gave no serialized descriptor for {what} '
                          '(SAJHA asks for ?format=serialized, which the registry must support)')


def _registry_file(reg: Any, schema_id: int) -> Tuple[Any, Any]:
    key = (reg.url, int(schema_id))
    with _lock:
        hit = _REGISTRY_FILES.get(key)
    if hit is not None:
        return hit
    _, descriptor_pool, _, _ = _pb()
    doc = reg._get(f'/schemas/ids/{int(schema_id)}?format=serialized')
    refs: Dict[str, Dict[str, Any]] = {}

    def collect(references: Any) -> None:
        for r in references or []:
            if not isinstance(r, dict) or r.get('name') in refs:
                continue
            refs[r['name']] = r
            # the subject version names the schema id; the id gives the serialized descriptor
            ver = reg._get(f'/subjects/{r["subject"]}/versions/{r["version"]}')
            sub = reg._get(f'/schemas/ids/{int(ver["id"])}?format=serialized') if ver.get('id') is not None else ver
            r['_bytes'] = _serialized(sub, f'reference {r["name"]}')
            collect(sub.get('references') or ver.get('references'))
    collect(doc.get('references'))
    pool = descriptor_pool.DescriptorPool()
    root = _serialized(doc, f'schema {int(schema_id)}')
    descriptor_pb2, _, _, _ = _pb()
    name = descriptor_pb2.FileDescriptorProto.FromString(root).name or f'sajha_registry_{int(schema_id)}.proto'
    fd = _add_file(pool, root, lambda dep: (refs.get(dep) or {}).get('_bytes'), name=name)
    with _lock:
        if len(_REGISTRY_FILES) > _MAX_CACHE:
            _REGISTRY_FILES.clear()
            _CLASSES.clear()
        _REGISTRY_FILES[key] = (pool, fd)
    return pool, fd


def _message_descriptor(pool: Any, fd: Any, indexes: List[int]) -> Any:
    descriptor_pb2, _, _, _ = _pb()
    fdp = descriptor_pb2.FileDescriptorProto()
    fd.CopyToProto(fdp)
    if not indexes or indexes[0] >= len(fdp.message_type) or indexes[0] < 0:
        raise DecodeError(f'message index {indexes} is not in the schema ({len(fdp.message_type)} messages)')
    top = fdp.message_type[indexes[0]].name
    desc = pool.FindMessageTypeByName(f'{fdp.package}.{top}' if fdp.package else top)
    for i in indexes[1:]:
        if i < 0 or i >= len(desc.nested_types):
            raise DecodeError(f'nested message index {i} is not in {desc.full_name}')
        desc = desc.nested_types[i]
    return desc


def decode_confluent(reg: Any, schema_id: int, payload: bytes, ctx: Optional[DecodeContext] = None) -> Tuple[Any, bytes]:
    """The message class for a registry-framed Protobuf payload (after the schema id), and its bytes."""
    import time
    indexes, rest = message_indexes(payload)
    key = (reg.url, int(schema_id), tuple(indexes))
    with _lock:
        cls = _CLASSES.get(key)
    if cls is None:
        t0 = time.perf_counter()
        pool, fd = _registry_file(reg, schema_id)
        _, _, _, message_factory = _pb()
        cls = message_factory.GetMessageClass(_message_descriptor(pool, fd, indexes))
        if ctx is not None:
            ctx.excluded_seconds += time.perf_counter() - t0
        with _lock:
            _CLASSES[key] = cls
    return cls, rest


def registry_message_names(reg: Any, schema_id: int) -> List[str]:
    """The top-level message names of a registry Protobuf schema (for describe_topic)."""
    pool, fd = _registry_file(reg, schema_id)
    return [m.full_name for m in fd.message_types_by_name.values()][:100]


# ── a fixed descriptor set ─────────────────────────────────────────────

def load_descriptor_set(path: str) -> Any:
    """A descriptor pool holding every file of a ``.desc`` file (cached by path and modification time)."""
    descriptor_pb2, descriptor_pool, _, _ = _pb()
    full = os.path.abspath(path)
    try:
        mtime = os.path.getmtime(full)
    except OSError:
        raise DecodeError(f'protobuf_descriptor_file {path}: no such file')
    with _lock:
        hit = _FIXED.get((full, mtime))
    if hit is not None:
        return hit
    try:
        with open(full, 'rb') as f:
            fds = descriptor_pb2.FileDescriptorSet.FromString(f.read())
    except Exception as e:
        raise DecodeError(f'protobuf_descriptor_file {path}: not a descriptor set ({e.__class__.__name__})')
    files = {f.name: f.SerializeToString() for f in fds.file}
    pool = descriptor_pool.DescriptorPool()
    seen: set = set()
    for name, data in files.items():
        _add_file(pool, data, files.get, seen)
    with _lock:
        _FIXED[(full, mtime)] = pool
    return pool


def fixed_class(path: str, message_type: str) -> Any:
    _, _, _, message_factory = _pb()
    pool = load_descriptor_set(path)
    try:
        desc = pool.FindMessageTypeByName(message_type)
    except KeyError:
        raise DecodeError(f'message type {message_type} is not in {path}')
    return message_factory.GetMessageClass(desc)


class ProtobufDecoder(Decoder):
    name = 'protobuf'
    SUMMARY = 'Protobuf with a fixed schema: a descriptor set file and a message type, for topics without a registry.'

    @staticmethod
    def _type_option(part: str) -> str:
        return 'protobuf_key_message_type' if part == 'key' else 'protobuf_message_type'

    @classmethod
    def validate(cls, options: Dict[str, Any], part: str = 'value') -> List[str]:
        path = options.get('protobuf_descriptor_file')
        mtype = options.get(cls._type_option(part))
        if not path:
            return ['the protobuf decoder needs the protobuf_descriptor_file option (a .desc file)']
        if not mtype:
            return [f'the protobuf decoder needs the {cls._type_option(part)} option (a message type)']
        try:
            fixed_class(str(path), str(mtype))
        except DecodeError as e:
            return [str(e)]
        return []

    def decode(self, raw: bytes, ctx: DecodeContext) -> Any:
        ct = (ctx.content_type or ctx.headers.get('content-type', '') or '').lower()
        if 'json' in ct or ct.startswith('text/'):
            return PASS
        path = ctx.options.get('protobuf_descriptor_file')
        mtype = ctx.options.get(self._type_option(ctx.part))
        if not path or not mtype:
            return PASS
        cls = fixed_class(str(path), str(mtype))
        msg = cls()
        try:
            msg.ParseFromString(raw)
        except Exception as e:
            raise DecodeError(f'not a {mtype} message ({e.__class__.__name__})')
        return Decoded(message_to_json(msg), 'protobuf-fixed')


register_decoder(ProtobufDecoder.name, ProtobufDecoder)
