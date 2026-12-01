"""
SAJHA MCP Server — the Kafka broker driver.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

The ``kafka`` kind of Data Connectors (docs/architecture/Streaming Tools.md §8 and §16.5), and any
Kafka-compatible platform (Redpanda, Amazon MSK, Confluent Cloud, Azure Event Hubs' Kafka endpoint,
WarpStream) through the authentication profiles below. The client library is ``confluent-kafka``,
imported only here and only when a connection is used.

Reading never changes the broker: partitions are assigned by hand (no consumer-group membership),
the group id is throwaway, auto-commit and offset storing are off, nothing is ever committed, and the
consumer is closed when done. Offsets live in the stream's stored position.
"""

from __future__ import annotations

import fnmatch
import time
import uuid
from typing import Any, Dict, List, Optional

from sajha.streams.brokers import register_broker
from sajha.streams.brokers.base import (BrokerDriver, BrokerError, BrokerReader, Capabilities, Destination, Option,
                                        Profile, RawMessage, ReaderError, Subscription, as_bool, check_options)
from sajha.streams.brokers.decoding import DECODING_OPTIONS, check_decoding

MODULE, PIP = 'confluent_kafka', 'confluent-kafka'
_TIMEOUT = 10.0

PROFILES = (
    Profile('plaintext', 'No authentication, no TLS (a local or private network)',
            {'security_protocol': 'PLAINTEXT'}),
    Profile('tls', 'TLS, no client authentication', {'security_protocol': 'SSL'},
            help='ssl_ca_location names the CA bundle when the broker certificate is not publicly trusted.'),
    Profile('mtls', 'Mutual TLS: a client certificate and key', {'security_protocol': 'SSL'},
            needs=('ssl_certificate_location',), needs_secrets=('ssl_key_pem',),
            help='The key is a secret reference to its PEM (file:/run/secrets/client.key); ssl_key_password when it is encrypted.'),
    Profile('sasl_plain', 'SASL/PLAIN over TLS (Confluent Cloud API keys, Event Hubs, WarpStream)',
            {'security_protocol': 'SASL_SSL', 'sasl_mechanism': 'PLAIN'},
            needs=('sasl_username',), needs_secrets=('sasl_password',)),
    Profile('sasl_scram_256', 'SASL/SCRAM-SHA-256 over TLS (Redpanda, MSK)',
            {'security_protocol': 'SASL_SSL', 'sasl_mechanism': 'SCRAM-SHA-256'},
            needs=('sasl_username',), needs_secrets=('sasl_password',)),
    Profile('sasl_scram_512', 'SASL/SCRAM-SHA-512 over TLS (MSK, Redpanda)',
            {'security_protocol': 'SASL_SSL', 'sasl_mechanism': 'SCRAM-SHA-512'},
            needs=('sasl_username',), needs_secrets=('sasl_password',)),
    Profile('oauthbearer', 'SASL/OAUTHBEARER with OpenID Connect client credentials',
            {'security_protocol': 'SASL_SSL', 'sasl_mechanism': 'OAUTHBEARER'},
            needs=('oauth_token_endpoint_url', 'oauth_client_id'), needs_secrets=('oauth_client_secret',)),
    Profile('msk_iam', 'Amazon MSK IAM (SASL/OAUTHBEARER signed with the AWS credentials of the process)',
            {'security_protocol': 'SASL_SSL', 'sasl_mechanism': 'OAUTHBEARER'}, needs=('aws_region',),
            package='aws-msk-iam-sasl-signer-python',
            help='AWS credentials come from the environment, as for any AWS SDK (role, profile or variables).'),
)

OPTIONS = (
    Option('bootstrap_servers', required=True, help='host:port, ... of the brokers', label='Bootstrap servers'),
    Option('client_id', default='sajha-streams', help='The client id the broker sees.'),
    Option('auth_profile', 'choice', choices=tuple(p.name for p in PROFILES), group='auth',
           help='Sets security_protocol and sasl_mechanism and says which options and secrets are needed.'),
    Option('security_protocol', 'choice', choices=('PLAINTEXT', 'SSL', 'SASL_PLAINTEXT', 'SASL_SSL'), group='auth'),
    Option('sasl_mechanism', 'choice', choices=('PLAIN', 'SCRAM-SHA-256', 'SCRAM-SHA-512', 'OAUTHBEARER', 'GSSAPI'),
           group='auth'),
    Option('sasl_username', group='auth', label='SASL user'),
    Option('sasl_password', secret=True, group='auth', label='SASL password'),
    Option('oauth_token_endpoint_url', group='auth', help='The OpenID Connect token endpoint.'),
    Option('oauth_client_id', group='auth'),
    Option('oauth_client_secret', secret=True, group='auth'),
    Option('oauth_scope', group='auth'),
    Option('oauth_extensions', group='auth', help='key=value,... SASL extensions (Confluent Cloud: logicalCluster, identityPoolId).'),
    Option('aws_region', group='auth', help='The MSK cluster\'s AWS region (msk_iam profile).'),
    Option('ssl_ca_location', 'path', group='tls', help='CA bundle (PEM) to verify the brokers.'),
    Option('ssl_certificate_location', 'path', group='tls', help='Client certificate (PEM), for mutual TLS.'),
    Option('ssl_key_pem', secret=True, group='tls', help='The client key (PEM), as a reference.'),
    Option('ssl_key_password', secret=True, group='tls'),
    Option('ssl_endpoint_identification', 'choice', default='https', choices=('https', 'none'), group='tls',
           help='Check the broker certificate\'s host name (https, the default) or not.'),
    Option('schema_registry_url', group='registry', help='A Confluent-compatible Schema Registry.'),
    Option('schema_registry_user', group='registry'),
    Option('schema_registry_password', secret=True, group='registry'),
    *DECODING_OPTIONS,
    Option('read_committed', 'boolean', default=True, group='reading',
           help='Hide messages of aborted transactions (isolation.level read_committed, the client default); false shows them.'),
    Option('headers', 'boolean', default=True, group='reading', help='Put message headers on events.'),
    Option('tombstones', 'boolean', default=True, group='reading',
           help='A message with no value removes its key from the state view (a compacted topic reads as a table).'),
    Option('start', group='reading',
           help='Where a stream with no stored position starts: now, earliest, last:N, seconds:S or time:T. '
                'Empty: the last messages for a peek topic, earliest for a materialized one.'),
)


def _driver():
    try:
        import confluent_kafka
        import confluent_kafka.admin  # noqa: F401  (AdminClient)
        return confluent_kafka
    except ImportError:
        from sajha.connectors.drivers import DriverMissing
        raise DriverMissing(f'kafka connections need the {PIP} package (pip install "{PIP}>=2.4")')


def _secret(conn: Any, name: str) -> str:
    ref = conn.secrets.get(name)
    if not ref:
        return ''
    from sajha.federation.security import secrets
    value = secrets().resolve(ref) or ''
    if not value:
        raise BrokerError(f'{conn.id}: secrets.{name}: the reference resolves to nothing')
    return value


def _profile(conn: Any) -> Optional[Profile]:
    name = conn.options.get('auth_profile')
    return next((p for p in PROFILES if p.name == name), None) if name else None


def client_config(conn: Any, consumer: bool = True) -> Dict[str, Any]:
    """The librdkafka configuration of a connection (and, for a consumer, the never-committing settings)."""
    o = dict(conn.options)
    prof = _profile(conn)
    if prof is not None:
        o.update(prof.sets)
    cfg: Dict[str, Any] = {'bootstrap.servers': str(o['bootstrap_servers']),
                           'client.id': str(o.get('client_id') or 'sajha-streams'),
                           'socket.timeout.ms': int(conn.timeout_seconds * 1000) if conn.timeout_seconds else 10000}
    if o.get('security_protocol'):
        cfg['security.protocol'] = str(o['security_protocol'])
    if o.get('sasl_mechanism'):
        cfg['sasl.mechanism'] = str(o['sasl_mechanism'])
    if o.get('sasl_username'):
        cfg['sasl.username'] = str(o['sasl_username'])
    if conn.secrets.get('sasl_password'):
        cfg['sasl.password'] = _secret(conn, 'sasl_password')
    # TLS
    if o.get('ssl_ca_location'):
        cfg['ssl.ca.location'] = str(o['ssl_ca_location'])
    if o.get('ssl_certificate_location'):
        cfg['ssl.certificate.location'] = str(o['ssl_certificate_location'])
    if conn.secrets.get('ssl_key_pem'):
        cfg['ssl.key.pem'] = _secret(conn, 'ssl_key_pem')
    if conn.secrets.get('ssl_key_password'):
        cfg['ssl.key.password'] = _secret(conn, 'ssl_key_password')
    if o.get('ssl_endpoint_identification'):
        cfg['ssl.endpoint.identification.algorithm'] = str(o['ssl_endpoint_identification'])
    # OAUTHBEARER: OpenID Connect client credentials, or MSK IAM signed tokens
    if prof is not None and prof.name == 'msk_iam':
        cfg['oauth_cb'] = _msk_iam_token_cb(str(o.get('aws_region') or ''))
    elif str(o.get('sasl_mechanism') or '') == 'OAUTHBEARER' and o.get('oauth_token_endpoint_url'):
        cfg.update({'sasl.oauthbearer.method': 'oidc',
                    'sasl.oauthbearer.token.endpoint.url': str(o['oauth_token_endpoint_url']),
                    'sasl.oauthbearer.client.id': str(o.get('oauth_client_id') or '')})
        if conn.secrets.get('oauth_client_secret'):
            cfg['sasl.oauthbearer.client.secret'] = _secret(conn, 'oauth_client_secret')
        if o.get('oauth_scope'):
            cfg['sasl.oauthbearer.scope'] = str(o['oauth_scope'])
        if o.get('oauth_extensions'):
            cfg['sasl.oauthbearer.extensions'] = str(o['oauth_extensions'])
    if consumer:
        cfg.update({'group.id': f'sajha-peek-{uuid.uuid4().hex[:12]}',   # throwaway; never committed
                    'enable.auto.commit': False, 'enable.auto.offset.store': False,
                    'auto.offset.reset': 'latest', 'enable.partition.eof': False})
        if not as_bool(KafkaDriver.option(conn, 'read_committed')):
            cfg['isolation.level'] = 'read_uncommitted'
    return cfg


def _msk_iam_token_cb(region: str):
    """An ``oauth_cb`` that signs MSK IAM tokens (``aws-msk-iam-sasl-signer-python``, imported here only)."""
    try:
        from aws_msk_iam_sasl_signer import MSKAuthTokenProvider
    except ImportError:
        from sajha.connectors.drivers import DriverMissing
        raise DriverMissing('the msk_iam profile needs the aws-msk-iam-sasl-signer-python package '
                            '(pip install aws-msk-iam-sasl-signer-python)')

    def cb(_config: Any):
        token, expiry_ms = MSKAuthTokenProvider.generate_auth_token(region)
        return token, expiry_ms / 1000.0
    return cb


def _metadata(conn: Any, topic: Optional[str] = None):
    ck = _driver()
    admin = ck.admin.AdminClient(client_config(conn, consumer=False))
    try:
        return admin.list_topics(topic=topic, timeout=conn.timeout_seconds or _TIMEOUT)
    except ck.KafkaException as e:
        raise BrokerError(f'the broker at {conn.options.get("bootstrap_servers")} did not answer: {e} '
                          f'(check bootstrap_servers, the network path and the auth profile)')


class KafkaDriver(BrokerDriver):
    kind = 'kafka'
    title = 'Apache Kafka'
    PACKAGE = (MODULE, PIP)
    OPTIONS = OPTIONS
    PROFILES = PROFILES
    CAPABILITIES = Capabilities(replay=True, start_at_time=True, resume=True, server_side_filter=False, keys=True,
                                headers=True, lag=True, partitions=True, tombstones=True,
                                destination_types=('topic',))
    SHARED_FIELDS = {'servers': 'bootstrap_servers', 'servers_label': 'Bootstrap servers', 'user': 'sasl_username',
                     'user_label': 'SASL user', 'password': 'sasl_password', 'example': 'broker1:9092,broker2:9092'}

    @classmethod
    def validate(cls, options: Dict[str, Any], secrets: Dict[str, Any]) -> List[str]:
        out = check_options(options, secrets, cls.OPTIONS, cls.PROFILES)
        if options.get('start'):
            from sajha.streams.brokers.base import parse_start
            try:
                parse_start(options['start'])
            except ValueError as e:
                out.append(f'options.start: {e}')
        return out + check_decoding(options)

    # -- operations -------------------------------------------------------

    def test(self, conn: Any) -> Dict[str, Any]:
        t0 = time.perf_counter()
        md = _metadata(conn)
        allowed = [n for n in md.topics if conn.topic_allowed(n)]
        return {'success': True, 'connection': conn.id, 'kind': conn.kind, 'brokers': len(md.brokers or {}),
                'topics': len(allowed), 'ms': int((time.perf_counter() - t0) * 1000)}

    def list_destinations(self, conn: Any, pattern: Optional[str] = None) -> List[Dict[str, Any]]:
        md = _metadata(conn)
        out = []
        for name, t in sorted(md.topics.items()):
            if not conn.topic_allowed(name):
                continue
            if pattern and not fnmatch.fnmatchcase(name.lower(), str(pattern).lower()):
                continue
            out.append({'topic': name, 'partitions': len(t.partitions or {})})
        return out

    def describe_destination(self, conn: Any, dest: Destination) -> Dict[str, Any]:
        """Partitions with their low and high offsets and message counts."""
        ck = _driver()
        topic = dest.name
        md = _metadata(conn, topic)
        t = md.topics.get(topic)
        if t is None or t.error is not None:
            raise BrokerError(f'topic {topic} does not exist on the broker')
        consumer = ck.Consumer(client_config(conn))
        parts = []
        try:
            for p in sorted(t.partitions):
                lo, hi = consumer.get_watermark_offsets(ck.TopicPartition(topic, p), timeout=_TIMEOUT, cached=False)
                parts.append({'partition': p, 'low': lo, 'high': hi, 'messages': max(0, hi - lo)})
        finally:
            consumer.close()
        return {'partitions': parts, 'messages': sum(p['messages'] for p in parts)}

    def open(self, conn: Any, subscription: Subscription) -> BrokerReader:
        return KafkaReader(conn, subscription)


class KafkaReader(BrokerReader):
    """One topic, partitions assigned by hand from a stored position or the subscription's start."""

    LAG_EVERY_SECONDS = 10.0

    def __init__(self, conn: Any, subscription: Subscription):
        super().__init__(subscription)
        self.conn = conn
        self.topic = subscription.destination.name
        self.offsets: Dict[str, int] = {str(k): int(v) for k, v in
                                        ((subscription.position or {}).get('offsets') or {}).items()}
        self._c = None
        self._lag_at = 0.0
        self._partitions: List[int] = []

    def _open(self) -> None:
        ck = _driver()
        topic = self.topic
        consumer = ck.Consumer(client_config(self.conn))
        try:
            md = consumer.list_topics(topic=topic, timeout=10)
            t = md.topics.get(topic)
            if t is None or t.error is not None:
                raise ReaderError(f'topic {topic} does not exist on the broker')
            start = self.subscription.start
            parts = sorted(t.partitions)
            if self.subscription.partitions is not None:
                parts = [p for p in parts if p in self.subscription.partitions]
            times: Dict[int, int] = {}
            missing = [p for p in parts if str(p) not in self.offsets]
            if start.kind == 'time' and missing:
                found = consumer.offsets_for_times([ck.TopicPartition(topic, p, int(start.at * 1000)) for p in missing],
                                                   timeout=10)
                times = {tp.partition: tp.offset for tp in found}
            assign = []
            for p in parts:
                if str(p) in self.offsets:
                    off = self.offsets[str(p)]
                else:
                    lo, hi = consumer.get_watermark_offsets(ck.TopicPartition(topic, p), timeout=10, cached=False)
                    if start.kind == 'earliest':
                        off = lo
                    elif start.kind == 'now':
                        off = hi
                    elif start.kind == 'time':
                        off = times.get(p, -1)
                        off = hi if off is None or off < 0 else max(lo, off)   # none at or after T: the head
                    else:                                                     # last:N, the tail then the head
                        off = max(lo, hi - start.n)
                    self.offsets[str(p)] = off
                assign.append(ck.TopicPartition(topic, p, off))
            consumer.assign(assign)
        except Exception:
            consumer.close()
            raise
        self._c, self._partitions = consumer, parts

    def _poll(self, max_messages: int, timeout: float) -> List[RawMessage]:
        consumer = self._c
        msgs = consumer.consume(num_messages=max(1, int(max_messages)), timeout=timeout)
        out: List[RawMessage] = []
        for m in msgs or []:
            if m.error():
                if 'PARTITION_EOF' in str(m.error()):
                    continue
                raise ReaderError(str(m.error()), out)
            ts_type, ts = m.timestamp()
            headers = list(m.headers() or [])
            ct = next((v.decode('utf-8', 'replace') for k, v in headers if k.lower() == 'content-type' and v), '')
            out.append(RawMessage(destination=self.topic, value=m.value(), key=m.key(), partition=m.partition(),
                                  offset=m.offset(), timestamp=ts / 1000.0 if ts and ts > 0 else None,
                                  headers=headers, content_type=ct))
            self.offsets[str(m.partition())] = m.offset() + 1
        self._refresh_lag()
        return out

    def _refresh_lag(self) -> None:
        now = time.time()
        if now - self._lag_at < self.LAG_EVERY_SECONDS or self._c is None:
            return
        self._lag_at = now
        try:
            ck = _driver()
            lag = {}
            for p in self._partitions:
                _, hi = self._c.get_watermark_offsets(ck.TopicPartition(self.topic, p), timeout=2, cached=False)
                lag[str(p)] = max(0, hi - self.offsets.get(str(p), hi))
            self.lag = lag
        except Exception:
            pass

    def position(self) -> Dict[str, Any]:
        return {'offsets': dict(self.offsets)}

    def seek(self, position: Dict[str, Any]) -> None:
        ck = _driver()
        for p, off in ((position or {}).get('offsets') or {}).items():
            self.offsets[str(p)] = int(off)
            if self._c is not None:
                self._c.seek(ck.TopicPartition(self.topic, int(p), int(off)))

    def _close(self) -> None:
        c, self._c = self._c, None
        if c is not None:
            try:
                c.close()                     # nothing is committed: enable.auto.commit is off
            except Exception:
                pass


register_broker('kafka', KafkaDriver)
