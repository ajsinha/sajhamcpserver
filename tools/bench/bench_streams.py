#!/usr/bin/env python3
# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
The streaming tools' rate envelope (docs/architecture/Streaming Tools.md §4; results published in
docs/architecture/Scaling and State.md §9).

In process, on each state backend that answers (``memory``; ``redis`` at ``--redis``, default
redis://127.0.0.1:6379/14, skipped when none answers; ``database`` on a SQLite file in a temporary
directory, or at ``--database``, a SQLAlchemy URL of a database that has the state tables, such as a
PostgreSQL one with db/scripts/postgresql/schema.sql applied), with a stream service and a source-less
streaming tool:

* **ingest**: events appended through ``StreamService.emit`` (clip, log append, state view, wake, hint,
  watch evaluation) per second, in batches of 1 and 100;
* **read**: ``sajha_stream_read`` latency (p50, p95) in events, digest and state mode with N subscribers
  reading the same topic from their own cursors;
* **wake**: the time from an append to a waiting read returning, in the same worker (a waiting read on
  another worker of the ``database`` backend is woken up to one ``state.database.poll_interval_ms`` later).

    .venv/bin/python tools/bench/bench_streams.py [--events 5000] [--readers 8] [--redis URL]
        [--database URL] [--backends memory,redis,database] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import tempfile
import threading
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))


def _store(kind: str, url: str):
    from sajha.core.state.memory import MemoryStateStore
    prefix = f'bench{uuid.uuid4().hex[:6]}:'
    if kind == 'memory':
        return MemoryStateStore(prefix)
    if kind == 'database':
        from sajha.core.state.database import DatabaseStateStore
        tmp = None
        if not url:
            tmp = tempfile.mkdtemp(prefix='sajha-bench-')
            url = f'sqlite:///{tmp}/state.db'
        s = DatabaseStateStore(url=url, prefix=prefix)
        s.bench_tmp = tmp                        # removed after the run
        return s if s.ping() and s.supports_log else None
    from sajha.core.state.redis_store import RedisStateStore
    s = RedisStateStore(url, prefix)
    if not s.ping():
        return None
    return s


def _setup(store):
    os.environ.update({'SAJHA_STREAMS_ENABLED': 'true', 'SAJHA_STREAMS_TOPICS_DEFAULT_ENABLED': 'true',
                       'SAJHA_STREAMS_CURSOR_SECRET': 'bench', 'SAJHA_STREAMS_HINTS_ENABLED': 'false'})
    from sajha.core import state as state_mod
    from sajha.observability.caller import Caller, set_caller
    from sajha.streams import service as service_mod, settings
    from sajha.streams.sources import register_source_kind
    from sajha.streams.sources.base import StreamSource
    from sajha.streams.tool import StreamingTool
    settings.reset_for_tests()
    settings.overrides = lambda: {}
    state_mod.set_state_store(store)

    class Quiet(StreamSource):
        kind = 'bench'
    register_source_kind('bench', Quiet)
    tool = StreamingTool({
        'name': 'bench_stream', 'implementation': 'sajha.streams.tool.StreamingTool', 'description': 'bench',
        'annotations': {'readOnlyHint': True}, 'inputSchema': {'type': 'object', 'properties': {}},
        'stream': {'source': {'type': 'bench'}, 'key': [], 'key_field': '$.sym', 'modes': ['state', 'digest', 'events'],
                   'retention': {'max_events': 100000, 'max_age_seconds': 3600},
                   'read': {'max_events': 200, 'max_bytes': 32768},
                   'digest': {'fields': {'$.px': ['count', 'min', 'max', 'mean']}}}})

    class Reg:
        tools = {tool.name: tool}

        def get_tool(self, n):
            return self.tools.get(n)
    svc = service_mod.StreamService(registry=Reg(), store=store, worker_id='bench')
    service_mod._service = svc
    set_caller(Caller('bench', access=lambda n: True))
    return svc, tool, service_mod


def _pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))] * 1000 if xs else 0.0


def run(kind: str, url: str, n_events: int, readers: int):
    store = _store(kind, url)
    if store is None:
        return {'backend': kind, 'skipped': 'no server'}
    svc, tool, service_mod = _setup(store)
    topic = service_mod.Topic('bench_stream', 'bench_stream', 'bench_stream', {})
    out = {'backend': kind}
    try:
        subs = [tool.execute({'mode': 'events'}) for _ in range(readers)]
        for batch in (1, 100):
            t = time.perf_counter()
            for i in range(0, n_events, batch):
                svc.emit(topic, [{'id': f'{batch}-{j}', 'data': {'sym': f'S{j % 500}', 'px': j % 97}}
                                 for j in range(i, min(n_events, i + batch))])
            out[f'ingest_eps_batch{batch}'] = round(n_events / (time.perf_counter() - t))
        for mode in ('events', 'digest', 'state'):
            lat = []
            for s in subs:
                cur = s['cursor']
                for _ in range(5):
                    t = time.perf_counter()
                    r = svc.read({'stream_id': s['stream_id'], 'cursor': cur, 'mode': mode})
                    lat.append(time.perf_counter() - t)
                    if mode == 'events':
                        cur = r['cursor']
            out[f'read_{mode}_p50_ms'] = round(_pct(lat, 0.5), 2)
            out[f'read_{mode}_p95_ms'] = round(_pct(lat, 0.95), 2)
        s = subs[0]
        head = svc.read({'stream_id': s['stream_id'], 'cursor': s['cursor'], 'start': 'now', 'mode': 'events',
                         'max_events': 200})
        cur = head['cursor']
        while head['stop_reason'] != 'caught_up':
            head = svc.read({'stream_id': s['stream_id'], 'cursor': cur, 'mode': 'events'})
            cur = head['cursor']
        wakes = []
        for _ in range(10):
            box = {}

            def waiter():
                from sajha.observability.caller import Caller, set_caller
                set_caller(Caller('bench', access=lambda n: True))
                r = svc.read({'stream_id': s['stream_id'], 'cursor': box['cur'], 'wait_ms': 5000})
                box['dt'] = time.perf_counter() - box['t_emit']
                box['cur2'] = r['cursor']
            box['cur'] = cur
            th = threading.Thread(target=waiter)
            th.start()
            time.sleep(0.05)
            box['t_emit'] = time.perf_counter()
            svc.emit(topic, [{'id': f'w{uuid.uuid4().hex}', 'data': {'sym': 'W', 'px': 1}}])
            th.join(10)
            wakes.append(box.get('dt', 5.0))
            cur = box.get('cur2', cur)
        out['wake_p50_ms'] = round(_pct(wakes, 0.5), 1)
        out['wake_p95_ms'] = round(_pct(wakes, 0.95), 1)
    finally:
        svc.shutdown()
        try:
            store.delete_prefix('')
            store.close()
        except Exception:
            pass
        if getattr(store, 'bench_tmp', None):
            import shutil
            shutil.rmtree(store.bench_tmp, ignore_errors=True)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--events', type=int, default=5000)
    ap.add_argument('--readers', type=int, default=8)
    ap.add_argument('--redis', default=os.environ.get('SAJHA_BENCH_REDIS_URL', 'redis://127.0.0.1:6379/14'))
    ap.add_argument('--database', default=os.environ.get('SAJHA_BENCH_DATABASE_URL', ''),
                    help='state database URL for the database backend (default: SQLite in a temporary directory)')
    ap.add_argument('--backends', default='memory,redis,database')
    ap.add_argument('--json', help='write the results here as JSON')
    a = ap.parse_args(argv)
    import logging
    logging.disable(logging.WARNING)
    urls = {'memory': '', 'redis': a.redis, 'database': a.database}
    rows = [run(k, urls.get(k, ''), a.events, a.readers) for k in a.backends.split(',') if k]
    env = {'python': platform.python_version(), 'cpu': platform.processor() or platform.machine(),
           'cores': os.cpu_count(), 'load': os.getloadavg()[0], 'events': a.events, 'readers': a.readers}
    print(json.dumps({'env': env, 'rows': rows}, indent=2))
    if a.json:
        with open(a.json, 'w') as f:
            json.dump({'env': env, 'rows': rows}, f, indent=2)
    return 0


if __name__ == '__main__':
    sys.exit(main())
