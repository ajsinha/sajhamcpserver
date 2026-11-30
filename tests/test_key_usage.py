# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""Database API key usage is counted in memory and written in batches (sajha/auth/key_usage.py)."""

import uuid

import pytest


@pytest.fixture
def scratch_db(tmp_path, monkeypatch):
    from sajha.core.config import get_settings
    from sajha.db import engine as eng
    saved = (eng._engine, eng._SessionLocal)
    eng._engine = eng._SessionLocal = None
    s = get_settings()
    monkeypatch.setattr(type(s), 'database_url', property(lambda self: f'sqlite:///{tmp_path}/k.db'))
    eng.init_db(s)
    yield
    eng._engine, eng._SessionLocal = saved


def test_usage_is_batched_and_increments(scratch_db):
    from sajha.auth import key_usage
    from sajha.db.dao import ApiKeyDAO
    from sajha.db.engine import session_scope
    from sajha.db.models import ApiKey
    raw = f'sja_{uuid.uuid4().hex}'
    with session_scope(commit=True) as db:
        dao = ApiKeyDAO(db)
        k = dao.create(ApiKey(key_hash=dao.hash_key(raw), key_prefix=raw[:8], name=f'k{uuid.uuid4().hex[:6]}'))
        kid = k.id
    key_usage.flush()
    for _ in range(5):
        key_usage.note(kid)
    assert key_usage.pending()[kid][0] == 5
    with session_scope() as db:
        assert (db.get(ApiKey, kid).usage_count or 0) == 0          # nothing written per request
    assert key_usage.flush() >= 1
    key_usage.note(kid)
    key_usage.flush()
    with session_scope(commit=True) as db:
        row = db.get(ApiKey, kid)
        assert row.usage_count == 6 and row.last_used is not None
        db.delete(row)


def test_replay_store_is_bounded_overall_and_keeps_big_arguments_as_a_preview():
    from sajha.core.tool_health import ExecutionReplayStore
    st = ExecutionReplayStore(max_per_tool=3, max_total=10)
    for i in range(40):
        st.record(f't{i % 8}', {'i': i}, {'ok': i}, 1.0)
    held = sum(len(st.get_history(f't{k}')) for k in range(8))
    assert held <= 10
    st.record('big', {'blob': 'x' * 10000}, {'r': 'y' * 500}, 1.0)
    e = st.get_history('big')[0]
    assert e['arguments']['_truncated'] and e['result_size'] > 500 and e['result_preview'].endswith('...')
