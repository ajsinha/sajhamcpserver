# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
Streaming tools stay pluggable (docs/architecture/Streaming Tools.md §1A): they are ordinary tool
configs loaded by the ordinary registry, held back while streams.* settings do not admit them, and
with streams off the catalog and every other tool behave exactly as before.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOME = 'zz_stream_tools'
SHARED = ['sajha_stream_read', 'sajha_stream_close', 'sajha_stream_list', 'sajha_stream_list_sources',
          'sajha_stream_describe']


@pytest.fixture
def reg(tmp_path, monkeypatch):
    import sajha.core.storage as storage
    from sajha.core import state as state_mod
    from sajha.core.state.memory import MemoryStateStore
    from sajha.streams import settings
    from sajha.tools.tools_registry import ToolsRegistry
    monkeypatch.setenv('SAJHA_CONFIG_TOOLS_DIR', HOME)
    monkeypatch.setattr(storage, '_storage', storage.LocalStorageBackend(str(tmp_path)))
    monkeypatch.setattr(ToolsRegistry, 'start_monitoring', lambda self: None)
    monkeypatch.setattr(ToolsRegistry, 'start_retrying', lambda self: None)
    monkeypatch.setattr(settings, 'overrides', lambda: {})
    state_mod.set_state_store(MemoryStateStore())
    base = tmp_path / HOME
    (base / 'sajha').mkdir(parents=True)
    (base / 'hazards').mkdir(parents=True)
    for name in SHARED:
        shutil.copy(REPO / 'config/tools/sajha' / f'{name}.json', base / 'sajha' / f'{name}.json')
    shutil.copy(REPO / 'config/tools/hazards/hazards_earthquakes.json', base / 'hazards')
    shutil.copy(REPO / 'config/tools/hazards/hazards_earthquakes_stream.json', base / 'hazards')
    monkeypatch.setattr(ToolsRegistry, '_instance', None)
    yield ToolsRegistry, base
    state_mod.set_state_store(None)


def test_streams_off_holds_every_stream_config(reg, monkeypatch):
    cls, base = reg
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'false')
    r = cls()
    assert 'hazards_earthquakes' in r.tools                        # ordinary tools load as always
    assert not any(n.startswith('sajha_stream_') or n.endswith('_stream') for n in r.tools)
    held = r.get_stream_held()
    assert set(SHARED) | {'hazards_earthquakes_stream'} <= set(held)
    assert all(v == 'streams.enabled is false' for v in held.values())
    assert not r.tool_errors


def test_streams_on_admits_them_and_switches_remove_them(reg, monkeypatch):
    cls, base = reg
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'true')
    r = cls()
    assert set(SHARED) <= set(r.tools) and 'hazards_earthquakes_stream' in r.tools
    from sajha.streams.tool import StreamingTool
    assert isinstance(r.tools['hazards_earthquakes_stream'], StreamingTool)
    monkeypatch.setenv('SAJHA_STREAMS_SOURCES_POLL_ENABLED', 'false')
    r.refresh_stream_gate()
    assert 'hazards_earthquakes_stream' not in r.tools
    assert r.get_stream_held()['hazards_earthquakes_stream'] == 'streams.sources.poll.enabled is off'
    monkeypatch.setenv('SAJHA_STREAMS_SOURCES_POLL_ENABLED', 'true')
    r.refresh_stream_gate()
    assert 'hazards_earthquakes_stream' in r.tools and not r.get_stream_held()


def test_a_new_feed_is_one_config_file(reg, monkeypatch):
    cls, base = reg
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'true')
    r = cls()
    cfg = json.loads((base / 'hazards' / 'hazards_earthquakes_stream.json').read_text())
    cfg['name'] = 'hazards_big_quakes_stream'
    cfg['inputSchema']['properties']['min_magnitude']['default'] = 6
    (base / 'hazards' / 'hazards_big_quakes_stream.json').write_text(json.dumps(cfg))
    r.rescan(changed=[f'{HOME}/hazards/hazards_big_quakes_stream.json'])
    assert 'hazards_big_quakes_stream' in r.tools
    r.disable_tool('hazards_big_quakes_stream')
    assert not r.tools['hazards_big_quakes_stream'].enabled
    (base / 'hazards' / 'hazards_big_quakes_stream.json').unlink()
    r.rescan(deleted=[f'{HOME}/hazards/hazards_big_quakes_stream.json'])
    assert 'hazards_big_quakes_stream' not in r.tools


def test_database_without_log_tables_keeps_only_discovery_tools(reg, monkeypatch, tmp_path):
    """The database backend has a log (L62) once its tables exist; on a database without them
    (PostgreSQL before the operator applies the schema file) only the discovery tools remain."""
    cls, base = reg
    from sajha.core import state as state_mod
    from sajha.core.state import database as dbmod
    from sajha.core.state.database import DatabaseStateStore
    monkeypatch.setattr(dbmod, 'log_tables_missing', lambda engine: ['sajha_state_logs'])
    db = DatabaseStateStore(url=f'sqlite:///{tmp_path}/s.db')
    state_mod.set_state_store(db)
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'true')
    try:
        r = cls()
        present = {n for n in r.tools if n.startswith('sajha_stream_')}
        assert present == {'sajha_stream_list_sources', 'sajha_stream_describe'}
        assert 'hazards_earthquakes_stream' not in r.tools
        out = r.tools['sajha_stream_list_sources'].execute({})
        assert out['available'] is False and 'state.backend' in out['reason']
    finally:
        db.close()


def test_streams_off_starts_no_service_thread():
    """A fresh process that loads the whole catalog with streams off imports no stream service,
    source or tool module and starts no streams thread."""
    code = (
        "import os, threading, sys\n"
        "os.environ['SAJHA_STREAMS_ENABLED']='false'\n"
        "from sajha.tools.tools_registry import ToolsRegistry\n"
        "ToolsRegistry.start_monitoring=lambda self: None\n"
        "ToolsRegistry.start_retrying=lambda self: None\n"
        "r=ToolsRegistry()\n"
        "from sajha.streams.runtime import init_streams\n"
        "init_streams(r)\n"
        "bad=[m for m in sys.modules if m.startswith('sajha.streams.') and m.split('.')[-1] not in ('settings','gate','runtime')]\n"
        "threads=[t.name for t in threading.enumerate() if 'stream' in t.name]\n"
        "print('BAD', bad, threads)\n"
        "assert not bad and not threads, (bad, threads)\n"
        "assert len(r.tools) > 100\n"
    )
    res = subprocess.run([sys.executable, '-c', code], cwd=str(REPO), capture_output=True, text=True, timeout=300)
    assert res.returncode == 0, res.stdout[-2000:] + res.stderr[-3000:]


def test_lint_reports_refused_and_held_stream_configs(reg, monkeypatch):
    cls, base = reg
    from sajha.quality.lint import lint_registry
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'true')
    cfg = json.loads((base / 'hazards' / 'hazards_earthquakes_stream.json').read_text())
    cfg['name'] = 'hazards_bad_stream'
    cfg['annotations'] = {}
    cfg['stream'].pop('retention')
    (base / 'hazards' / 'hazards_bad_stream.json').write_text(json.dumps(cfg))
    r = cls()
    found = {(f.tool, f.rule) for f in lint_registry(r, 'hazards_*')}
    assert ('hazards_bad_stream', 'stream-config') in found
    msgs = [f.message for f in lint_registry(r, 'hazards_bad_stream') if f.rule == 'stream-config']
    assert any('readOnlyHint' in m for m in msgs) and any('retention' in m for m in msgs)
    monkeypatch.setenv('SAJHA_STREAMS_SOURCES_POLL_ENABLED', 'false')
    r.refresh_stream_gate()
    held = [f for f in lint_registry(r, 'hazards_earthquakes_stream') if f.rule == 'stream-held']
    assert held and 'sources.poll' in held[0].message


def test_monitor_scan_is_cheap_when_idle_and_announces_a_change_once(reg, monkeypatch):
    """The 5-second monitor fingerprints the catalog only when a file changed (Fable's performance
    review 3.4): an idle scan computes no fingerprint and publishes nothing; a new file is loaded in
    one scan and announced exactly once."""
    cls, base = reg
    import sajha.tools.tools_registry as tr
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'false')
    r = cls()
    published, fingerprints = [], []
    monkeypatch.setattr(tr, '_publish_tools_changed', lambda: published.append(1))
    real_fp = r._catalog_fingerprint
    monkeypatch.setattr(r, '_catalog_fingerprint', lambda: fingerprints.append(1) or real_fp())
    r._scan_once()
    r._scan_once()
    assert fingerprints == [] and published == []
    cfg = json.loads((base / 'hazards' / 'hazards_earthquakes.json').read_text())
    cfg['name'] = 'hazards_earthquakes_copy'
    (base / 'hazards' / 'hazards_earthquakes_copy.json').write_text(json.dumps(cfg))
    r._scan_once()
    assert 'hazards_earthquakes_copy' in r.tools and published == [1]
    r._scan_once()
    assert published == [1]


def test_catalog_cache_follows_every_change(reg, monkeypatch):
    """get_all_tools is memoised per catalog generation (performance review 3.3); every change shows at once."""
    cls, base = reg
    monkeypatch.setenv('SAJHA_STREAMS_ENABLED', 'false')
    r = cls()
    names = lambda: [t['name'] for t in r.get_all_tools()]
    first = names()
    assert first == sorted(first) and 'hazards_earthquakes' in first
    assert r.get_all_tools() is not r.get_all_tools() and r.get_all_tools()[0] is not r.get_all_tools()[0]
    r.disable_tool('hazards_earthquakes')
    assert 'hazards_earthquakes' not in names()
    r.tools['hazards_earthquakes'].enable()                       # a tool's own enable(), not the registry's
    assert 'hazards_earthquakes' in names()
    r.unregister_tool('hazards_earthquakes')
    assert 'hazards_earthquakes' not in names()
