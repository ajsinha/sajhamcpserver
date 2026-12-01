# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
The decoder registry and chains (docs/architecture/Streaming Tools.md §16.6), with no broker: the
default chain decodes as the Kafka source always has; JSON hardening (charset, caps, large numbers,
JSON Lines); Protobuf with a fixed descriptor set and through a Schema Registry (a stand-in serving
serialized descriptors), the message-index prefix, references and the standard JSON mapping; the
failure stub, metric and count; pluggable decoders and named chains.
"""

import base64
import json
import time

import pytest

from sajha.streams import decoders as D
from sajha.streams.decoders import Chain, DecodeContext


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    from sajha.streams import settings
    settings.reset_for_tests()
    monkeypatch.setattr(settings, 'overrides', lambda: {})
    D.reset_for_tests()
    yield
    D.reset_for_tests()


def dec(raw, **ctx):
    return Chain().decode(raw, DecodeContext(**ctx))


# ── the default chain: today's decoding, unchanged ─────────────────────

@pytest.mark.parametrize('raw, want', [
    (None, None),
    (b'{"a": 1}', {'a': 1}),
    (b'  [1, 2] ', [1, 2]),
    (b'42', 42),
    (b'4.5', 4.5),
    (b'true', True),
    (b'null', None),
    (b'"x"', 'x'),
    (b'hello', 'hello'),
    (b'{bad', '{bad'),
    (b'1_000', '1_000'),
])
def test_default_chain_matches_the_original_decoding(raw, want):
    assert dec(raw).value == want


def test_binary_and_registry_stubs():
    d = dec(b'\xff\xfe\x00\x01')
    assert d.value['_binary'] is True and d.value['bytes'] == 4 and d.by == 'binary' and not d.failed
    d = dec(b'\x00\x00\x00\x00\x07rest')
    assert d.value == {'_encoded': 'schema-registry', 'schema_id': 7, 'bytes': 9,
                       'note': 'the connection has no schema_registry_url'}
    assert d.failed and D.failures('(none)')['confluent']['count'] == 1


def test_compat_function_in_the_connector_module():
    from sajha.connectors import broker
    assert broker.decode(b'{"n": 7}') == {'n': 7}
    assert broker.decode(b'\x00\x00\x00\x00\x01x')['_encoded'] == 'schema-registry'


# ── JSON hardening ─────────────────────────────────────────────────────

def test_large_numbers_are_kept_as_text(monkeypatch):
    v = dec(b'{"id": 12345678901234567890, "small": 9007199254740992, "f": 1e400}').value
    assert v == {'id': '12345678901234567890', 'small': 9007199254740992, 'f': '1e400'}
    monkeypatch.setenv('SAJHA_STREAMS_DECODERS_JSON_BIG_NUMBERS_AS_TEXT', 'false')
    assert dec(b'{"id": 12345678901234567890}').value == {'id': 12345678901234567890}


def test_nan_is_not_json():
    assert dec(b'NaN').value == 'NaN'


def test_depth_cap_and_size_cap(monkeypatch):
    deep = ('[' * 80 + ']' * 80).encode()
    d = dec(deep, topic='bus/t')
    assert d.failed and 'max_depth' in d.value['error'] and d.value['_encoded'] == 'json'
    assert D.failures('bus/t')['json']['count'] == 1
    monkeypatch.setenv('SAJHA_STREAMS_DECODERS_MAX_BYTES', '10')
    d = dec(b'{"a": "0123456789"}', topic='bus/t')
    assert d.failed and 'max_bytes' in d.value['error'] and d.value['bytes'] == 19


def test_charset_from_the_content_type():
    raw = json.dumps('café', ensure_ascii=False).encode('latin-1')
    assert dec(raw, content_type='application/json; charset=iso-8859-1').value == 'café'
    assert dec('näme'.encode('latin-1'), headers={'content-type': 'text/plain; charset=latin-1'}).value == 'näme'


def test_json_lines_option():
    raw = b'{"n": 1}\n{"n": 2}\n\n{"n": 3}\n'
    d = Chain(None, {'json_lines': True}).decode(raw, DecodeContext())
    assert d.value == [{'n': 1}, {'n': 2}, {'n': 3}] and d.by == 'json-lines'
    bad = Chain(None, {'json_lines': True}).decode(b'{"n": 1}\nnope\n', DecodeContext(topic='x/y'))
    assert bad.failed and 'line 2' in bad.reason
    # keys are never JSON Lines
    assert Chain(None, {'json_lines': True}).decode(raw, DecodeContext(part='key')).value == raw.decode()


# ── registry, chains and caps ──────────────────────────────────────────

def test_pluggable_decoder_and_named_chain(monkeypatch):
    class Upper(D.Decoder):
        name = 'upper'

        def decode(self, raw, ctx):
            return raw.decode().upper() if raw.startswith(b'u:') else D.PASS
    D.register_decoder('upper', Upper)
    try:
        assert Chain(['upper', 'text']).decode(b'u:abc').value == 'U:ABC'
        assert Chain('upper,text').decode(b'abc').value == 'abc'
        monkeypatch.setenv('SAJHA_STREAMS_DECODERS_CHAINS_SHOUTY', 'upper, json, text')
        assert D.chain_names('shouty') == ['upper', 'json', 'text']
        assert Chain('shouty').decode(b'u:x').by == 'upper'
        assert D.check_chain(['uper', 'json']) == ["decoders: unknown decoder 'uper' (did you mean 'upper'?)"]
    finally:
        D.unregister_decoder('upper')
    with pytest.raises(ValueError, match='unknown decoder'):
        Chain(['nope'])


def test_time_cap_and_crashing_decoder(monkeypatch):
    class Slow(D.Decoder):
        name = 'slow'

        def decode(self, raw, ctx):
            time.sleep(0.02)
            return 'done'

    class Broken(D.Decoder):
        name = 'broken'

        def decode(self, raw, ctx):
            raise KeyError('boom')
    D.register_decoder('slow', Slow)
    D.register_decoder('broken', Broken)
    try:
        monkeypatch.setenv('SAJHA_STREAMS_DECODERS_MAX_MS', '5')
        d = Chain(['slow']).decode(b'x', DecodeContext(topic='a/b'))
        assert d.failed and 'max_ms' in d.reason
        d = Chain(['broken', 'text']).decode(b'x', DecodeContext(topic='a/b'))
        assert d.failed and 'KeyError' in d.reason
        assert set(D.failures('a/b')) == {'slow', 'broken'}
        from sajha.streams import metrics as M
        assert M.DECODE_FAILURES.value(('a/b', 'slow')) >= 1
    finally:
        D.unregister_decoder('slow')
        D.unregister_decoder('broken')


# ── Protobuf ───────────────────────────────────────────────────────────

def _order_file(package='shop', name='shop/order.proto'):
    """shop.Order (int64, enum, nested message, repeated, a Timestamp import) and shop.Customer, built
    with descriptor_pb2: no protoc."""
    from google.protobuf import descriptor_pb2 as d
    F = d.FieldDescriptorProto
    f = d.FileDescriptorProto(name=name, package=package, syntax='proto3',
                              dependency=['google/protobuf/timestamp.proto'])
    st = f.enum_type.add(name='Status')
    st.value.add(name='NEW', number=0)
    st.value.add(name='PAID', number=1)
    order = f.message_type.add(name='Order')
    order.field.add(name='order_id', number=1, type=F.TYPE_STRING, label=F.LABEL_OPTIONAL)
    order.field.add(name='total_cents', number=2, type=F.TYPE_INT64, label=F.LABEL_OPTIONAL)
    order.field.add(name='status', number=3, type=F.TYPE_ENUM, type_name=f'.{package}.Status', label=F.LABEL_OPTIONAL)
    order.field.add(name='line', number=4, type=F.TYPE_MESSAGE, type_name=f'.{package}.Order.Line',
                    label=F.LABEL_REPEATED)
    order.field.add(name='placed_at', number=5, type=F.TYPE_MESSAGE, type_name='.google.protobuf.Timestamp',
                    label=F.LABEL_OPTIONAL)
    order.field.add(name='email', number=6, type=F.TYPE_STRING, label=F.LABEL_OPTIONAL)
    line = order.nested_type.add(name='Line')
    line.field.add(name='sku', number=1, type=F.TYPE_STRING, label=F.LABEL_OPTIONAL)
    line.field.add(name='qty', number=2, type=F.TYPE_INT32, label=F.LABEL_OPTIONAL)
    cust = f.message_type.add(name='Customer')
    cust.field.add(name='id', number=1, type=F.TYPE_STRING, label=F.LABEL_OPTIONAL)
    return f


def _classes(fdp):
    from google.protobuf import descriptor_pool, message_factory, timestamp_pb2
    pool = descriptor_pool.DescriptorPool()
    pool.AddSerializedFile(timestamp_pb2.DESCRIPTOR.serialized_pb)
    pool.AddSerializedFile(fdp.SerializeToString())
    return lambda n: message_factory.GetMessageClass(pool.FindMessageTypeByName(n))


def _an_order(cls):
    o = cls('shop.Order')(order_id='A-1', total_cents=2 ** 60, status=1, email='a@example.com')
    o.line.add(sku='X', qty=2)
    o.placed_at.seconds = 1700000000
    return o


@pytest.fixture
def descriptor_set(tmp_path):
    from google.protobuf import descriptor_pb2, timestamp_pb2
    fds = descriptor_pb2.FileDescriptorSet()
    ts = descriptor_pb2.FileDescriptorProto.FromString(timestamp_pb2.DESCRIPTOR.serialized_pb)
    fds.file.extend([ts, _order_file()])
    p = tmp_path / 'shop.desc'
    p.write_bytes(fds.SerializeToString())
    return str(p)


def test_protobuf_fixed_descriptor_values_and_keys(descriptor_set):
    cls = _classes(_order_file())
    opts = {'protobuf_descriptor_file': descriptor_set, 'protobuf_message_type': 'shop.Order',
            'protobuf_key_message_type': 'shop.Customer'}
    chain = Chain(['protobuf', 'binary'], opts)
    d = chain.decode(_an_order(cls).SerializeToString(), DecodeContext())
    assert d.by == 'protobuf-fixed' and not d.failed
    v = d.value
    assert v['order_id'] == 'A-1' and v['total_cents'] == str(2 ** 60)     # int64 as text
    assert v['status'] == 'PAID' and v['line'] == [{'sku': 'X', 'qty': 2}]  # enums by name
    assert v['placed_at'] == '2023-11-14T22:13:20Z'
    empty = chain.decode(cls('shop.Order')().SerializeToString(), DecodeContext()).value
    assert empty == {'order_id': '', 'total_cents': '0', 'status': 'NEW', 'line': [], 'email': ''}  # defaults
    k = chain.decode(cls('shop.Customer')(id='c9').SerializeToString(), DecodeContext(part='key'))
    assert k.value == {'id': 'c9'}
    bad = chain.decode(b'\xff\xff\xff', DecodeContext(topic='p/q'))
    assert bad.failed and 'not a shop.Order' in bad.reason
    # JSON content passes through to the next decoder
    assert Chain(['protobuf', 'json'], opts).decode(b'{"a":1}', DecodeContext(content_type='application/json')).value == {'a': 1}


def test_protobuf_validation_at_save(descriptor_set, tmp_path):
    from sajha.streams.decoders.protobuf import ProtobufDecoder
    assert ProtobufDecoder.validate({'protobuf_descriptor_file': descriptor_set, 'protobuf_message_type': 'shop.Order'}) == []
    assert 'needs the protobuf_descriptor_file' in ProtobufDecoder.validate({})[0]
    assert 'protobuf_key_message_type' in ProtobufDecoder.validate({'protobuf_descriptor_file': descriptor_set}, 'key')[0]
    assert 'not in' in ProtobufDecoder.validate({'protobuf_descriptor_file': descriptor_set,
                                                 'protobuf_message_type': 'shop.Nope'})[0]
    assert 'no such file' in ProtobufDecoder.validate({'protobuf_descriptor_file': str(tmp_path / 'x.desc'),
                                                       'protobuf_message_type': 'shop.Order'})[0]


def test_message_index_prefix():
    from sajha.streams.decoders.protobuf import message_indexes
    assert message_indexes(b'\x00rest') == ([0], b'rest')
    assert message_indexes(b'\x02\x02rest') == ([1], b'rest')
    assert message_indexes(b'\x04\x00\x02rest') == ([0, 1], b'rest')


class FakeRegistry:
    """Serves serialized Protobuf descriptors as a Confluent Schema Registry does, with one reference."""
    url = 'http://fake-registry'

    def __init__(self):
        from google.protobuf import descriptor_pb2 as d
        F = d.FieldDescriptorProto
        common = d.FileDescriptorProto(name='whatever.proto', package='common', syntax='proto3')
        money = common.message_type.add(name='Money')
        money.field.add(name='cents', number=1, type=F.TYPE_INT64, label=F.LABEL_OPTIONAL)
        root = _order_file(name='')
        root.dependency.append('common/money.proto')
        root.message_type[0].field.add(name='price', number=7, type=F.TYPE_MESSAGE, type_name='.common.Money',
                                       label=F.LABEL_OPTIONAL)
        self.root, self.common = root, common
        self.gets = []

    def schema(self, schema_id):
        return {'type': 'PROTOBUF', 'raw': 'syntax = "proto3"; ...'}

    def _get(self, path):
        self.gets.append(path)
        if path.startswith('/schemas/ids/21'):
            return {'schemaType': 'PROTOBUF', 'schema': base64.b64encode(self.root.SerializeToString()).decode(),
                    'references': [{'name': 'common/money.proto', 'subject': 'money', 'version': 1}]}
        if path == '/subjects/money/versions/1':
            return {'id': 22, 'schema': 'syntax = "proto3"; ...'}
        if path == '/schemas/ids/22?format=serialized':
            return {'schema': base64.b64encode(self.common.SerializeToString()).decode()}
        raise AssertionError(path)


def test_confluent_protobuf_through_a_registry():
    from google.protobuf import descriptor_pool, message_factory, timestamp_pb2
    reg = FakeRegistry()
    pool = descriptor_pool.DescriptorPool()
    pool.AddSerializedFile(timestamp_pb2.DESCRIPTOR.serialized_pb)
    c = reg.common
    c.name = 'common/money.proto'
    pool.AddSerializedFile(c.SerializeToString())
    r = reg.root
    r.name = 'root.proto'
    pool.AddSerializedFile(r.SerializeToString())
    reg.root.name = ''
    Order = message_factory.GetMessageClass(pool.FindMessageTypeByName('shop.Order'))
    Line = message_factory.GetMessageClass(pool.FindMessageTypeByName('shop.Order.Line'))
    o = Order(order_id='B-2', email='b@example.com')
    o.price.cents = 1999
    framed = b'\x00' + (21).to_bytes(4, 'big') + b'\x00' + o.SerializeToString()
    d = Chain().decode(framed, DecodeContext(registry=reg))
    assert d.by == 'confluent-protobuf' and d.value['order_id'] == 'B-2' and d.value['price'] == {'cents': '1999'}
    # a nested message: indexes [0, 0] (Order.Line)
    framed = b'\x00' + (21).to_bytes(4, 'big') + b'\x04\x00\x00' + Line(sku='Z', qty=3).SerializeToString()
    assert Chain().decode(framed, DecodeContext(registry=reg)).value == {'sku': 'Z', 'qty': 3}
    # the descriptor is fetched once per schema id
    assert sum(1 for g in reg.gets if g.startswith('/schemas/ids/21')) == 1
    # a bad index is a stub with the reason
    framed = b'\x00' + (21).to_bytes(4, 'big') + b'\x02\x0a' + b''
    bad = Chain().decode(framed, DecodeContext(registry=reg, topic='r/s'))
    assert bad.failed and 'message index' in bad.value['error']


def test_protobuf_switch_off(monkeypatch):
    monkeypatch.setenv('SAJHA_STREAMS_DECODERS_PROTOBUF_ENABLED', 'false')
    framed = b'\x00' + (21).to_bytes(4, 'big') + b'\x00x'
    d = Chain().decode(framed, DecodeContext(registry=FakeRegistry()))
    assert d.failed and 'off' in d.value['note'] and d.value['schema_type'] == 'PROTOBUF'
