# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
The broker container test bench (docs/architecture/Streaming Tools.md §16.7): one fixture,
``broker_bench``, over every broker kind a test names, each a :class:`Bench` registered with
:func:`register_bench`. A test is skipped when its broker does not answer, and every test ends with a
"broker unchanged afterwards" check for its kind (Kafka: no consumer group of SAJHA's and no committed
offset on the bench's topics; ActiveMQ: every bench queue holds what the bench put on it and was never
dequeued, no consumer is left, and no durable subscription or subscription queue is left).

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
``http://localhost:58081``). ActiveMQ Classic (bench ``activemq``): ``SAJHA_TEST_ACTIVEMQ`` (STOMP, default
``localhost:61713``) and ``SAJHA_TEST_ACTIVEMQ_JOLOKIA`` (default ``http://localhost:18161/api/jolokia``).
ActiveMQ Artemis (bench ``activemq-artemis``): ``SAJHA_TEST_ARTEMIS`` (STOMP, default ``localhost:61813``),
``SAJHA_TEST_ARTEMIS_AMQP`` (default ``localhost:15772``) and ``SAJHA_TEST_ARTEMIS_JOLOKIA`` (default
``http://localhost:18261/console/jolokia``). The ActiveMQ defaults match these containers::

    docker run -d --name sajha-amq-classic -p 61713:61613 -p 18161:8161 apache/activemq-classic:6.1.7
    docker run -d --name sajha-amq-artemis -e ARTEMIS_USER=artemis -e ARTEMIS_PASSWORD=artemis
               -p 61813:61613 -p 15772:5672 -p 18261:8161 apache/activemq-artemis:2.42.0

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


# ── ActiveMQ ───────────────────────────────────────────────────────────

class ActiveMQBench(Bench):
    """ActiveMQ Classic: STOMP to produce, Jolokia to check. Destinations are typed (``queue/<name>``,
    ``topic/<name>``). "Unchanged" means: every bench queue still holds exactly what the bench put on it
    and was never dequeued, no consumer is left on a bench destination, and no durable subscription was
    created."""
    kind = 'activemq'
    flavor = 'classic'
    env, default = 'SAJHA_TEST_ACTIVEMQ', 'localhost:61713'
    jolokia_env, jolokia_default = 'SAJHA_TEST_ACTIVEMQ_JOLOKIA', 'http://localhost:18161/api/jolokia'
    user_env, user_default = 'SAJHA_TEST_ACTIVEMQ_USER', 'admin'
    password_env, password_default = 'SAJHA_TEST_ACTIVEMQ_PASSWORD', 'admin'

    def __init__(self):
        self.address = os.environ.get(self.env, self.default)
        self.jolokia = os.environ.get(self.jolokia_env, self.jolokia_default).rstrip('/') + '/'
        self.user = os.environ.get(self.user_env, self.user_default)
        self.password = os.environ.get(self.password_env, self.password_default)
        self.password_ref = f'SAJHA_BENCH_AMQ_PASSWORD_{self.flavor.upper()}'
        os.environ[self.password_ref] = self.password
        self.destinations: List[str] = []
        self.produced: Dict[str, int] = {}

    # -- clients ------------------------------------------------------------
    def stomp(self, text: bool = False):
        import stomp
        host, port = self.address.rsplit(':', 1)
        c = stomp.Connection12([(host, int(port))], auto_decode=False, auto_content_length=not text,
                               reconnect_attempts_max=1)
        c.connect(self.user, self.password, wait=True)
        return c

    def _jolokia(self, body: Dict[str, Any]) -> Any:
        import httpx
        from urllib.parse import urlsplit
        u = urlsplit(self.jolokia)
        r = httpx.post(self.jolokia, json=body, auth=(self.user, self.password), timeout=10,
                       headers={'Origin': f'{u.scheme}://{u.netloc}'})
        data = r.json()
        if data.get('status') != 200:
            if 'InstanceNotFoundException' in str(data.get('error_type') or data.get('error')):
                return {}                     # a pattern that matches nothing (yet)
            raise RuntimeError(data.get('error'))
        return data.get('value')

    def available(self) -> bool:
        try:
            self.stomp().disconnect()
            self._jolokia({'type': 'search', 'mbean': 'java.lang:type=Runtime'})
            return True
        except Exception:
            return False

    # -- destinations -----------------------------------------------------
    def create(self, prefix: str, type: str = 'queue', **kw: Any) -> str:
        name = f'{type}/{self.unique(prefix)}'
        self.destinations.append(name)
        if type == 'queue':
            self.produced[name] = 0
        return name

    def stomp_destination(self, name: str) -> Tuple[str, Dict[str, str]]:
        return '/' + name, {}

    def produce(self, name, value, key=None, headers=None, text=False, **kw):
        """A BytesMessage (content-length set), or with ``text`` a TextMessage."""
        dest, extra = self.stomp_destination(name)
        c = self.stomp(text=text)
        try:
            body = value.decode('utf-8') if text and isinstance(value, bytes) else value
            hdrs = dict(extra)
            hdrs.update({k: (v.decode() if isinstance(v, bytes) else v) for k, v in (headers or [])})
            c.send(dest, body, headers=hdrs)
        finally:
            c.disconnect()
        if name in self.produced:
            self.produced[name] += 1

    def connection(self, cid: str, management: bool = True, **options: Any) -> Dict[str, Any]:
        opts = dict({'servers': [self.address], 'user': self.user}, **options)
        secrets = {'password': f'env:{self.password_ref}'}
        if management:
            opts.update(management_url=self.jolokia, management_user=self.user)
            secrets['management_password'] = f'env:{self.password_ref}'
        return {'id': cid, 'kind': 'activemq', 'options': opts, 'secrets': secrets,
                'allow': {'topics': ['topic/sajha_bench_*', 'queue/sajha_bench_*']}}

    # -- the "broker unchanged" check ---------------------------------------
    def stats(self) -> Dict[str, Dict[str, Any]]:
        """Per bench destination: depth, consumers, dequeued."""
        beans = self._jolokia({'type': 'read', 'mbean': 'org.apache.activemq:type=Broker,brokerName=*,'
                               'destinationType=*,destinationName=sajha_bench_*',
                               'attribute': ['QueueSize', 'ConsumerCount', 'DequeueCount']}) or {}
        out = {}
        for mbean, a in beans.items():
            props = dict(p.split('=', 1) for p in mbean.split(':', 1)[1].split(','))
            out[f'{props["destinationType"].lower()}/{props["destinationName"]}'] = {
                'depth': a.get('QueueSize'), 'consumers': a.get('ConsumerCount'), 'dequeued': a.get('DequeueCount')}
        return out

    def durable_subscriptions(self) -> int:
        v = self._jolokia({'type': 'read', 'mbean': 'org.apache.activemq:type=Broker,brokerName=*',
                           'attribute': ['DurableTopicSubscribers', 'InactiveDurableTopicSubscribers']}) or {}
        return sum(len(a.get('DurableTopicSubscribers') or []) + len(a.get('InactiveDurableTopicSubscribers') or [])
                   for a in v.values())

    def snapshot(self) -> Any:
        return {'stats': self.stats(), 'durable': self.durable_subscriptions()}

    def assert_unchanged(self, before: Any, after: Any) -> None:
        assert after['durable'] == before['durable'], 'a durable subscription was left on the broker'
        for name, st in after['stats'].items():
            if name not in self.destinations:
                continue
            assert not st.get('consumers'), f'a consumer was left on {name}'
            if name in self.produced:
                assert st['depth'] == self.produced[name], f'{name}: depth {st["depth"]}, produced {self.produced[name]}'
                assert not st['dequeued'], f'{name}: a message was dequeued'

    def cleanup(self) -> None:
        for name in self.destinations:
            dtype, _, n = name.partition('/')
            op = 'removeQueue(java.lang.String)' if dtype == 'queue' else 'removeTopic(java.lang.String)'
            try:
                self._jolokia({'type': 'exec', 'mbean': 'org.apache.activemq:type=Broker,brokerName=localhost',
                               'operation': op, 'arguments': [n]})
            except Exception:
                pass


class ArtemisBench(ActiveMQBench):
    """ActiveMQ Artemis: STOMP to produce (the routing type in a header), AMQP for map messages, the
    management API (Jolokia) to check. "Unchanged" adds: no subscription queue is left on a bench topic
    address (a durable subscription would be one)."""
    kind = 'activemq-artemis'
    flavor = 'artemis'
    env, default = 'SAJHA_TEST_ARTEMIS', 'localhost:61813'
    jolokia_env, jolokia_default = 'SAJHA_TEST_ARTEMIS_JOLOKIA', 'http://localhost:18261/console/jolokia'
    user_env, user_default = 'SAJHA_TEST_ARTEMIS_USER', 'artemis'
    password_env, password_default = 'SAJHA_TEST_ARTEMIS_PASSWORD', 'artemis'

    def __init__(self):
        super().__init__()
        self.amqp = os.environ.get('SAJHA_TEST_ARTEMIS_AMQP', 'localhost:15772')

    def stomp_destination(self, name: str) -> Tuple[str, Dict[str, str]]:
        dtype, _, n = name.partition('/')
        return n, {'destination-type': 'ANYCAST' if dtype == 'queue' else 'MULTICAST'}

    def connection(self, cid: str, management: bool = True, **options: Any) -> Dict[str, Any]:
        rec = super().connection(cid, management, **options)
        rec['options'].setdefault('amqp_servers', [self.amqp])
        return rec

    def produce_amqp(self, name: str, body: Any, properties: Optional[Dict[str, Any]] = None) -> None:
        from proton import Message
        from proton.utils import BlockingConnection
        c = BlockingConnection(f'amqp://{self.amqp}', user=self.user, password=self.password, allowed_mechs='PLAIN')
        try:
            s = c.create_sender(name.partition('/')[2])
            s.send(Message(body=body, properties=properties or {}))
        finally:
            c.close()
        if name in self.produced:
            self.produced[name] += 1

    def stats(self) -> Dict[str, Dict[str, Any]]:
        beans = self._jolokia({'type': 'read', 'mbean': 'org.apache.activemq.artemis:broker=*,component=addresses,'
                               'address=*,subcomponent=queues,routing-type=*,queue=*',
                               'attribute': ['MessageCount', 'ConsumerCount', 'MessagesAcknowledged']}) or {}
        out: Dict[str, Dict[str, Any]] = {}
        for mbean, a in beans.items():
            props = {k: v.strip('"') for k, v in (p.split('=', 1) for p in mbean.split(':', 1)[1].split(','))}
            addr = props.get('address', '')
            if not addr.startswith('sajha_bench_'):
                continue
            if props.get('routing-type') == 'anycast':
                out[f'queue/{addr}'] = {'depth': a.get('MessageCount'), 'consumers': a.get('ConsumerCount'),
                                        'dequeued': a.get('MessagesAcknowledged')}
            else:                                   # a subscription queue on a topic address
                t = out.setdefault(f'topic/{addr}', {'subscriptions': 0, 'consumers': 0})
                t['subscriptions'] += 1
                t['consumers'] += int(a.get('ConsumerCount') or 0)
        return out

    def durable_subscriptions(self) -> int:
        return 0      # Artemis: a subscription is a queue on the topic address, checked in assert_unchanged

    def assert_unchanged(self, before: Any, after: Any) -> None:
        super().assert_unchanged(before, after)
        for name, st in after['stats'].items():
            if name in self.destinations and name.startswith('topic/'):
                assert not st.get('subscriptions'), f'a subscription queue was left on {name}'

    def cleanup(self) -> None:
        for name in self.destinations:
            try:
                self._jolokia({'type': 'exec', 'mbean': 'org.apache.activemq.artemis:broker="0.0.0.0"',
                               'operation': 'deleteAddress(java.lang.String,boolean)',
                               'arguments': [name.partition('/')[2], True]})
            except Exception:
                pass


register_bench('activemq', ActiveMQBench)
register_bench('activemq-artemis', ArtemisBench)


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
