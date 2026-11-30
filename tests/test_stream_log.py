# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
The state store's ordered log (stream event logs; docs/architecture/Streaming Tools.md §4)
on every backend that has one: memory, fakeredis and a real Redis when one answers at
SAJHA_TEST_REDIS_URL. The database backend has no log.
"""

import tempfile
import time

import pytest

from tests.test_state_store import _make

LOG_BACKENDS = ["memory", "fakeredis", "redis"]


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


def test_database_backend_has_no_log():
    with tempfile.TemporaryDirectory() as tmp:
        s = _make("database", tmp)
        try:
            assert s.supports_log is False
            with pytest.raises(NotImplementedError):
                s.log_append("x", {}, max_len=1)
        finally:
            s.close()
