# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
The "streams" planner (config/planners/streams.yaml) and its eval set (config/evals/streams.yaml) on the
offline mock provider: reading a stream through a digest or the sources list never arms a watch, and a
request to be told later stops for the caller's confirmation before anything is armed.
"""

import glob
import importlib
import json

import pytest
import yaml

from sajha.ai.intelligence import IntelligenceService
from sajha.ai.llm import RequestContext
from sajha.ai.llm.settings import AskSettings
from sajha.ai.planners_engine import PlannerRegistry, set_registry
from sajha.quality import evals as E
from tests.ai.conftest import make_gateway

RECORDS = 'data/test_streams_planner_records'
EVAL_CTX = dict(user_id='eval', roles=['admin'], is_admin=True)


class Box:
    def __init__(self):
        self.tools = {}
        for f in sorted(glob.glob('config/tools/sajha/sajha_stream_*.json')) + ['config/tools/sajha/sajha_events_stream.json']:
            cfg = json.load(open(f))
            mod, cls = cfg['implementation'].rsplit('.', 1)
            self.tools[cfg['name']] = getattr(importlib.import_module(mod), cls)(cfg)

    def get_tool(self, name):
        return self.tools.get(name)


@pytest.fixture
def streams(tmp_path, monkeypatch):
    from sajha.core import state as state_mod
    from sajha.core.state.memory import MemoryStateStore
    from sajha.streams import cursor as cursors, service as service_mod, settings, topics
    from sajha.streams.service import StreamService
    for k, v in {'ENABLED': 'true', 'TOPICS_DEFAULT_ENABLED': 'true', 'CURSOR_SECRET': 's',
                 'RECORDS_DIR': RECORDS}.items():
        monkeypatch.setenv(f'SAJHA_STREAMS_{k}', v)
    settings.reset_for_tests()
    topics.reset_for_tests()
    cursors.reset_secret_cache()
    monkeypatch.setattr(settings, 'overrides', lambda: {})
    store = MemoryStateStore()
    state_mod.set_state_store(store)
    box = Box()
    svc = StreamService(registry=box, store=store, worker_id='w1')
    monkeypatch.setattr(service_mod, '_service', svc)
    reg = PlannerRegistry()
    set_registry(reg)
    yield box, reg
    set_registry(None)
    svc.shutdown()
    state_mod.set_state_store(None)
    import shutil
    shutil.rmtree(RECORDS, ignore_errors=True)


def test_the_planner_file_loads():
    from sajha.ai.planners_engine.model import planner_schema
    import jsonschema
    reg = PlannerRegistry()
    set_registry(reg)
    try:
        d = yaml.safe_load(open('config/planners/streams.yaml'))
        jsonschema.Draft202012Validator(planner_schema()).validate(d)
        assert reg.entry('streams').pdef is not None and not reg.errors
    finally:
        set_registry(None)


def test_the_streams_eval_set_passes_offline(streams):
    box, _ = streams
    es = E.load_sets('config/evals')['streams']
    assert es.planners == ['streams'] and es.models == ['mock/mock-planner']
    svc = IntelligenceService(make_gateway(), box, settings=AskSettings(audit=False, planner='streams'))
    run = E.run_set(svc, es, model='mock/mock-planner', planner='streams', ctx=RequestContext(**EVAL_CTX))
    failed = [(q['id'], q['reasons'], q['answer'], q['tools_called']) for q in run['questions'] if not q['passed']]
    assert run['summary']['pass_rate'] == 1.0, failed
    watch = next(q for q in run['questions'] if q['id'] == 'watch-needs-confirmation')
    assert watch['tools_called'] == [] and watch['stopped_by'] == 'needs_input'


def test_reading_never_offers_the_watch_tool(streams):
    """The read stage denies sajha_stream_watch, so a question that names it still cannot arm one."""
    box, _ = streams
    svc = IntelligenceService(make_gateway(), box, settings=AskSettings(audit=False, planner='streams'))
    res = svc.ask('Use sajha_stream_watch on the events stream digest', RequestContext(**EVAL_CTX),
                  model='mock/mock-planner', planner='streams')
    assert 'sajha_stream_watch' not in [s.name for s in res.steps]
