"""Async access to an application-owned SQLite schema."""

import asyncio
from contextlib import asynccontextmanager, closing
import math
import sqlite3

from .async_store import AsyncApplicationStore
from .errors import ConstraintError, StorageBusyError, StorageError, TransactionError, ValidationError
from .relational import _configure_journal


class _Connection:
    def __init__(self, path, timeout, journal_mode):
        self.database = sqlite3.connect(path, timeout=timeout, isolation_level=None)
        try:
            self.database.row_factory = sqlite3.Row
            self.database.execute("PRAGMA foreign_keys=ON")
            _configure_journal(self.database, journal_mode, timeout)
        except BaseException:
            self.close()
            raise

    def close(self):
        self.database.close()

    def run(self, operation):
        try:
            return operation(self.database)
        except sqlite3.IntegrityError as error:
            # The fixed SQLite error name identifies the constraint class.
            raise ConstraintError(error.sqlite_errorname) from None
        except sqlite3.Error as error:
            if (getattr(error, "sqlite_errorcode", 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise StorageBusyError("SQLite is busy") from None
            raise StorageError("SQLite statement failed") from None


class _Statements:
    async def execute(self, sql, parameters=()):
        """Complete one statement, returning the number of affected rows."""
        def execute(database):
            with closing(database.execute(sql, parameters)) as cursor:
                # Finalize RETURNING statements even when the caller ignores rows.
                if cursor.description is not None:
                    for _ in cursor:
                        pass
                return cursor.rowcount

        return await self._run(execute)

    async def fetch_all(self, sql, parameters=()):
        """Complete one statement and return its rows as detached dictionaries."""
        def fetch(database):
            with closing(database.execute(sql, parameters)) as cursor:
                return [dict(row) for row in cursor]

        return await self._run(fetch)


class _Transaction(_Statements):
    def __init__(self, storage):
        self.storage = storage
        self.owner = asyncio.current_task()

    async def _run(self, operation):
        if self.owner is not asyncio.current_task():
            raise TransactionError("transaction is active only in its owning task")
        return await self.storage._submit(operation)


class AsyncSQLite(_Statements):
    """Own one SQLite connection without adding tables to the caller's schema.

    Use trusted, parameterized SQL. Transaction control belongs to this
    object. An open transaction excludes other tasks on this connection.
    """

    def __init__(self, worker):
        self._worker = worker
        self._lock = asyncio.Lock()
        self._transaction_owner = None

    @classmethod
    async def open(cls, path, *, timeout=5.0, journal_mode="wal"):
        """Open a file or an explicit :memory: database on its worker thread."""
        if journal_mode not in ("wal", "delete"):
            raise ValidationError("SQLite journal mode must be wal or delete")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 <= timeout <= 60:
            raise ValidationError("SQLite timeout must be between 0 and 60 seconds")

        def opener():
            return _Connection(path, timeout, journal_mode)

        worker = await AsyncApplicationStore._open(opener, lambda connection: connection, queue_limit=1)
        return cls(worker)

    async def _submit(self, operation):
        # Finish the accepted statement before releasing its connection, even
        # when the request has been cancelled repeatedly.
        pending = asyncio.create_task(self._worker.run(lambda connection: connection.run(operation)))
        cancelled = None
        while True:
            try:
                result = await asyncio.shield(pending)
                break
            except asyncio.CancelledError as error:
                if pending.cancelled():
                    raise
                cancelled = error
        if cancelled is not None:
            raise cancelled
        return result

    async def _run(self, operation):
        self._check_scope()
        async with self._lock:
            return await self._submit(operation)

    def _check_scope(self):
        self._worker._check_owner()
        if self._transaction_owner is asyncio.current_task():
            raise TransactionError("use the active transaction to run statements")

    @asynccontextmanager
    async def transaction(self, *, rebuild=False):
        """Own an immediate write transaction, optionally rebuilding FK tables."""
        self._check_scope()
        async with self._lock:
            transaction = _Transaction(self)
            self._transaction_owner = transaction.owner

            def begin(database):
                if rebuild:
                    database.execute("PRAGMA foreign_keys=OFF")
                database.execute("BEGIN IMMEDIATE")

            def commit(database):
                if rebuild and database.execute("PRAGMA foreign_key_check").fetchone():
                    raise ConstraintError("SQLite foreign key check failed")
                database.commit()

            def restore(database):
                database.rollback()
                if rebuild:
                    database.execute("PRAGMA foreign_keys=ON")

            try:
                await self._submit(begin)
                yield transaction
                await self._submit(commit)
            finally:
                transaction.owner = None
                try:
                    await self._submit(restore)
                finally:
                    self._transaction_owner = None

    async def aclose(self):
        self._check_scope()
        async with self._lock:
            await self._worker.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.aclose()
