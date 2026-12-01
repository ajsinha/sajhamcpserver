# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
The state store's ordered log (stream event logs; docs/architecture/Streaming Tools.md §4)
on every backend: memory, fakeredis, a real Redis when one answers at SAJHA_TEST_REDIS_URL,
the database backend on SQLite, and on PostgreSQL when SAJHA_TEST_PG_URL names a disposable
database (tests/pg_support.py builds the schema from db/scripts/postgresql/schema.sql). The tests
over ``store`` are the contract: the same calls give the same answers on each backend.
"""

import tempfile
import threading
import time

import pytest

from tests.test_state_store import _make

LOG_BACKENDS = ["memory", "fakeredis", "redis", "database", "database_pg"]


@pytest.fixture(params=LOG_BACKENDS)
def store(request):
    with tempfile.TemporaryDirectory() as tmp:
        s = _make(request.param, tmp)
        yield s
        try:
            s.delete_prefix("")
        finally:
            s.close()


def test_append_assigns_increasing_sequence_numbers(store):
    assert store.supports_log
    assert store.log_bounds("t1") == (None, 0)
    seqs = [store.log_append("t1", {"n": i}, max_len=100, ttl=60) for i in range(5)]
    assert seqs == [1, 2, 3, 4, 5]
    assert store.log_bounds("t1") == (1, 5)


def test_read_after_sequence_with_limit(store):
    for i in range(10):
        store.log_append("t2", {"n": i}, max_len=100, ttl=60)
    got = store.log_read("t2", after_seq=3, limit=4)
    assert [s for s, _, _ in got] == [4, 5, 6, 7]
    assert [e["n"] for _, _, e in got] == [3, 4, 5, 6]
    assert all(isinstance(at, float) and at > 0 for _, at, _ in got)
    assert store.log_read("t2", after_seq=10, limit=5) == []
    assert store.log_read("t2", after_seq=0, limit=0) == []
    assert store.log_read("missing", after_seq=0, limit=5) == []


def test_trim_by_length_keeps_sequence_counter(store):
    for i in range(12):
        store.log_append("t3", {"n": i}, max_len=5, ttl=60)
    first, last = store.log_bounds("t3")
    assert (first, last) == (8, 12)
    assert [s for s, _, _ in store.log_read("t3", 0, 100)] == [8, 9, 10, 11, 12]
    # the next append continues the numbering
    assert store.log_append("t3", {"n": 99}, max_len=5, ttl=60) == 13


def test_trim_by_age_and_read_filters_old_events(store):
    store.log_append("t4", {"n": 0}, max_len=100, ttl=60)
    store.log_append("t4", {"n": 1}, max_len=100, ttl=60)
    time.sleep(0.25)
    # read with a max_age shorter than the events' age returns nothing, before any trim
    assert store.log_read("t4", 0, 10, max_age=0.1) == []
    store.log_append("t4", {"n": 2}, max_len=100, max_age=0.1, ttl=60)
    assert store.log_bounds("t4") == (3, 3)
    assert [e["n"] for _, _, e in store.log_read("t4", 0, 10)] == [2]


def test_log_expires_whole(store):
    store.log_append("t5", {"n": 0}, max_len=10, ttl=0.2)
    assert store.log_bounds("t5") == (1, 1)
    time.sleep(0.35)
    assert store.log_bounds("t5") == (None, 0)
    assert store.log_read("t5", 0, 10) == []
    assert store.log_append("t5", {"n": 1}, max_len=10, ttl=60) == 1


def test_delete(store):
    store.log_append("t6", {"n": 0}, max_len=10, ttl=60)
    assert store.log_delete("t6") is True
    assert store.log_bounds("t6") == (None, 0)
    assert store.log_delete("t6") is False


def test_log_keys_do_not_disturb_key_value_api(store):
    store.log_append("t7", {"n": 0}, max_len=10, ttl=60)
    store.set("t7x", {"v": 1})
    assert dict(store.scan("t7")) == {"t7x": {"v": 1}}
    assert store.get("t7") is None


def test_append_many_matches_one_by_one(store):
    assert store.log_append_many("t8", [], max_len=5, ttl=60) == []
    assert store.log_append_many("t8", [{"n": i} for i in range(3)], max_len=5, ttl=60) == [1, 2, 3]
    # a batch longer than the maximum length keeps only the newest events; numbering continues
    assert store.log_append_many("t8", [{"n": i} for i in range(3, 10)], max_len=5, ttl=60) == list(range(4, 11))
    assert store.log_bounds("t8") == (6, 10)
    assert [e["n"] for _, _, e in store.log_read("t8", 0, 100)] == [5, 6, 7, 8, 9]


def test_bounds_show_trimming_and_resets(store):
    """A reader behind the oldest retained event sees it through log_bounds (the service turns it
    into a ``retention`` gap); after a delete and a new append, ``last`` falls below an old cursor
    (a ``log_reset`` gap)."""
    for i in range(10):
        store.log_append("t9", {"n": i}, max_len=3, ttl=60)
    assert store.log_bounds("t9") == (8, 10)
    assert [s for s, _, _ in store.log_read("t9", 2, 100)] == [8, 9, 10]
    store.log_delete("t9")
    store.log_append("t9", {"n": 0}, max_len=3, ttl=60)
    assert store.log_bounds("t9") == (1, 1)


def test_no_ttl_keeps_log(store):
    store.log_append("t10", {"n": 0}, max_len=10, ttl=0.2)
    store.log_append("t10", {"n": 1}, max_len=10)       # ttl None: no expiry any more
    time.sleep(0.35)
    assert store.log_bounds("t10") == (1, 2)


def test_logs_are_separate(store):
    store.log_append("a", {"n": 0}, max_len=10, ttl=60)
    store.log_append("ab", {"n": 0}, max_len=10, ttl=60)
    store.log_append("ab", {"n": 1}, max_len=10, ttl=60)
    assert store.log_bounds("a") == (1, 1) and store.log_bounds("ab") == (1, 2)
    assert store.log_delete("a") and store.log_bounds("ab") == (1, 2)


def test_values_round_trip_as_json(store):
    ev = {"s": "x|y'\"z%_", "u": "é中", "n": 1.5, "l": [1, None, True], "d": {"k": {}}}
    store.log_append("t11", ev, max_len=10, ttl=60)
    store.log_append("t11", "plain", max_len=10, ttl=60)
    assert [e for _, _, e in store.log_read("t11", 0, 10)] == [ev, "plain"]


def _trace(store):
    """A fixed sequence of log calls; the answers must be the same on every backend."""
    out = [store.log_bounds("c"),
           [store.log_append("c", {"n": i}, max_len=4, ttl=60) for i in range(6)],
           store.log_append_many("c", [{"n": 10}, {"n": 11}], max_len=4, ttl=60),
           store.log_bounds("c"),
           [(s, e) for s, _, e in store.log_read("c", 0, 2)],
           [(s, e) for s, _, e in store.log_read("c", 6, 10)],
           store.log_read("c", 8, 10),
           store.log_delete("c"),
           store.log_delete("c"),
           store.log_bounds("c"),
           store.log_append("c", {"n": 0}, max_len=4, ttl=60)]
    return out


def test_same_answers_as_memory(store):
    from sajha.core.state.memory import MemoryStateStore
    assert _trace(store) == _trace(MemoryStateStore("ref:"))


# ── the database log: concurrency, the janitor, connections, missing tables ─────────

@pytest.fixture(params=["database", "database_pg"])
def db_store(request):
    with tempfile.TemporaryDirectory() as tmp:
        s = _make(request.param, tmp)
        yield s
        try:
            s.delete_prefix("")
        finally:
            s.close()


def test_concurrent_appenders_get_unique_contiguous_sequence_numbers(db_store):
    """Several threads (each with its own connection, as several workers have) append to one log,
    singly and in batches, and to a second log; every sequence number is assigned exactly once,
    none is skipped, and the maximum length holds exactly."""
    threads, per = 8, 25
    got, errors = [], []
    lock = threading.Lock()

    def work(i):
        try:
            mine = []
            for j in range(per):
                if j % 5 == 4:
                    mine.extend(db_store.log_append_many("cc", [{"w": i, "j": j}, {"w": i, "j": -j}],
                                                         max_len=30, ttl=60))
                else:
                    mine.append(db_store.log_append("cc", {"w": i, "j": j}, max_len=30, ttl=60))
                db_store.log_append("cc2", {"w": i}, max_len=1000, ttl=60)
            with lock:
                got.extend(mine)
        except Exception as e:                       # pragma: no cover - reported below
            errors.append(e)
    ts = [threading.Thread(target=work, args=(i,)) for i in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(120)
    assert not errors, errors
    total = threads * (per + per // 5)
    assert sorted(got) == list(range(1, total + 1))
    assert db_store.log_bounds("cc") == (total - 29, total)
    assert [s for s, _, _ in db_store.log_read("cc", 0, 1000)] == list(range(total - 29, total + 1))
    assert db_store.log_bounds("cc2") == (1, threads * per)


def _rows(store, table, key):
    from sqlalchemy import func, select
    with store.engine.connect() as c:
        return c.execute(select(func.count()).select_from(table).where(table.c.k == store.k(key))).scalar()


def test_janitor_deletes_expired_logs_and_trims_idle_logs_by_age(db_store):
    from sajha.core.state.database import LOG_EVENTS_TABLE, LOGS_TABLE
    db_store.log_append("j1", {"n": 0}, max_len=10, ttl=0.1)
    db_store.log_append("j2", {"n": 0}, max_len=10, max_age=0.1, ttl=60)
    db_store.log_append("j2", {"n": 1}, max_len=10, max_age=0.1, ttl=60)
    db_store.log_append("j3", {"n": 0}, max_len=10, max_age=60, ttl=60)
    time.sleep(0.2)
    db_store.log_append("j2", {"n": 2}, max_len=10, max_age=0.1, ttl=60)   # an append trims by age itself
    assert db_store.log_bounds("j2") == (3, 3)
    assert _rows(db_store, LOGS_TABLE, "j1") == 1 and _rows(db_store, LOG_EVENTS_TABLE, "j1") == 1
    assert db_store.log_sweep()["expired"] >= 1
    assert _rows(db_store, LOGS_TABLE, "j1") == 0 and _rows(db_store, LOG_EVENTS_TABLE, "j1") == 0
    assert db_store.log_bounds("j3") == (1, 1)                              # not aged: untouched
    # an idle log: its events age out with no append to trim them; the janitor does it
    db_store.log_append("j4", {"n": 0}, max_len=10, max_age=0.1, ttl=60)
    time.sleep(0.2)
    assert db_store.log_bounds("j4") == (1, 1)
    assert db_store.log_sweep()["trimmed"] >= 1
    assert db_store.log_bounds("j4") == (None, 1)                           # the counter stays
    assert db_store.log_append("j4", {"n": 1}, max_len=10, max_age=0.1, ttl=60) == 2


def test_janitor_work_is_bounded(db_store):
    for i in range(7):
        db_store.log_append(f"b{i}", {"n": 0}, max_len=10, ttl=0.05)
    time.sleep(0.1)
    assert db_store.log_sweep(batch=3)["expired"] == 3
    assert db_store.log_sweep(batch=3)["expired"] == 3
    assert db_store.log_sweep(batch=3)["expired"] >= 1


def test_janitor_never_drops_a_log_revived_by_an_append(db_store):
    db_store.log_append("rv", {"n": 0}, max_len=10, ttl=0.05)
    time.sleep(0.1)
    assert db_store.log_append("rv", {"n": 1}, max_len=10, ttl=60) == 1     # reset: numbering restarts
    db_store.log_sweep()
    assert db_store.log_bounds("rv") == (1, 1)
    assert [e["n"] for _, _, e in db_store.log_read("rv", 0, 10)] == [1]


def test_log_calls_hold_no_connection(db_store):
    """Every log call returns its connection: nothing is checked out of the pool afterwards."""
    db_store.log_append("p", {"n": 0}, max_len=10, ttl=60)
    db_store.log_read("p", 0, 10)
    db_store.log_bounds("p")
    db_store.log_delete("p")
    db_store.log_sweep()
    pool = db_store.engine.pool
    if hasattr(pool, "checkedout"):
        assert pool.checkedout() == 0


def test_database_without_log_tables_keeps_streams_off(monkeypatch):
    """On a database whose schema predates the log tables (PostgreSQL, where SAJHA runs no DDL) the
    store still works, ``supports_log`` is False and the reason names the schema file."""
    from sajha.core.state import database as dbmod
    with tempfile.TemporaryDirectory() as tmp:
        s = _make("database", tmp)
        try:
            monkeypatch.setattr(dbmod, "log_tables_missing", lambda engine: ["sajha_state_logs"])
            assert s.supports_log is False
            assert "sajha_state_logs" in s.log_unavailable_reason and "schema" in s.log_unavailable_reason
            s.set("k", 1)
            assert s.get("k") == 1
        finally:
            s.close()
