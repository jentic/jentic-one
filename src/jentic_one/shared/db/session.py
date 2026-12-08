"""Database engine and session management."""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, TypeVar

import structlog
from sqlalchemy import text
from sqlalchemy.engine import URL, Connection
from sqlalchemy.exc import (
    DataError,
    DBAPIError,
    DisconnectionError,
    IntegrityError,
    InvalidRequestError,
    OperationalError,
)
from sqlalchemy.exc import TimeoutError as SATimeoutError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session

from jentic_one.shared.config import DatabaseConfig
from jentic_one.shared.db.backends import (
    configure_idle_gated_pre_ping,
    configure_sqlite_pragmas,
    enable_sqlite_manual_begin,
    get_backend,
)
from jentic_one.shared.db.backends.base import DatabaseBackend
from jentic_one.shared.db.connectivity import is_connection_loss, redact_sql
from jentic_one.shared.db.errors import (
    DatabaseCommitOutcomeUnknownError,
    DatabaseConsistencyError,
    DatabaseDataError,
    DatabaseIntegrityError,
    DatabaseUnavailableError,
)
from jentic_one.shared.db.read_only import install_read_only_guard

T = TypeVar("T")

logger = structlog.get_logger(__name__)

# ``Session.info`` key set while a commit is in flight and cleared once it
# returns, so a failure raised by a manual ``session.commit()`` inside a
# ``transaction()`` body is told apart from one raised by an ordinary statement.
_COMMIT_IN_FLIGHT = "jentic_commit_in_flight"


# Static detail for pool-checkout exhaustion so ``QueuePool`` sizing, overflow
# counts, and SQLAlchemy error URLs never escape via ``str(exc)`` (CWE-209).
_POOL_TIMEOUT_DETAIL = "connection pool checkout timed out"


def _pool_timeout_unavailable() -> DatabaseUnavailableError:
    """Build a CWE-209-redacted unavailable error for a pool-checkout timeout."""
    return DatabaseUnavailableError(_POOL_TIMEOUT_DETAIL)


class _CommitTrackingSession(Session):
    """ORM session that flags commits in flight and maps pool checkout timeouts."""

    def commit(self) -> None:
        self.info[_COMMIT_IN_FLIGHT] = True
        super().commit()
        self.info.pop(_COMMIT_IN_FLIGHT, None)

    def _connection_for_bind(
        self,
        engine: Any,
        execution_options: Any = None,
        **kw: Any,
    ) -> Connection:
        try:
            return super()._connection_for_bind(engine, execution_options=execution_options, **kw)
        except SATimeoutError as exc:
            raise _pool_timeout_unavailable() from exc


def _connection_lost_error(sess: AsyncSession, exc: BaseException) -> DatabaseUnavailableError:
    """Map a connection lost in a ``transaction()`` body to its domain error.

    A loss while a manual ``session.commit()`` was running leaves the outcome
    unknown, exactly like a loss at the context manager's own commit, so it
    raises :class:`DatabaseCommitOutcomeUnknownError` and is never replayed.
    """
    if sess.info.pop(_COMMIT_IN_FLIGHT, False):
        return _commit_outcome_unknown(exc)
    return _unavailable(exc)


def _is_data_error(exc: DBAPIError) -> bool:
    """True when a DBAPI error is a SQLSTATE class-22 data exception.

    A value too long for a column raises ``StringDataRightTruncationError``.
    SQLAlchemy's asyncpg dialect maps every ``PostgresError`` that is not an
    integrity violation to the base ``DBAPIError`` (not ``DataError``), so we
    fall back to the SQLSTATE: class ``22`` is *data exception* (truncation,
    numeric out of range, invalid text representation, …). ``psycopg`` exposes
    it via ``pgcode``; asyncpg via ``sqlstate``.
    """
    if isinstance(exc, DataError):
        return True
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return bool(sqlstate) and str(sqlstate).startswith("22")


def _unavailable(exc: BaseException) -> DatabaseUnavailableError:
    """Wrap a transient DB failure, dropping SQLAlchemy's ``[SQL: …]`` tail."""
    return DatabaseUnavailableError(redact_sql(str(exc)))


def _commit_outcome_unknown(exc: BaseException) -> DatabaseCommitOutcomeUnknownError:
    """Wrap a connection lost at commit, dropping SQLAlchemy's ``[SQL: …]`` tail."""
    return DatabaseCommitOutcomeUnknownError(redact_sql(str(exc)))


async def _rollback_after_connection_loss(sess: AsyncSession) -> None:
    """Best-effort rollback on a session whose connection is already gone.

    A rollback on a dead connection can itself raise; that secondary error
    must not replace the connection-loss error the caller maps and retries.
    """
    try:
        await sess.rollback()
    except Exception as exc:
        logger.debug("rollback_after_connection_loss_failed", error=redact_sql(str(exc)))


def get_database_url(config: DatabaseConfig) -> URL:
    """Build an async SQLAlchemy database URL from a DatabaseConfig."""
    return get_backend(config).make_url(config)


@asynccontextmanager
async def _connect_engine(engine: AsyncEngine) -> AsyncGenerator[AsyncConnection, None]:
    """Check out a raw ``AsyncConnection``, mapping only pool checkout timeouts.

    Only ``raw.start()`` is wrapped so timeouts or errors raised inside the
    caller block propagate unchanged.
    """
    raw = engine.connect()
    try:
        await raw.start()
    except SATimeoutError as exc:
        raise _pool_timeout_unavailable() from exc
    try:
        yield raw
    finally:
        await raw.close()


async def _release_advisory_lock(
    conn: AsyncConnection, key: int | None, *, hashtext_name: str | None = None
) -> None:
    """Best-effort ``pg_advisory_unlock`` on the lock's dedicated connection.

    A failing unlock (the connection was lost, or the releasing task was
    cancelled again mid-unlock) discards the connection instead of handing one
    that may still hold the lock back to the pool; closing it releases the
    lock server-side. A cancellation is re-raised after the discard.
    """
    try:
        if hashtext_name is not None:
            await conn.execute(
                text("SELECT pg_advisory_unlock(hashtext(:name))"), {"name": hashtext_name}
            )
        else:
            await conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
    except BaseException as exc:
        logger.warning("advisory_lock_release_failed", key=key, error=repr(exc))
        await conn.invalidate()
        if not isinstance(exc, Exception):
            raise


class _NamedLocks:
    """Named in-process locks, fair (FIFO), with an acquire that never waits.

    A name has an entry only while it is held. Release hands the lock straight
    to the longest waiter, so a name stays held until nobody is queued.
    """

    def __init__(self) -> None:
        self._held: set[str] = set()
        self._waiters: dict[str, deque[asyncio.Future[None]]] = {}

    def try_acquire(self, name: str) -> bool:
        """Take the lock if it is free right now."""
        if name in self._held:
            return False
        self._held.add(name)
        return True

    async def acquire(self, name: str) -> None:
        if self.try_acquire(name):
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        queue = self._waiters.setdefault(name, deque())
        queue.append(future)
        try:
            await future
        except BaseException:
            if future.done() and not future.cancelled():
                # The lock was handed to this waiter as it was cancelled: pass it on.
                self.release(name)
            else:
                with contextlib.suppress(ValueError):  # a release may already have skipped it
                    queue.remove(future)
                if not queue and self._waiters.get(name) is queue:
                    del self._waiters[name]
            raise

    def release(self, name: str) -> None:
        queue = self._waiters.get(name)
        while queue:
            future = queue.popleft()
            if not queue:
                self._waiters.pop(name, None)
            if not future.done():
                future.set_result(None)  # ownership passes to this waiter
                return
        self._held.discard(name)


_SQLITE_FILE_LOCKS: dict[str, _NamedLocks] = {}


def _sqlite_process_locks(config: DatabaseConfig) -> _NamedLocks:
    """The lock table for *config*'s SQLite file, shared by all sessions on that file.

    An in-memory database is private to its session, so it gets a table of its own.
    """
    path = getattr(config, "path", None)
    if config.backend != "sqlite" or not path or str(path).startswith(":memory:"):
        return _NamedLocks()
    return _SQLITE_FILE_LOCKS.setdefault(os.path.realpath(str(path)), _NamedLocks())


class DatabaseSession:
    """Manages a SQLAlchemy async engine and session factory for a single database."""

    def __init__(self, config: DatabaseConfig) -> None:
        self._config = config
        self._backend = get_backend(config)
        self._engine: AsyncEngine | None = None
        self._session_factory: async_sessionmaker[AsyncSession] | None = None
        self._is_sqlite = self._backend.dialect_name == "sqlite"
        # SQLite has no advisory locks, so single-flight and writer exclusion
        # (see ``try_advisory_lock`` and ``process_lock``) use named in-process
        # locks, shared by every ``DatabaseSession`` open on the same file.
        self._process_locks = _sqlite_process_locks(config)

    @property
    def engine(self) -> AsyncEngine:
        """Access the underlying async engine. Raises if not connected."""
        if self._engine is None:
            raise RuntimeError("Database not connected. Call connect() first.")
        return self._engine

    @property
    def backend(self) -> DatabaseBackend:
        """The database backend selected for this session's configuration."""
        return self._backend

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        """Access the session factory. Raises if not connected."""
        if self._session_factory is None:
            raise RuntimeError("Database not connected. Call connect() first.")
        return self._session_factory

    async def connect(self) -> None:
        """Create the async engine and session factory."""
        url = self._backend.make_url(self._config)
        self._engine = create_async_engine(url, **self._backend.engine_kwargs(self._config))
        if self._backend.dialect_name == "sqlite":
            configure_sqlite_pragmas(
                self._engine,
                journal_mode=self._config.journal_mode,
                busy_timeout_ms=self._config.busy_timeout_ms,
            )
            enable_sqlite_manual_begin(self._engine)
        else:
            configure_idle_gated_pre_ping(
                self._engine,
                idle_s=self._config.pool_pre_ping_idle_s,
            )
        self._session_factory = async_sessionmaker(
            bind=self._engine,
            expire_on_commit=False,
            sync_session_class=_CommitTrackingSession,
        )

    async def close(self) -> None:
        """Dispose the engine and release all connections."""
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None
            self._session_factory = None

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        """Yield an async session, ensuring cleanup on exit.

        A lost Postgres connection (see
        :func:`~jentic_one.shared.db.connectivity.is_connection_loss`) raises
        :class:`DatabaseUnavailableError` so web surfaces answer a retryable
        503; any other exception propagates unchanged.
        """
        factory = self.session_factory
        async with factory() as sess:
            try:
                yield sess
            except DBAPIError as exc:
                if is_connection_loss(exc):
                    raise _unavailable(exc) from exc
                raise
            finally:
                await sess.close()

    @asynccontextmanager
    async def transaction(
        self, *, max_wait_s: float | None = None
    ) -> AsyncGenerator[AsyncSession, None]:
        """Yield a session inside a transaction that commits on clean exit.

        ``max_wait_s`` caps how long opening the transaction may wait for the
        SQLite write lock, for a caller with its own deadline. It lowers
        ``busy_timeout`` for the ``BEGIN IMMEDIATE`` only, because cancelling the
        await does not interrupt the driver thread blocked in SQLite's busy
        handler: the rollback and cleanup queue behind it, so only the pragma
        makes the wait end on time. A busy database then raises
        :class:`DatabaseUnavailableError` like any other lock timeout. The
        configured ``busy_timeout`` is restored once the lock is held. Ignored on
        PostgreSQL, where waiting for a connection is cancellable (bound it with
        the caller's own timeout).

        On IntegrityError (in the body or at commit): rolls back and raises
        DatabaseIntegrityError.
        On DataError (e.g. a value too long for its column): rolls back and
        raises DatabaseDataError.
        On OperationalError/DisconnectionError, or any DBAPI error that means the
        Postgres connection was lost (``is_connection_loss`` — asyncpg surfaces
        a dropped or terminated backend as a bare ``DBAPIError``/
        ``InterfaceError``, not ``OperationalError``): raises
        DatabaseUnavailableError.
        A connection lost at commit raises DatabaseCommitOutcomeUnknownError
        (a DatabaseUnavailableError) instead: the commit may have landed. This
        also covers a manual ``session.commit()`` inside the body.
        A failed commit is not retried: the body has already run, and only
        :meth:`run_in_transaction` can replay it on a fresh session.
        On any other exception: rolls back and re-raises unchanged.

        On SQLite this opens the transaction with ``BEGIN IMMEDIATE`` so the
        write lock is taken up front (see ``enable_sqlite_manual_begin``): it
        avoids the read→write upgrade that raises ``SQLITE_BUSY_SNAPSHOT``, and
        it is scoped to this write path only — reads via :meth:`session` stay in
        autocommit so WAL's reader/writer concurrency is preserved.
        """
        factory = self.session_factory
        async with factory() as sess:
            try:
                if self._is_sqlite:
                    # isolation_level=None disabled the DBAPI's implicit BEGIN,
                    # so start the write transaction explicitly and eagerly
                    # acquire the write lock. busy_timeout governs the wait; a
                    # timeout surfaces here as OperationalError and is mapped to
                    # DatabaseUnavailableError (and retried via run_in_transaction).
                    conn = await sess.connection()
                    if max_wait_s is None:
                        await conn.exec_driver_sql("BEGIN IMMEDIATE")
                    else:
                        await self._begin_immediate_within(conn, max_wait_s)
                yield sess
            except IntegrityError as exc:
                await sess.rollback()
                raise DatabaseIntegrityError(str(exc)) from exc
            except (OperationalError, DisconnectionError) as exc:
                if is_connection_loss(exc):
                    await _rollback_after_connection_loss(sess)
                    raise _connection_lost_error(sess, exc) from exc
                await sess.rollback()
                raise _unavailable(exc) from exc
            except InvalidRequestError as exc:
                # Belt-and-braces for an accidental async lazy load (MissingGreenlet
                # is an InvalidRequestError) on a stale/detached ORM instance: map it
                # to a known domain error so it surfaces as a logged 500 with a
                # generic client message instead of an opaque traceback. See #642.
                await sess.rollback()
                raise DatabaseConsistencyError(str(exc)) from exc
            except DBAPIError as exc:
                # A lost connection (no pre-ping, or one dropped mid-request)
                # is transient: map it so run_in_transaction retries on a fresh
                # connection. A value that does not fit its column (e.g. a
                # string longer than the VARCHAR length) is a client-fixable
                # input problem, not a server fault. asyncpg surfaces both as a
                # bare DBAPIError, so match on the cause chain / SQLSTATE
                # (#690). Anything else propagates unchanged.
                if is_connection_loss(exc):
                    await _rollback_after_connection_loss(sess)
                    raise _connection_lost_error(sess, exc) from exc
                await sess.rollback()
                if _is_data_error(exc):
                    raise DatabaseDataError(str(exc)) from exc
                raise
            except BaseException:
                await sess.rollback()
                raise
            else:
                try:
                    await sess.commit()
                except IntegrityError as exc:
                    # A constraint can surface at commit rather than inside the
                    # body (deferred constraints, or backends/flush strategies
                    # that defer the write). Map it to the same clean error as
                    # an in-body IntegrityError so callers see one contract
                    # regardless of when the violation lands.
                    await sess.rollback()
                    raise DatabaseIntegrityError(str(exc)) from exc
                except (OperationalError, DisconnectionError) as exc:
                    if is_connection_loss(exc):
                        # Same unknown outcome as the DBAPIError branch below.
                        await _rollback_after_connection_loss(sess)
                        raise _commit_outcome_unknown(exc) from exc
                    # Never retried here: the rollback discards the body's
                    # writes, so a second commit would commit an empty
                    # transaction and report success for work that was lost
                    # (e.g. an audit event the caller relies on being durable).
                    # Replaying the body is ``run_in_transaction``'s job.
                    await sess.rollback()
                    raise _unavailable(exc) from exc
                except DBAPIError as exc:
                    # A connection lost at commit leaves the outcome unknown:
                    # the server may have applied the COMMIT before the
                    # connection dropped. Surface it at once as
                    # DatabaseCommitOutcomeUnknownError, which
                    # run_in_transaction does not replay. A too-long value can
                    # also surface at commit (deferred flush); map data
                    # exceptions to the same clean error as the in-body path
                    # and re-raise anything else (#690).
                    if is_connection_loss(exc):
                        await _rollback_after_connection_loss(sess)
                        raise _commit_outcome_unknown(exc) from exc
                    await sess.rollback()
                    if _is_data_error(exc):
                        raise DatabaseDataError(str(exc)) from exc
                    raise

    async def _begin_immediate_within(self, conn: AsyncConnection, max_wait_s: float) -> None:
        """``BEGIN IMMEDIATE`` that waits at most *max_wait_s* for the write lock.

        The lowered ``busy_timeout`` is put back as soon as the lock is held, or
        when the attempt fails. A cancelled attempt (the caller's own timeout)
        leaves the connection invalid and SQLAlchemy discards it, so there is
        nothing to restore and the failed restore is ignored; the original
        exception is what propagates.
        """
        configured = self._config.busy_timeout_ms
        wait_ms = min(configured, max(1, math.ceil(max_wait_s * 1000)))
        await conn.exec_driver_sql(f"PRAGMA busy_timeout={wait_ms}")
        try:
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
        except BaseException:
            with contextlib.suppress(Exception):
                await conn.exec_driver_sql(f"PRAGMA busy_timeout={configured}")
            raise
        await conn.exec_driver_sql(f"PRAGMA busy_timeout={configured}")

    @asynccontextmanager
    async def advisory_lock(self, key: int) -> AsyncGenerator[None, None]:
        """Hold a cross-process, **session-level** advisory lock for the block.

        Postgres only; a no-op on SQLite, which has no advisory locks and
        serialises writers per transaction instead (``BEGIN IMMEDIATE``).

        The lock lives on a dedicated connection in AUTOCOMMIT mode, so it
        spans the block's own transactions (a transaction-scoped lock would
        release at the first commit) without leaving the lock connection
        *idle in transaction* — managed Postgres commonly kills such
        connections (``idle_in_transaction_session_timeout``), silently
        dropping the lock mid-run. A crashed process releases the lock when
        its connection closes.

        Release is best-effort: a lock connection lost mid-block has already
        released the lock server-side, so a failing unlock is logged and the
        connection discarded rather than raised over the block's own result.
        Session-level locks need a real session: a transaction-mode pooler
        (pgbouncer ``pool_mode=transaction``) in front of the database cannot
        hold them.
        """
        if self._is_sqlite:
            yield
            return
        async with _connect_engine(self.engine) as raw:
            conn = await raw.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(text("SELECT pg_advisory_lock(:key)"), {"key": key})
            try:
                yield
            finally:
                await _release_advisory_lock(conn, key)

    @asynccontextmanager
    async def try_advisory_lock(
        self, key: int | None = None, *, hashtext_name: str | None = None
    ) -> AsyncGenerator[bool, None]:
        """Try to take a cross-process, session-level advisory lock without waiting.

        Yields ``True`` when this caller holds the lock for the block and
        ``False`` when another session already holds it — the caller decides
        what to do then (typically: skip, someone else is doing the work). The
        lock is released on exit when it was acquired.

        Single-flight counterpart of :meth:`advisory_lock`, with the same
        connection model on Postgres (``pg_try_advisory_lock`` on a dedicated
        AUTOCOMMIT connection, so the lock spans the block's own transactions
        and never leaves a connection idle in a transaction; best-effort
        release). Two acquisitions from the same process use different
        connections, so they exclude each other just like two processes do.

        Give exactly one of ``key`` (a 64-bit key, see ``advisory_lock_key``) or
        ``hashtext_name``. The latter locks ``hashtext(name)``, the key space
        of ``advisory_xact_lock(hashtext_name=...)``: a session-level and a
        transaction-level lock on the same key exclude each other, so a block
        holding this lock also keeps out writers that take the transaction
        lock for the same name.

        If the task is cancelled while the lock is being taken, the server may
        already have granted it, so the connection is discarded (closing it
        releases the lock) instead of going back to the pool holding it.

        On SQLite there is one process per database, so the lock is a named
        in-process one (see :meth:`process_lock`, which shares its name space):
        a second holder of the same key or name gets ``False``. It is held for
        the whole block, however many transactions the block opens, which is
        what a refresh needs across its vendor call, where no SQLite
        transaction is open. A writer that must wait for the holder takes
        :meth:`process_lock` *before* opening its own transaction.
        """
        if (key is None) == (hashtext_name is None):
            raise ValueError("try_advisory_lock requires exactly one of key or hashtext_name")
        if self._is_sqlite:
            name = f"name:{hashtext_name}" if hashtext_name is not None else f"key:{key}"
            acquired = self._process_locks.try_acquire(name)
            try:
                yield acquired
            finally:
                if acquired:
                    self._process_locks.release(name)
            return
        async with _connect_engine(self.engine) as raw:
            conn = await raw.execution_options(isolation_level="AUTOCOMMIT")
            try:
                if hashtext_name is not None:
                    result = await conn.execute(
                        text("SELECT pg_try_advisory_lock(hashtext(:name))"),
                        {"name": hashtext_name},
                    )
                else:
                    result = await conn.execute(
                        text("SELECT pg_try_advisory_lock(:key)"), {"key": key}
                    )
                acquired = bool(result.scalar_one())
            except BaseException:
                await conn.invalidate()
                raise
            try:
                yield acquired
            finally:
                if acquired:
                    await _release_advisory_lock(conn, key, hashtext_name=hashtext_name)

    @asynccontextmanager
    async def process_lock(self, *, hashtext_name: str) -> AsyncGenerator[None, None]:
        """Wait for the in-process lock that stands in for the advisory lock on SQLite.

        For a writer of something a :meth:`try_advisory_lock` holder protects
        across work that holds no SQLite transaction (a token refresh's vendor
        call). Take it **before** opening the write transaction: SQLite's write
        lock is taken at ``BEGIN IMMEDIATE``, and a writer that held it while
        waiting here would deadlock a holder that needs it to finish.

        A no-op on PostgreSQL, where the writer's transaction-scoped
        ``pg_advisory_xact_lock`` on the same ``hashtext(name)`` already
        excludes the session-level holder.
        """
        if not self._is_sqlite:
            yield
            return
        name = f"name:{hashtext_name}"
        await self._process_locks.acquire(name)
        try:
            yield
        finally:
            self._process_locks.release(name)

    async def run_in_transaction(
        self,
        fn: Callable[[AsyncSession], Awaitable[T]],
        *,
        retries: int = 2,
        backoff_s: float = 0.05,
    ) -> T:
        """Run ``fn(session)`` inside a transaction, retrying transient failures.

        Unlike :meth:`transaction` — a single-``yield`` context manager that
        cannot replay its body, so never retries — this re-invokes ``fn`` on a
        *fresh* session when a
        transient failure (``OperationalError``/``DisconnectionError``, e.g. a
        SQLite ``database is locked``, or a lost Postgres connection) is raised
        inside ``fn`` or by a definite commit failure. It waits ``backoff_s``
        between attempts and gives up after ``retries`` retries (so up to
        ``retries + 1`` total attempts), raising
        :class:`DatabaseUnavailableError`. A lost connection invalidates the
        pool, so the retry checks out a fresh connection.

        A connection lost at commit is never replayed: the commit may already
        have applied, so :class:`DatabaseCommitOutcomeUnknownError` (still a
        503 at the edge) propagates after the first attempt. The same holds
        for a manual ``session.commit()`` inside ``fn``.

        ``IntegrityError`` (→ :class:`DatabaseIntegrityError`) and every other
        exception propagate immediately without retry, matching the
        :meth:`transaction` contract. ``fn`` must be idempotent across attempts:
        it may run more than once.
        """
        attempt = 0
        while True:
            try:
                async with self.transaction() as sess:
                    result = await fn(sess)
                return result
            except DatabaseCommitOutcomeUnknownError:
                raise
            except DatabaseUnavailableError:
                if attempt >= retries:
                    raise
                attempt += 1
                logger.warning(
                    "transient_transaction_retrying",
                    attempt=attempt,
                    max_retries=retries,
                )
                if backoff_s > 0:
                    await asyncio.sleep(backoff_s * attempt)

    @asynccontextmanager
    async def read_session(self) -> AsyncGenerator[AsyncSession, None]:
        """Yield a read-only session whose statements run in autocommit.

        Built on :meth:`session`: the body runs inside it, so this method
        shares its cleanup and any error mapping it applies.

        Each statement runs as its own implicit transaction, so the driver sends
        no ``BEGIN`` before the first statement and no ``ROLLBACK`` at close —
        a single ``SELECT`` costs one round trip instead of three, excluding the
        ``pool_pre_ping`` checkout ping. SQLAlchemy still fires its logical
        ``begin``/``rollback`` events; the driver turns them into no-ops because
        the connection is in autocommit.

        Use it only for read-only sessions whose statements need no shared
        snapshot. At ``READ COMMITTED`` (the Postgres server default; the
        application sets no isolation level) each statement of a multi-statement
        transaction takes its own snapshot anyway, so a read-only session sees
        the same data with or without ``BEGIN``. A server, database or role
        whose ``default_transaction_isolation`` is stricter (``REPEATABLE READ``
        or ``SERIALIZABLE``) gives :meth:`session` one snapshot for the whole
        session; here each statement still gets its own. Reads that must see
        one snapshot use :meth:`transaction`.

        Writes raise :class:`~sqlalchemy.exc.InvalidRequestError` instead of
        committing: there is no transaction to roll back, so a flushed change
        would be durable at once. The guard refuses an ORM flush with pending
        changes (including an autoflush before a query) and any
        ``INSERT``/``UPDATE``/``DELETE`` statement run through
        ``Session.execute`` (ORM or Core DML, including DML nested in a Core
        CTE, or textual SQL whose first verb after any comments is
        ``INSERT``/``UPDATE``/``DELETE``/``MERGE``). It runs client-side and
        costs no round trip. DML inside a textual CTE, and SQL sent below the
        session (e.g. ``Connection.exec_driver_sql``), are not inspected.

        Autocommit covers the session's first transaction only: it is applied
        to the connection that transaction checks out. A ``commit()`` or
        ``rollback()`` inside the body ends it, and the next statement autobegins
        on a fresh checkout at the default level. Never end the transaction
        inside the body.

        On SQLite every pooled connection is already in driver autocommit
        (``enable_sqlite_manual_begin``), so reads emit no ``BEGIN`` and the
        isolation level is left alone. Setting ``AUTOCOMMIT`` there would make
        SQLAlchemy reset the connection to its detected default on checkin,
        which turns pysqlite's implicit ``BEGIN`` back on for every later user
        of that pooled connection.

        The autocommit level is applied after pool checkout, so a
        ``pool_pre_ping`` ping still runs at the connection's default level. On
        checkin SQLAlchemy restores that default; asyncpg then opens the next
        transaction on that pooled connection with ``BEGIN ISOLATION LEVEL
        <default>`` (e.g. ``READ COMMITTED``) rather than a bare ``BEGIN``.
        """
        async with self.session() as sess:
            install_read_only_guard(sess)
            if not self._is_sqlite:
                await sess.connection(execution_options={"isolation_level": "AUTOCOMMIT"})
            yield sess

    @asynccontextmanager
    async def read_snapshot(self) -> AsyncGenerator[AsyncSession, None]:
        """Yield a read-only session whose statements all see one snapshot.

        The counterpart to :meth:`read_session` for a read that fans a single
        answer out over several statements. At ``READ COMMITTED`` every
        statement takes its own snapshot, so a commit landing between two of
        them leaves the parts of one response describing different instants —
        a total that disagrees with the sum of its own buckets. On Postgres
        this opens the transaction at ``REPEATABLE READ``, which pins the
        snapshot taken by the first statement for every later one.

        :meth:`transaction` also gives one snapshot under a stricter level, but
        it is shaped for writes: it commits on clean exit and on SQLite takes
        the write lock up front with ``BEGIN IMMEDIATE``. Here nothing is
        written, so the transaction is rolled back at the end, and SQLite uses
        ``BEGIN DEFERRED`` to take a read snapshot while WAL readers and the
        writer stay concurrent.

        Writes raise :class:`~sqlalchemy.exc.InvalidRequestError` through the
        same guard :meth:`read_session` installs. Never commit or roll back
        inside the body: either ends the snapshot, and the next statement
        autobegins a new one at the connection's default level.
        """
        async with self.session() as sess:
            install_read_only_guard(sess)
            if self._is_sqlite:
                # isolation_level=None disabled the DBAPI's implicit BEGIN, so
                # the read transaction starts explicitly. DEFERRED takes no lock
                # until the first read, unlike transaction()'s IMMEDIATE.
                conn = await sess.connection()
                await conn.exec_driver_sql("BEGIN DEFERRED")
            else:
                await sess.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            try:
                yield sess
            finally:
                # Ends the snapshot. Nothing was written, so there is nothing to
                # commit, and a rollback is correct on the error path too.
                await sess.rollback()
