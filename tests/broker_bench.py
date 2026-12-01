# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
The broker container test bench (docs/architecture/Streaming Tools.md §16.7): one fixture,
``broker_bench``, over every broker kind a test names, each a :class:`Bench` registered with
:func:`register_bench`. A test is skipped when its broker does not answer, and every test ends with a
"broker unchanged afterwards" check for its kind (Kafka: no consumer group of SAJHA's and no committed
offset on the bench's topics; a later kind adds its own, such as queue depth and consumer count).

    from tests.broker_bench import broker_bench  # noqa: F401  (the fixture)

    @pytest.mark.parametrize('broker_bench', ['kafka'], indirect=True)
    def test_x(broker_bench):
        name = broker_bench.create('orders', partitions=2)       # a uniquely named destination
        broker_bench.produce(name, b'{"n": 1}', key=b'k')
        record = broker_bench.connection('bus')                    # a Data Connectors record for it
        ...                                                        # cleanup and the check are automatic

Addresses come from the environment, so a CI job or a developer points the bench at its containers:
``SAJHA_TEST_KAFKA`` (default ``localhost:9092``), ``SAJHA_TEST_KAFKA_TX`` (a Kafka whose transaction
log can be written on one node, default ``localhost:59092``), ``SAJHA_TEST_SCHEMA_REGISTRY`` (default
``http://localhost:58081``).

To add a kind: subclass :class:`Bench` (``available``, ``create``, ``produce``, ``connection``,
``snapshot``, ``assert_unchanged``, ``cleanup``) and call ``register_bench('<kind>', YourBench)``.
"""

from __future__ import annotations

import os
import uuid
from typing import Any, Dict, List, Optional, Tuple, Type

import pytest


class Bench:
    """One broker kind's container, as tests see it."""

    kind = ''
    #: where the broker is (from the environment)
    address = ''

    def available(self) -> bool:
        return False

    def unique(self, prefix: str) -> str:
        return f'sajha_bench_{prefix}_{uuid.uuid4().hex[:8]}'

    def create(self, prefix: str, **kw: Any) -> str:
        """A uniquely named destination (deleted by :meth:`cleanup`)."""
        raise NotImplementedError

    def produce(self, name: str, value: Optional[bytes], key: Optional[bytes] = None,
                headers: Optional[List[Tuple[str, bytes]]] = None, **kw: Any) -> None:
        raise NotImplementedError

    def connection(self, cid: str, **options: Any) -> Dict[str, Any]:
        """A Data Connectors record for this broker allowing the bench's destinations."""
        raise NotImplementedError

    def snapshot(self) -> Any:
        """What "the broker is unchanged" compares, taken before and after the test."""
        return None

    def assert_unchanged(self, before: Any, after: Any) -> None:
        assert before == after

    def cleanup(self) -> None:
        pass


BENCHES: Dict[str, Type[Bench]] = {}


def register_bench(kind: str, cls: Type[Bench]) -> None:
    BENCHES[kind] = cls


# ── Kafka ──────────────────────────────────────────────────────────────

class KafkaBench(Bench):
    kind = 'kafka'
    env = 'SAJHA_TEST_KAFKA'
    default = 'localhost:9092'

    def __init__(self):
        self.address = os.environ.get(self.env, self.default)
        self.topics: List[str] = []
        self._producer = None
        self.registry_url = os.environ.get('SAJHA_TEST_SCHEMA_REGISTRY', 'http://localhost:58081')
        self.subjects: List[str] = []

    @property
    def ck(self):
        import confluent_kafka
        import confluent_kafka.admin  # noqa: F401
        return confluent_kafka

    def admin(self):
        return self.ck.admin.AdminClient({'bootstrap.servers': self.address, 'socket.timeout.ms': 3000})

    def available(self) -> bool:
        try:
            self.admin().list_topics(timeout=3)
            return True
        except Exception:
            return False

    def registry_available(self) -> bool:
        try:
            import httpx
            return httpx.get(self.registry_url + '/subjects', timeout=2).status_code == 200
        except Exception:
            return False

    def create(self, prefix: str, partitions: int = 1, config: Optional[Dict[str, str]] = None) -> str:
        name = self.unique(prefix)
        nt = self.ck.admin.NewTopic(name, num_partitions=partitions, replication_factor=1, config=config or {})
        admin = self.admin()                       # held: the futures die with their client
        admin.create_topics([nt])[name].result(15)
        self.topics.append(name)
        return name

    def producer(self):
        if self._producer is None:
            self._producer = self.ck.Producer({'bootstrap.servers': self.address})
        return self._producer

    def produce(self, name, value, key=None, headers=None, partition=None, timestamp_ms=None, flush=True):
        kw: Dict[str, Any] = {'key': key, 'value': value, 'headers': headers or None}
        if partition is not None:
            kw['partition'] = partition
        if timestamp_ms is not None:
            kw['timestamp'] = int(timestamp_ms)
        self.producer().produce(name, **kw)
        if flush:
            self.producer().flush(10)

    def connection(self, cid: str, **options: Any) -> Dict[str, Any]:
        rec = {'id': cid, 'kind': 'kafka', 'options': dict({'bootstrap_servers': self.address}, **options),
               'allow': {'topics': ['sajha_bench_*']}}
        return rec

    def register_schema(self, subject: str, schema: str, schema_type: str = 'AVRO',
                        references: Optional[list] = None) -> int:
        import httpx
        body: Dict[str, Any] = {'schema': schema, 'schemaType': schema_type}
        if references:
            body['references'] = references
        r = httpx.post(f'{self.registry_url}/subjects/{subject}/versions', json=body,
                       headers={'Content-Type': 'application/vnd.schemaregistry.v1+json'}, timeout=10)
        assert r.status_code == 200, r.text
        self.subjects.append(subject)
        return int(r.json()['id'])

    def snapshot(self) -> Any:
        """SAJHA's consumer groups, and every group's committed offsets on the bench's topics."""
        admin = self.admin()
        groups = [g.group_id for g in admin.list_consumer_groups().result(timeout=10).valid]
        ours = sorted(g for g in groups if g.startswith('sajha-'))
        committed: Dict[str, Any] = {}
        mine = set(self.topics)
        if mine:
            for g in groups:
                try:
                    req = [self.ck.ConsumerGroupTopicPartitions(g)]
                    res = admin.list_consumer_group_offsets(req)[g].result(timeout=10)
                    offs = sorted((tp.topic, tp.partition, tp.offset) for tp in res.topic_partitions
                                  if tp.topic in mine)
                    if offs:
                        committed[g] = offs
                except Exception:
                    continue
        return {'sajha_groups': ours, 'committed': committed}

    def assert_unchanged(self, before: Any, after: Any) -> None:
        assert after['sajha_groups'] == before['sajha_groups'], 'a consumer group of SAJHA\'s was left on the broker'
        assert after['committed'] == before['committed'], 'an offset was committed on a bench topic'

    def cleanup(self) -> None:
        if self.topics:
            try:
                admin = self.admin()
                for f in admin.delete_topics(self.topics).values():
                    f.result(15)
            except Exception:
                pass
        if self.subjects and self.registry_available():
            import httpx
            for s in self.subjects:
                for perm in ('', '?permanent=true'):
                    try:
                        httpx.delete(f'{self.registry_url}/subjects/{s}{perm}', timeout=5)
                    except Exception:
                        pass


class KafkaTxBench(KafkaBench):
    """A Kafka that can run transactions on one node (its transaction log's replication factor is 1)."""
    kind = 'kafka-tx'
    env = 'SAJHA_TEST_KAFKA_TX'
    default = 'localhost:59092'

    def transactional_producer(self):
        p = self.ck.Producer({'bootstrap.servers': self.address, 'transactional.id': self.unique('tx')})
        p.init_transactions(30)
        return p


register_bench('kafka', KafkaBench)
register_bench('kafka-tx', KafkaTxBench)


@pytest.fixture
def broker_bench(request):
    """The bench of the kind a test names (``indirect`` parametrization); skipped when absent; the
    broker is checked unchanged afterwards and the bench's destinations are deleted."""
    kind = getattr(request, 'param', None) or 'kafka'
    if kind not in BENCHES:
        pytest.fail(f'no test bench for broker kind {kind!r} (known: {", ".join(BENCHES)})')
    try:
        bench = BENCHES[kind]()
        up = bench.available()
    except ImportError as e:
        pytest.skip(f'{kind}: client library missing ({e})')
    if not up:
        pytest.skip(f'no {kind} broker at {bench.address}')
    before = bench.snapshot()
    try:
        yield bench
        bench.assert_unchanged(before, bench.snapshot())
    finally:
        bench.cleanup()
