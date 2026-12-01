# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
Studio's Stream creator (docs/studio/MCP Studio Stream Tool Creator Guide.md): every source kind it offers
comes from the source registry and makes a config that loads and lints clean; bad input is refused with
field errors from the loader's and lint's own validators; the deploy gate (review hash, approval, policy)
holds; the creator is hidden while streams are off and needs the studio:stream permission.
"""

import json
import os
import shutil
import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
HOME = 'zz_stream_creator_tools'
SHARED = ['sajha_stream_read', 'sajha_stream_close', 'sajha_stream_list', 'sajha_stream_list_sources',
          'sajha_stream_describe']


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A registry over a temporary tools directory with streams on (memory state store)."""
    import sajha.core.storage as storage
    from sajha.connectors import store as cstore
    from sajha.core import state as state_mod
    from sajha.core.state.memory import MemoryStateStore
    from sajha.streams import settings, topics
    from sajha.tools.tools_registry import ToolsRegistry
    monkeypatch.setenv('SAJHA_CONFIG_TOOLS_DIR', HOME)
    for k, v in {'ENABLED': 'true', 'SOURCES_KAFKA_ENABLED': 'true', 'SOURCES_FEDERATED_ENABLED': 'true'}.items():
        monkeypatch.setenv(f'SAJHA_STREAMS_{k}', v)
    monkeypatch.setattr(storage, '_storage', storage.LocalStorageBackend(str(tmp_path)))
    monkeypatch.setattr(ToolsRegistry, 'start_monitoring', lambda self: None)
    monkeypatch.setattr(ToolsRegistry, 'start_retrying', lambda self: None)
    monkeypatch.setattr(settings, 'overrides', lambda: {})
    topics.reset_for_tests()
    state_mod.set_state_store(MemoryStateStore())
    base = tmp_path / HOME
    (base / 'sajha').mkdir(parents=True)
    (base / 'hazards').mkdir(parents=True)
    for name in SHARED:
        shutil.copy(REPO / 'config/tools/sajha' / f'{name}.json', base / 'sajha' / f'{name}.json')
    shutil.copy(REPO / 'config/tools/hazards/hazards_earthquakes.json', base / 'hazards')
    # a kafka connection in Data Connectors (no broker needed to write or load the config)
    record = {'id': 'evbus', 'kind': 'kafka', 'options': {'bootstrap_servers': '127.0.0.1:9'},
              'allow': {'topics': ['orders', 'pay_*']}}
    (tmp_path / 'config' / 'connectors').mkdir(parents=True)
    (tmp_path / 'config' / 'connectors' / 'evbus.json').write_text(json.dumps(record))
    cstore.forget()
    monkeypatch.setattr(ToolsRegistry, '_instance', None)
    reg = ToolsRegistry()
    import sajha.routes.studio_routes as sr
    import sajha.studio.stream_tool_builder as b
    monkeypatch.setattr(sr, '_registry', lambda: reg)
    monkeypatch.setattr(b, '_registry', lambda: reg)
    yield reg, base
    # the reports publisher writes report tools under the tools dir relative to the working directory
    shutil.rmtree(REPO / HOME, ignore_errors=True)
    cstore.forget()
    topics.reset_for_tests()
    state_mod.set_state_store(None)


def _form(kind, **kw):
    f = {'name': kw.pop('name', f'zz_{kind}_feed'), 'folder': kw.pop('folder', 'feeds'),
         'description': kw.pop('description', f'A feed of {kind} events for tests of the Stream creator.'),
         'source': {'type': kind, 'settings': kw.pop('settings', {})},
         'modes': kw.pop('modes', ['digest', 'events']), 'retention': kw.pop('retention', {})}
    f.update(kw)
    return f


FORMS = {
    'poll': lambda: _form('poll', settings={'tool': 'hazards_earthquakes', 'interval_seconds': 120,
                                            'items': '$.earthquakes', 'id': '$.id', 'time': '$.time',
                                            'arguments': {'order': 'time', 'limit': 50}},
                          key_arguments=['min_magnitude'], key_field='$.id', modes=['state', 'digest', 'events'],
                          default_mode='digest', retention={'max_events': 2000, 'max_age_seconds': 7200},
                          digest=[{'path': '$.magnitude', 'aggregates': ['count', 'max']},
                                  {'path': '$.place', 'aggregates': ['top:5']}],
                          conflate={'interval_ms': 500}),
    'internal': lambda: _form('internal', settings={'kinds': ['tools', 'prompts']}, key_field='$.uri',
                              default_mode='events'),
    'kafka': lambda: _form('kafka', settings={'connection': 'evbus', 'topic': 'orders'}, key_field='$.key',
                           modes=['state', 'digest', 'events']),
    'federated': lambda: _form('federated', settings={'uri': 'sajha-federation://up/res%3A%2F%2Fa',
                                                      'interval_seconds': 300}),
}


# ── source kinds come from the registry ─────────────────────────────────

def test_offered_kinds_are_the_registry_kinds_with_their_forms(env):
    from sajha.streams.sources import kinds
    from sajha.studio import stream_tool_builder as b
    offered = {k['kind']: k for k in b.source_kinds()}
    assert set(offered) == set(kinds())
    assert {f['name'] for f in offered['poll']['form']} >= {'tool', 'arguments', 'interval_seconds', 'items', 'id'}
    assert {f['name'] for f in offered['kafka']['form']} == {'connection', 'topic'}
    assert offered['internal']['event_fields'] == ['$.kind', '$.uri']


def test_a_plugin_kind_without_form_metadata_is_offered_and_its_settings_pass_through(env):
    from sajha.streams.sources import register_source_kind, unregister_source_kind
    from sajha.streams.sources.base import StreamSource
    from sajha.studio import stream_tool_builder as b

    class Ticker(StreamSource):
        kind = 'zz_ticker'

        @classmethod
        def validate(cls, settings):
            return [] if settings.get('symbol') else ['stream.source.symbol is required']
    register_source_kind('zz_ticker', Ticker)
    try:
        k = next(k for k in b.source_kinds() if k['kind'] == 'zz_ticker')
        assert k['form'] is None and k['enabled']             # no form: the page asks for a JSON object
        reg, _ = env
        bad = b.build(_form('zz_ticker'), registry=reg)['check']
        assert {'field': 'source.symbol', 'message': 'stream.source.symbol is required'} in bad['errors']
        ok = b.build(_form('zz_ticker', settings={'symbol': 'ACME'}), registry=reg)
        assert ok['check']['valid'], ok['check']
        assert ok['config']['stream']['source'] == {'type': 'zz_ticker', 'symbol': 'ACME'}
    finally:
        unregister_source_kind('zz_ticker')


def test_tool_detail_derives_paths_from_the_output_schema(env):
    reg, _ = env
    from sajha.studio import stream_tool_builder as b
    d = b.tool_detail('hazards_earthquakes', registry=reg)
    assert '$.earthquakes' in d['paths']['lists']
    assert '$.id' in d['paths']['fields']['$.earthquakes']
    assert 'min_magnitude' in d['input_schema']['properties']
    assert 'hazards_earthquakes' in {t['name'] for t in b.pollable_tools(registry=reg)}
    assert not any(t['name'].startswith('sajha_stream_') for t in b.pollable_tools(registry=reg))


# ── each kind makes a config that loads and lints clean ─────────────────

@pytest.mark.parametrize('kind', sorted(FORMS))
def test_each_kind_builds_a_config_that_loads_and_lints_clean(env, kind):
    reg, base = env
    from sajha.quality.lint import lint_registry
    from sajha.studio import stream_tool_builder as b
    form = FORMS[kind]()
    if kind == 'federated':          # an approved proxied resource, as the federation manager lists it
        import sajha.studio.stream_tool_builder as mod
        uri = form['source']['settings']['uri']
        from unittest import mock
        patch = mock.patch.object(mod, 'proxied_resources', return_value=[{'uri': uri, 'name': 'a'}])
        fed = mock.patch('sajha.federation.manager.get_federation', return_value=object())
        patch.start(); fed.start()
    try:
        built = b.build(form, registry=reg)
        assert built['check']['valid'], built['check']['errors']
        cfg = built['config']
        assert cfg['implementation'] == 'sajha.streams.tool.StreamingTool' and cfg['stream']['source']['type'] == kind
        assert cfg['annotations']['readOnlyHint'] is True and 'sajha_stream_read' in cfg['description']
        out = b.deploy(form, built['hash'], True, registry=reg)
    finally:
        if kind == 'federated':
            patch.stop(); fed.stop()
    name = form['name']
    assert name in reg.tools, reg.tool_errors.get(name)
    assert (base / 'feeds' / f'{name}.json').exists() and out['file'].endswith(f'feeds/{name}.json')
    saved = json.loads((base / 'feeds' / f'{name}.json').read_text())
    assert saved['metadata']['studio_creator'] == 'stream'
    findings = [f for f in lint_registry(reg, name) if f.level == 'error']
    assert not findings, [f.to_dict() for f in findings]


def test_poll_config_carries_the_form(env):
    reg, _ = env
    from sajha.studio import stream_tool_builder as b
    cfg = b.build(FORMS['poll'](), registry=reg)['config']
    s = cfg['stream']
    assert s['source']['arguments'] == {'order': 'time', 'limit': 50} and s['source']['interval_seconds'] == 120
    assert s['key'] == ['min_magnitude'] and 'min_magnitude' in cfg['inputSchema']['properties']
    assert s['default_mode'] == 'digest' and s['retention'] == {'max_events': 2000, 'max_age_seconds': 7200}
    assert s['digest']['fields'] == {'$.magnitude': ['count', 'max'], '$.place': ['top:5']}
    assert s['conflate'] == {'key': '$.id', 'interval_ms': 500}
    from sajha.streams.service import StreamService
    assert StreamService(registry=reg).default_mode(s) == 'digest'


def test_kafka_tool_reads_its_fixed_topic(env):
    reg, _ = env
    from types import SimpleNamespace
    from sajha.streams.sources.kafka import KafkaSource
    from sajha.studio import stream_tool_builder as b
    cfg = b.build(FORMS['kafka'](), registry=reg)['config']
    src = KafkaSource(SimpleNamespace(args={}, base=cfg['name'], tool=cfg['name']), cfg['stream']['source'],
                      lambda items: None)
    assert src.broker_topic() == 'orders'
    assert 'topic' not in cfg['stream']           # its own topic base (the tool name), not the connection's


# ── invalid input: field errors from the shared validators ──────────────

def _errors(reg, form):
    from sajha.studio import stream_tool_builder as b
    return {e['field']: e['message'] for e in b.build(form, registry=reg)['check']['errors']}


def test_invalid_input_is_refused_with_field_errors(env):
    reg, _ = env
    from sajha.streams.tool import validate_block
    from sajha.studio import stream_tool_builder as b
    form = FORMS['poll']()
    form['source']['settings'].update(items='$$bad', interval_seconds='soon')
    form['digest'] = [{'path': '$.magnitude', 'aggregates': ['median']}]
    form['retention'] = {'max_events': 10 ** 9, 'max_age_seconds': 60}
    form['modes'] = ['state', 'events']
    form['key_field'] = ''
    form['default_mode'] = 'digest'
    form['name'] = 'Bad Name'
    form['description'] = ''
    errs = _errors(reg, form)
    cfg = b.build_config(form, reg)
    # the messages are the loader's own (validate_block), attributed to fields
    for p in validate_block(cfg['name'], cfg):
        assert p in errs.values(), p
    assert 'source.items' in errs and 'source.interval_seconds' in errs and 'digest' in errs
    assert 'key_field' in errs and 'default_mode' in errs and 'name' in errs and 'description' in errs
    assert 'retention.max_events' in errs and 'streams.retention.max_events_limit' in errs['retention.max_events']


def test_picker_choices_are_checked(env):
    reg, _ = env
    form = FORMS['poll']()
    form['source']['settings']['tool'] = 'sajha_stream_read'
    assert 'streaming tool' in _errors(reg, form)['source.tool']
    form['source']['settings']['tool'] = 'no_such_tool'
    assert 'no tool named' in _errors(reg, form)['source.tool']
    form = FORMS['poll']()
    form['key_arguments'] = ['nope']
    assert 'no argument nope' in _errors(reg, form)['key_arguments']
    form = FORMS['kafka']()
    form['source']['settings']['topic'] = 'secret_topic'
    assert 'allowlist' in _errors(reg, form)['source.topic']
    form['source']['settings']['connection'] = 'missing'
    assert 'source.connection' in _errors(reg, form)
    form = FORMS['internal']()
    form['source']['settings']['kinds'] = ['nonsense']
    assert 'unknown kind' in _errors(reg, form)['source.kinds']
    form = FORMS['internal']()
    form['modes'] = []
    assert 'modes' in _errors(reg, form)


def test_a_kind_switched_off_is_refused_as_the_registry_would_hold_it(env, monkeypatch):
    reg, _ = env
    monkeypatch.setenv('SAJHA_STREAMS_SOURCES_KAFKA_ENABLED', 'false')
    errs = _errors(reg, FORMS['kafka']())
    assert 'streams.sources.kafka.enabled is off' in errs['source.type']


def test_the_name_must_be_free(env):
    reg, _ = env
    form = FORMS['internal']()
    form['name'] = 'hazards_earthquakes'
    assert 'exists already' in _errors(reg, form)['name']


# ── the deploy gate ─────────────────────────────────────────────────────

def test_deploy_needs_approval_and_the_reviewed_hash(env):
    reg, base = env
    from sajha.studio import stream_tool_builder as b
    from sajha.studio.llm_tool_builder import BuildError
    form = FORMS['internal']()
    h = b.build(form, registry=reg)['hash']
    with pytest.raises(BuildError, match='approval'):
        b.deploy(form, h, False, registry=reg)
    changed = dict(form, retention={'max_events': 99})
    with pytest.raises(BuildError) as e:
        b.deploy(changed, h, True, registry=reg)
    assert e.value.status == 409 and e.value.extra['hash'] != h
    bad = dict(form, name='X')
    with pytest.raises(BuildError) as e:
        b.deploy(bad, b.build(bad, registry=reg)['hash'], True, registry=reg)
    assert e.value.status == 400 and e.value.extra['check']['errors']
    assert form['name'] not in reg.tools and not list(base.rglob(f'{form["name"]}.json'))


@pytest.mark.parametrize('effect,status', [('deny', 403), ('require_approval', 409)])
def test_deploy_goes_through_the_policy_gate(env, monkeypatch, effect, status):
    reg, base = env
    import sajha.policy.engine as engine
    from types import SimpleNamespace
    from sajha.studio import stream_tool_builder as b
    from sajha.studio.llm_tool_builder import BuildError
    seen = []

    class Engine:
        def evaluate(self, call):
            seen.append((call.tool, call.arguments))
            return SimpleNamespace(effect=effect, reason='test rule', rule='r1', approval_rule=None)
    monkeypatch.setattr(engine, 'enabled', lambda: True)
    monkeypatch.setattr(engine, 'get_engine', lambda: Engine())
    import sajha.policy.approvals as approvals
    monkeypatch.setattr(approvals, 'consume_grant', lambda *a, **k: None)
    monkeypatch.setattr(approvals, 'request', lambda **k: {'id': 'ap1'})
    form = FORMS['internal']()
    h = b.build(form, registry=reg)['hash']
    with pytest.raises(BuildError) as e:
        b.deploy(form, h, True, auth=SimpleNamespace(user_id='dev1', roles=['developer'], is_admin=False),
                 registry=reg)
    assert e.value.status == status
    assert ('studio.deploy', {'tool': form['name'], 'kind': 'stream'}) in seen
    assert form['name'] not in reg.tools and not list(base.rglob(f'{form["name"]}.json'))


def test_only_an_administrator_enables_or_materializes_the_topic(env):
    reg, _ = env
    from types import SimpleNamespace
    from sajha.streams import topics
    from sajha.studio import stream_tool_builder as b
    form = dict(FORMS['internal'](), materialized=True)
    dev = SimpleNamespace(user_id='dev1', roles=['developer'], is_admin=False, has_tool_access=lambda n: True)
    errs = {e['field']: e['message'] for e in b.build(form, dev, reg)['check']['errors']}
    assert 'administrator' in errs['topic']
    admin = SimpleNamespace(user_id='admin', roles=['admin'], is_admin=True)
    out = b.deploy(form, b.build(form, admin, reg)['hash'], True, admin, reg)
    assert out['topic']['materialized'] and topics.enabled(form['name']) and topics.materialized(form['name'])


# ── visibility and permission ───────────────────────────────────────────

def test_hidden_while_streams_are_off_or_the_switch_is_off(monkeypatch):
    from sajha.auth import AuthContext, creator_off, can_use_creator, studio_creators
    admin = AuthContext(authenticated=True, is_admin=True)
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'false')
    assert creator_off('stream') == 'streams.enabled is false'
    assert 'stream' not in studio_creators(admin) and not can_use_creator(admin, 'stream')
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'true')
    assert creator_off('stream') is None and 'stream' in studio_creators(admin)
    monkeypatch.setenv('SAJHA_STREAMS_STUDIO_ENABLED', 'false')
    assert creator_off('stream') == 'streams.studio.enabled is off' and 'stream' not in studio_creators(admin)
    assert creator_off('llm') is None


def test_the_switch_obeys_the_configuration_ceiling(monkeypatch):
    from sajha.streams import settings
    monkeypatch.setenv('SAJHA_STREAMS_STUDIO_ENABLED', 'false')
    with pytest.raises(ValueError, match='only switch it off'):
        settings.check_override('studio.enabled', True)
    monkeypatch.setenv('SAJHA_STREAMS_STUDIO_ENABLED', 'true')
    assert settings.check_override('studio.enabled', False) is False


# ── the page and its routes ─────────────────────────────────────────────

@pytest.fixture(scope='module')
def client():
    from fastapi.testclient import TestClient
    from sajha.app import create_app
    from tests.test_studio_access import _drop_user, _headers, _make_user, PASSWORD
    os.chdir(str(REPO))
    with TestClient(create_app()) as c:
        users = {role: _make_user(role) for role in ('developer', 'user')}
        heads = {role: _headers(c, uid) for role, uid in users.items()}
        heads['admin'] = _headers(c, 'admin', 'admin123')
        yield c, heads
        for uid in users.values():
            _drop_user(uid)


def test_routes_are_404_while_streams_are_off(client, monkeypatch):
    c, heads = client
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'false')
    for path in ('/studio/stream', '/api/studio/stream/options'):
        r = c.get(path, headers=heads['admin'], follow_redirects=False)
        assert r.status_code == 404, (path, r.status_code)
    assert c.post('/admin/studio/stream/build', json={'form': {}}, headers=heads['admin']).status_code == 404
    assert '/studio/stream' not in c.get('/studio', headers=heads['admin']).text


def test_routes_need_the_studio_permission(client, monkeypatch):
    c, heads = client
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'true')
    for role in ('admin', 'developer'):            # developer: the seeded studio:* permission
        r = c.get('/studio/stream', headers=heads[role], follow_redirects=False)
        assert r.status_code == 200, (role, r.status_code)
        assert 'stKinds' in r.text and 'MCP Studio Stream Tool Creator Guide' in r.text
        opts = c.get('/api/studio/stream/options', headers=heads[role]).json()
        assert opts['success'] and {k['kind'] for k in opts['options']['kinds']} >= {'poll', 'internal'}
    assert '/studio/stream' in c.get('/studio', headers=heads['admin']).text
    r = c.get('/studio/stream', headers=heads['user'], follow_redirects=False)
    assert r.status_code == 403
    assert c.post('/admin/studio/stream/build', json={'form': {}}, headers=heads['user']).status_code == 403
    r = c.post('/admin/studio/stream/build', headers=heads['admin'], json={'form': {
        'name': f'zz_{uuid.uuid4().hex[:6]}_feed', 'description': 'A test feed of SAJHA catalog events, never deployed.',
        'source': {'type': 'internal', 'settings': {}}, 'modes': ['events']}})
    body = r.json()
    assert r.status_code == 200 and body['success'] and body['hash'] and 'config' in body, body
    r = c.post('/admin/studio/stream/deploy', headers=heads['admin'],
               json={'form': {'name': 'zz_x'}, 'hash': 'x', 'approve': False})
    assert r.status_code == 400 and 'approval' in r.json()['error']
