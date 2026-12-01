"""
Database state store (``state.backend: database``, and the durable task store).
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Uses SAJHA's SQLAlchemy engine (``db.*``: SQLite or PostgreSQL) unless
``state.database.url`` names another database.  Two tables, defined in
``db/scripts/<dialect>/schema.sql`` (created on first use on SQLite only; on
PostgreSQL a missing table is an error, never created here):

    sajha_state         k (PK), v (JSON text), ver (optimistic version), expires_at
    sajha_state_events  id (autoincrement), channel, payload, created_at

and two for the ordered logs (stream event logs, docs/architecture/Streaming Tools.md §4):

    sajha_state_logs        k (PK), last_seq (the counter), expires_at, max_age, next_trim_at
    sajha_state_log_events  k + seq (PK), at, v (JSON text)

Atomic updates are optimistic: read (v, ver), compute, ``UPDATE ... WHERE
ver = :ver``; a lost race retries.  This is portable across SQLite (one host,
several processes) and PostgreSQL (several hosts) without table locks.

Pub/sub is a polled event table: ``publish`` inserts a row; one thread per
process reads rows newer than the last one it saw every
``state.database.poll_interval_ms`` and dispatches them; rows older than a
minute are deleted.  Latency is therefore one poll interval - fine for
list-changed notifications and task cancels, not a message bus.

Ordered logs: an append is one short transaction whose first statement moves the log's counter
row (``UPDATE sajha_state_logs SET last_seq = last_seq + n``), so the row lock serialises the
appenders of one log on PostgreSQL and SQLite's write lock does the same on SQLite; it then
inserts the events and trims by length (exact) and by age.  An expired log is reset by the next
append (its counter starts again at 1, as on memory and redis).  A janitor, run with the expiry
sweep, deletes expired logs and trims idle logs by age, a bounded number of logs per pass.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from sqlalchemy import (BigInteger, Column, Float, Integer, MetaData, PrimaryKeyConstraint, String, Table, Text,
                        and_, delete, func, insert, or_, select, update)
from sqlalchemy.exc import IntegrityError, OperationalError

from sajha.core.state.base import MessageHandler, StateStore, dumps, loads

logger = logging.getLogger(__name__)

_meta = MetaData()
STATE_TABLE = Table(
    "sajha_state", _meta,
    Column("k", String(512), primary_key=True),
    Column("v", Text, nullable=False),
    Column("ver", Integer, nullable=False, default=0),
    Column("expires_at", Float, nullable=True, index=True),
)
EVENTS_TABLE = Table(
    "sajha_state_events", _meta,
    Column("id", BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True),
    Column("channel", String(200), nullable=False),
    Column("payload", Text, nullable=False),
    Column("created_at", Float, nullable=False),
)
# -- ordered logs (stream event logs; docs/architecture/Streaming Tools.md §4) ----------
LOGS_TABLE = Table(
    "sajha_state_logs", _meta,
    Column("k", String(512), primary_key=True),
    Column("last_seq", BigInteger, nullable=False),            # last sequence number assigned
    Column("expires_at", Float, nullable=True, index=True),    # the whole log, with its counter
    Column("max_age", Float, nullable=True),                   # from the last append, for the janitor
    Column("next_trim_at", Float, nullable=True, index=True),  # when the janitor may next trim by age
)
LOG_EVENTS_TABLE = Table(
    "sajha_state_log_events", _meta,
    Column("k", String(512), nullable=False),
    Column("seq", BigInteger, nullable=False),
    Column("at", Float, nullable=False),
    Column("v", Text, nullable=False),
    PrimaryKeyConstraint("k", "seq"),
)
_LOG_TABLES = (LOGS_TABLE, LOG_EVENTS_TABLE)

class StateSchemaMissing(RuntimeError):
    """The state tables are missing on a database SAJHA must not change (run schema.sql there)."""


def _own_pool_on_sajha_db():
    """An engine on SAJHA's own database with a small pool of its own (``state.database.pool_size``,
    default 3, plus as many overflow connections at most 2): state-store calls made on the event loop
    (session lookups, rate-limit counters) then never wait behind request threads for a connection of
    the request pool. SAJHA's engine itself when its database is in memory (a second engine would be
    a second, empty database). docs/architecture/Scaling and State.md §7."""
    from types import SimpleNamespace
    from sajha.db import engine as eng
    main = eng.get_engine()
    url = main.url.render_as_string(hide_password=False)
    if main.dialect.name == "sqlite" and eng._is_memory_sqlite(url):
        return main
    try:
        from sajha.core.config import _int, get_settings
        s = get_settings()
        size = max(1, _int("state.database.pool_size", 3))
        shim = SimpleNamespace(**{k: getattr(s, k) for k in dir(s) if k.startswith("db_")})
        shim.db_pool_size, shim.db_pool_max_overflow = size, 2
        shim.database_url = url
        return eng.create_db_engine(shim, url=url)
    except Exception as e:
        logger.warning(f"state store: own pool not created ({e}); using SAJHA's pool")
        return main


def ensure_tables(engine) -> None:
    """SQLite (development): create the two tables if missing.  Any other database: no DDL; the
    tables come from db/scripts/<dialect>/schema.sql, and their absence is a clear error."""
    if engine.dialect.name == "sqlite":
        _meta.create_all(engine, checkfirst=True)
        return
    from sqlalchemy import inspect
    insp = inspect(engine)
    # the log tables are checked on their own (log_tables_missing): without them the store
    # still works and only the streaming subsystem stays off, saying why
    missing = [t.name for t in (STATE_TABLE, EVENTS_TABLE) if not insp.has_table(t.name)]
    if missing:
        from sajha.db.schema import apply_command
        raise StateSchemaMissing(
            f"state.backend database: table(s) {', '.join(missing)} missing in "
            f"{engine.url.render_as_string(hide_password=True)}. SAJHA does not create tables on "
            f"{engine.dialect.name}; create them from the schema file:  {apply_command(engine)}  "
            f"(see docs/getting-started/Database Setup.md)")


def log_tables_missing(engine) -> list:
    """Names of the ordered-log tables missing in ``engine``'s database (always [] on SQLite,
    where :func:`ensure_tables` creates them)."""
    if engine.dialect.name == "sqlite":
        return []
    from sqlalchemy import inspect
    insp = inspect(engine)
    return [t.name for t in _LOG_TABLES if not insp.has_table(t.name)]


_EVENT_RETENTION_SECONDS = 60
_RETRIES = 200
#: the expiry sweep (keys and logs) runs at most this often per process
_SWEEP_SECONDS = 30
#: the log janitor handles at most this many logs per kind of work per pass (bounded work)
_LOG_SWEEP_BATCH = 100


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class DatabaseStateStore(StateStore):
    backend = "database"
    shared = True

    def __init__(self, engine=None, prefix: str = "sajha:", poll_interval: float = 0.5, url: str = ""):
        super().__init__(prefix)
        self._engine = engine
        self._url = url
        self._owns_engine = False
        self.poll_interval = max(0.05, poll_interval)
        self._ready = False
        self._init_lock = threading.Lock()
        self._handlers: Dict[str, List[MessageHandler]] = {}
        self._hlock = threading.Lock()
        self._poller: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._last_sweep = 0.0
        self._log_ok: Optional[bool] = None
        self._log_reason = ""

    # -- engine ------------------------------------------------------------

    @property
    def engine(self):
        if self._engine is None:
            if self._url:
                from sqlalchemy import create_engine
                kwargs = {"connect_args": {"check_same_thread": False}} if self._url.startswith("sqlite") else \
                    {"pool_pre_ping": True}
                self._engine = create_engine(self._url, **kwargs)
            else:
                self._engine = _own_pool_on_sajha_db()
                from sajha.db import engine as eng
                self._owns_engine = self._engine is not eng._engine
        if not self._ready:
            with self._init_lock:
                if not self._ready:
                    ensure_tables(self._engine)
                    self._ready = True
        return self._engine

    def dispose(self) -> None:
        """Close this store's own pool (only one it made; SAJHA's engine is never disposed here)."""
        if self._engine is not None and self._owns_engine:
            try:
                self._engine.dispose()
            except Exception:
                pass

    def _sweep(self) -> None:
        now = time.time()
        if now - self._last_sweep < _SWEEP_SECONDS:
            return
        self._last_sweep = now
        try:
            with self.engine.begin() as c:
                c.execute(delete(STATE_TABLE).where(and_(STATE_TABLE.c.expires_at.is_not(None),
                                                         STATE_TABLE.c.expires_at <= now)))
        except Exception as e:
            logger.debug(f"state sweep skipped: {e}")
        if self._log_ok:
            try:
                self.log_sweep(now)
            except Exception as e:
                logger.debug(f"state log sweep skipped: {e}")

    @staticmethod
    def _exp(ttl: Optional[float]) -> Optional[float]:
        return time.time() + ttl if ttl is not None else None

    def _row(self, conn, full: str):
        row = conn.execute(select(STATE_TABLE.c.v, STATE_TABLE.c.ver, STATE_TABLE.c.expires_at)
                           .where(STATE_TABLE.c.k == full)).first()
        if row is not None and row.expires_at is not None and row.expires_at <= time.time():
            return row, True
        return row, False

    # -- key/value -----------------------------------------------------------

    def get(self, key: str) -> Any:
        with self.engine.connect() as c:
            row, expired = self._row(c, self.k(key))
        return None if row is None or expired else loads(row.v)

    def set(self, key: str, value: Any, ttl: Optional[float] = None) -> None:
        self.update(key, lambda _cur: value, ttl=ttl if ttl is not None else -1)

    def add(self, key: str, value: Any, ttl: Optional[float] = None) -> bool:
        stored = []

        def fn(cur):
            if cur is not None:
                stored.clear()
                return cur
            stored.append(True)
            return value
        self.update(key, fn, ttl=None, _ttl_if_created=ttl)
        return bool(stored)

    def pop(self, key: str) -> Any:
        box = []

        def fn(cur):
            box[:] = [cur]
            return None
        self.update(key, fn)
        return box[0] if box else None

    def delete(self, key: str) -> bool:
        with self.engine.begin() as c:
            row, expired = self._row(c, self.k(key))
            res = c.execute(delete(STATE_TABLE).where(STATE_TABLE.c.k == self.k(key)))
        return bool(res.rowcount) and not expired

    def update(self, key: str, fn: Callable[[Any], Any], ttl: Optional[float] = None,
               _ttl_if_created: Optional[float] = None) -> Any:
        """``ttl=-1`` (internal) means "no expiry" for set()."""
        full = self.k(key)
        self._sweep()
        for attempt in range(_RETRIES):
            with self.engine.begin() as c:
                row, expired = self._row(c, full)
                current = None if row is None or expired else loads(row.v)
                new = fn(current)
                if ttl == -1:
                    expires = None
                elif ttl is not None:
                    expires = self._exp(ttl)
                elif current is None:
                    expires = self._exp(_ttl_if_created)
                else:
                    expires = row.expires_at
                if row is None:
                    if new is None:
                        return None
                    created = True
                else:
                    created = False
                    if new is None:
                        res = c.execute(delete(STATE_TABLE).where(and_(STATE_TABLE.c.k == full,
                                                                       STATE_TABLE.c.ver == row.ver)))
                    else:
                        res = c.execute(update(STATE_TABLE)
                                        .where(and_(STATE_TABLE.c.k == full, STATE_TABLE.c.ver == row.ver))
                                        .values(v=dumps(new), ver=row.ver + 1, expires_at=expires))
                    if res.rowcount == 1:
                        return loads(dumps(new)) if new is not None else None
            if created:
                try:
                    with self.engine.begin() as c:
                        c.execute(insert(STATE_TABLE).values(k=full, v=dumps(new), ver=1, expires_at=expires))
                    return loads(dumps(new))
                except IntegrityError:
                    pass                               # someone inserted first: retry
            time.sleep(min(0.001 * (attempt + 1), 0.02))
        raise RuntimeError(f"state update of {key!r} kept conflicting; gave up")

    def incr(self, key: str, amount: float = 1, ttl: Optional[float] = None) -> float:
        return self.update(key, lambda cur: (cur or 0) + amount, _ttl_if_created=ttl)

    def scan(self, prefix: str) -> Iterator[Tuple[str, Any]]:
        full = _escape_like(self.k(prefix)) + "%"
        now = time.time()
        with self.engine.connect() as c:
            rows = c.execute(select(STATE_TABLE.c.k, STATE_TABLE.c.v)
                             .where(and_(STATE_TABLE.c.k.like(full, escape="\\"),
                                         or_(STATE_TABLE.c.expires_at.is_(None),
                                             STATE_TABLE.c.expires_at > now)))).all()
        cut = len(self.prefix)
        for k, v in rows:
            yield k[cut:], loads(v)

    def delete_prefix(self, prefix: str) -> int:
        full = _escape_like(self.k(prefix)) + "%"
        logs = self.supports_log
        with self.engine.begin() as c:
            n = c.execute(delete(STATE_TABLE).where(STATE_TABLE.c.k.like(full, escape="\\"))).rowcount or 0
            if logs:                                   # the logs under the prefix too, as on memory
                n += c.execute(delete(LOGS_TABLE).where(LOGS_TABLE.c.k.like(full, escape="\\"))).rowcount or 0
                c.execute(delete(LOG_EVENTS_TABLE).where(LOG_EVENTS_TABLE.c.k.like(full, escape="\\")))
            return n

    def count(self, prefix: str) -> Optional[int]:
        full = _escape_like(self.k(prefix)) + "%"
        now = time.time()
        with self.engine.connect() as c:
            return int(c.execute(select(func.count()).select_from(STATE_TABLE)
                                 .where(and_(STATE_TABLE.c.k.like(full, escape="\\"),
                                             or_(STATE_TABLE.c.expires_at.is_(None),
                                                 STATE_TABLE.c.expires_at > now)))).scalar() or 0)

    # -- windows (a JSON list of timestamps under the key) --------------------

    def window_add(self, key: str, window: float, limit: Optional[int] = None) -> Tuple[bool, int]:
        out = [False, 0]

        def fn(cur):
            now = time.time()
            hits = [t for t in (cur or []) if t > now - window]
            if limit is not None and len(hits) >= limit:
                out[:] = [False, len(hits)]
                return hits or None
            hits.append(now)
            out[:] = [True, len(hits)]
            return hits
        self.update(key, fn, ttl=window)
        return out[0], out[1]

    def window_count(self, key: str, window: float) -> int:
        now = time.time()
        return len([t for t in (self.get(key) or []) if t > now - window])

    # -- ordered logs ----------------------------------------------------------

    @property
    def supports_log(self) -> bool:  # type: ignore[override]
        """True once the log tables are known to exist (always on SQLite; on PostgreSQL when the
        operator applied a schema file that has them). Checked once per store."""
        if self._log_ok is None:
            try:
                miss = log_tables_missing(self.engine)
            except Exception as e:
                self._log_reason = f"the state database is not available: {e}"
                return False                       # not cached: the next call checks again
            self._log_ok = not miss
            if miss:
                from sajha.db.schema import apply_command
                self._log_reason = (
                    f"the state database has no stream event log table ({', '.join(miss)} missing); SAJHA "
                    f"does not create tables on {self.engine.dialect.name}: apply the schema file "
                    f"({apply_command(self.engine)}; docs/getting-started/Database Setup.md)")
        return bool(self._log_ok)

    @property
    def log_unavailable_reason(self) -> str:
        """Why :attr:`supports_log` is False ('' when it is True)."""
        return "" if self.supports_log else self._log_reason

    def _write_retrying(self, fn: Callable[[Any], Any], what: str) -> Any:
        """Run ``fn(conn)`` in one short transaction; retry on a lost insert race (IntegrityError)
        and on a busy SQLite database or a PostgreSQL deadlock. Each attempt takes a connection and
        returns it at once."""
        for attempt in range(_RETRIES):
            try:
                with self.engine.begin() as c:
                    return fn(c)
            except IntegrityError:
                pass                                   # another worker created the log first: retry
            except OperationalError as e:
                text = str(e).lower()
                if not any(w in text for w in ("locked", "busy", "deadlock")):
                    raise
            time.sleep(min(0.001 * (attempt + 1), 0.02))
        raise RuntimeError(f"state log {what} kept conflicting; gave up")

    @staticmethod
    def _live_log(full: str, now: float):
        L = LOGS_TABLE.c
        return and_(L.k == full, or_(L.expires_at.is_(None), L.expires_at > now))

    def _log_alloc(self, c, full: str, n: int, now: float, expires: Optional[float],
                   max_age: Optional[float]) -> int:
        """Move the counter of log ``full`` by ``n`` inside transaction ``c``; the new last sequence
        number. The first statement writes the counter row, so concurrent appenders of one log wait
        for each other here (row lock on PostgreSQL, the write lock on SQLite) until commit."""
        L = LOGS_TABLE.c
        trim_at = (now + max_age) if max_age is not None else None
        res = c.execute(update(LOGS_TABLE).where(self._live_log(full, now)).values(
            last_seq=L.last_seq + n, expires_at=expires, max_age=max_age,
            next_trim_at=func.coalesce(L.next_trim_at, trim_at) if trim_at is not None else None))
        if res.rowcount != 1:
            # expired (reset: the counter starts again at 1, as on memory and redis) or missing (create)
            res = c.execute(update(LOGS_TABLE)
                            .where(and_(L.k == full, L.expires_at.is_not(None), L.expires_at <= now))
                            .values(last_seq=n, expires_at=expires, max_age=max_age, next_trim_at=trim_at))
            if res.rowcount != 1:
                c.execute(insert(LOGS_TABLE).values(k=full, last_seq=n, expires_at=expires, max_age=max_age,
                                                    next_trim_at=trim_at))   # IntegrityError: retried
            c.execute(delete(LOG_EVENTS_TABLE).where(LOG_EVENTS_TABLE.c.k == full))   # the old log's events
        return int(c.execute(select(L.last_seq).where(L.k == full)).scalar_one())

    def _log_write(self, key: str, raws: list, max_len: int, max_age: Optional[float],
                   ttl: Optional[float]) -> list:
        if not raws:
            return []
        full = self.k(key)
        limit = max(1, int(max_len))
        E = LOG_EVENTS_TABLE.c

        def fn(c):
            now = time.time()
            n = len(raws)
            last = self._log_alloc(c, full, n, now, self._exp(ttl), max_age)
            first = last - n + 1
            keep_from = max(first, last - limit + 1)       # events trimmed at once are never written
            c.execute(insert(LOG_EVENTS_TABLE), [{"k": full, "seq": s, "at": now, "v": raws[s - first]}
                                                 for s in range(keep_from, last + 1)])
            if last > limit:
                c.execute(delete(LOG_EVENTS_TABLE).where(and_(E.k == full, E.seq <= last - limit)))
            if max_age is not None:
                c.execute(delete(LOG_EVENTS_TABLE).where(and_(E.k == full, E.at < now - max_age)))
            return list(range(first, last + 1))
        seqs = self._write_retrying(fn, "append")
        self._log_ok = True                            # the tables are there: the sweep may tend them
        self._sweep()
        return seqs

    def log_append(self, key: str, event: Any, max_len: int, max_age: Optional[float] = None,
                   ttl: Optional[float] = None) -> int:
        return self._log_write(key, [dumps(event)], max_len, max_age, ttl)[0]

    def log_append_many(self, key: str, events: list, max_len: int, max_age: Optional[float] = None,
                        ttl: Optional[float] = None) -> list:
        """All the events in one transaction (one counter move, one multi-row insert)."""
        return self._log_write(key, [dumps(e) for e in events], max_len, max_age, ttl)

    def log_read(self, key: str, after_seq: int, limit: int, max_age: Optional[float] = None) -> list:
        if limit <= 0:
            return []
        full = self.k(key)
        now = time.time()
        E = LOG_EVENTS_TABLE.c
        q = (select(E.seq, E.at, E.v)
             .select_from(LOG_EVENTS_TABLE.join(LOGS_TABLE, LOGS_TABLE.c.k == E.k))
             .where(and_(self._live_log(full, now), E.k == full, E.seq > int(after_seq))))
        if max_age is not None:
            q = q.where(E.at >= now - max_age)
        with self.engine.connect() as c:
            rows = c.execute(q.order_by(E.seq).limit(int(limit))).all()
        return [(int(seq), float(at), loads(v)) for seq, at, v in rows]

    def log_bounds(self, key: str) -> Tuple[Optional[int], int]:
        full = self.k(key)
        E = LOG_EVENTS_TABLE.c
        first = select(func.min(E.seq)).where(E.k == full).scalar_subquery()
        with self.engine.connect() as c:
            row = c.execute(select(LOGS_TABLE.c.last_seq, first).where(self._live_log(full, time.time()))).first()
        if row is None:
            return None, 0
        return (int(row[1]) if row[1] is not None else None), int(row[0])

    def log_delete(self, key: str) -> bool:
        full = self.k(key)

        def fn(c):
            res = c.execute(delete(LOGS_TABLE).where(LOGS_TABLE.c.k == full).returning(LOGS_TABLE.c.expires_at))
            gone = res.all()
            c.execute(delete(LOG_EVENTS_TABLE).where(LOG_EVENTS_TABLE.c.k == full))
            return bool(gone) and (gone[0][0] is None or gone[0][0] > time.time())
        return self._write_retrying(fn, "delete")

    def log_sweep(self, now: Optional[float] = None, batch: int = _LOG_SWEEP_BATCH) -> Dict[str, int]:
        """The log janitor: delete up to ``batch`` expired logs (counter and events), and trim by age
        up to ``batch`` logs whose oldest event has aged out with no append since to trim it. Each
        log is its own short transaction that re-checks its condition under the counter row's lock,
        so a concurrent append always wins. Runs with the expiry sweep (at most every 30 seconds per
        process, from appends and key/value writes). Returns what it did."""
        now = time.time() if now is None else now
        L, E = LOGS_TABLE.c, LOG_EVENTS_TABLE.c
        with self.engine.connect() as c:
            expired = [r[0] for r in c.execute(
                select(L.k).where(and_(L.expires_at.is_not(None), L.expires_at <= now)).limit(batch)).all()]
            due = [r[0] for r in c.execute(
                select(L.k).where(and_(L.next_trim_at.is_not(None), L.next_trim_at <= now,
                                       or_(L.expires_at.is_(None), L.expires_at > now))).limit(batch)).all()]
        done = {"expired": 0, "trimmed": 0}
        for full in expired:
            def drop(c, full=full):
                res = c.execute(delete(LOGS_TABLE).where(and_(L.k == full, L.expires_at.is_not(None),
                                                              L.expires_at <= now)))
                if res.rowcount != 1:
                    return False                       # an append revived it first
                c.execute(delete(LOG_EVENTS_TABLE).where(E.k == full))
                return True
            done["expired"] += bool(self._write_retrying(drop, "sweep"))
        for full in due:
            def trim(c, full=full):
                # the counter row first (the order appends take), then the events
                res = c.execute(update(LOGS_TABLE).where(and_(L.k == full, L.next_trim_at <= now,
                                                              L.max_age.is_not(None)))
                                .values(next_trim_at=None))
                if res.rowcount != 1:
                    return False
                max_age = float(c.execute(select(L.max_age).where(L.k == full)).scalar_one())
                c.execute(delete(LOG_EVENTS_TABLE).where(and_(E.k == full, E.at < now - max_age)))
                oldest = c.execute(select(func.min(E.at)).where(E.k == full)).scalar()
                if oldest is not None:
                    c.execute(update(LOGS_TABLE).where(L.k == full).values(next_trim_at=float(oldest) + max_age))
                return True
            done["trimmed"] += bool(self._write_retrying(trim, "sweep"))
        return done

    # -- pub/sub -------------------------------------------------------------

    def publish(self, channel: str, message: Dict[str, Any]) -> None:
        with self.engine.begin() as c:
            c.execute(insert(EVENTS_TABLE).values(channel=self.prefix + channel, payload=dumps(message),
                                                  created_at=time.time()))

    def subscribe(self, channel: str, handler: MessageHandler) -> Callable[[], None]:
        with self._hlock:
            self._handlers.setdefault(channel, []).append(handler)
            if self._poller is None:
                with self.engine.connect() as c:
                    last = c.execute(select(func.max(EVENTS_TABLE.c.id))).scalar() or 0
                self._poller = threading.Thread(target=self._poll, args=(last,),
                                                name="sajha-state-db-events", daemon=True)
                self._poller.start()

        def unsubscribe() -> None:
            with self._hlock:
                lst = self._handlers.get(channel, [])
                if handler in lst:
                    lst.remove(handler)
        return unsubscribe

    def _poll(self, last_id: int) -> None:
        cut = len(self.prefix)
        last_clean = 0.0
        while not self._stop.wait(self.poll_interval):
            try:
                with self.engine.connect() as c:
                    rows = c.execute(select(EVENTS_TABLE.c.id, EVENTS_TABLE.c.channel, EVENTS_TABLE.c.payload)
                                     .where(EVENTS_TABLE.c.id > last_id).order_by(EVENTS_TABLE.c.id)).all()
                for rid, chan, payload in rows:
                    last_id = max(last_id, rid)
                    if not chan.startswith(self.prefix):
                        continue
                    with self._hlock:
                        handlers = list(self._handlers.get(chan[cut:], ()))
                    for h in handlers:
                        try:
                            h(loads(payload))
                        except Exception as e:
                            logger.warning(f"state handler on {chan} failed: {e}")
                now = time.time()
                if now - last_clean > 30:
                    last_clean = now
                    with self.engine.begin() as c:
                        c.execute(delete(EVENTS_TABLE).where(
                            EVENTS_TABLE.c.created_at < now - _EVENT_RETENTION_SECONDS))
            except Exception as e:
                logger.warning(f"state event poll failed: {e}")

    # -- lifecycle -----------------------------------------------------------

    def ping(self) -> bool:
        try:
            with self.engine.connect() as c:
                c.execute(select(1))
            return True
        except StateSchemaMissing:
            raise                    # its own message names the missing tables
        except Exception:
            return False

    def describe(self) -> Dict[str, Any]:
        d = super().describe()
        try:
            d["dialect"] = self.engine.dialect.name
        except Exception as e:
            d["dialect"] = f"unavailable: {e}"
        d["poll_interval_ms"] = int(self.poll_interval * 1000)
        return d

    def close(self) -> None:
        self._stop.set()
        self.dispose()      # the pool it opened on SAJHA's database (never one it was given)
