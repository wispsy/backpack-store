import asyncio
from contextlib import closing
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backpack_store import AsyncSQLite, ConstraintError, StoreClosedError, TransactionError


class AsyncSQLiteTests(unittest.TestCase):
    def test_existing_database_and_task_owned_transaction(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "existing.db"
        with closing(sqlite3.connect(path)) as original, original:
            original.execute("CREATE TABLE inbox (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
            original.execute("INSERT INTO inbox VALUES (?, ?)", [7, "legacy café"])

        async def exercise():
            database = await AsyncSQLite.open(path)
            async with database:
                async with database.transaction() as transaction:
                    assert await transaction.fetch_all("SELECT * FROM inbox") == [{"id": 7, "payload": "legacy café"}]
                    await transaction.execute("INSERT INTO inbox VALUES (?, ?)", [8, "new"])
                    reader = asyncio.create_task(database.fetch_all("SELECT id FROM inbox ORDER BY id"))
                    await asyncio.sleep(0)
                    assert not reader.done()
                    with self.assertRaises(TransactionError):
                        await database.fetch_all("SELECT 1")
                    with self.assertRaises(TransactionError):
                        await asyncio.create_task(transaction.fetch_all("SELECT 1"))
                assert await reader == [{"id": 7}, {"id": 8}]
                with self.assertRaises(TransactionError):
                    await transaction.fetch_all("SELECT 1")
            with self.assertRaises(StoreClosedError):
                await database.fetch_all("SELECT 1")

        asyncio.run(exercise())
        with closing(sqlite3.connect(path)) as check:
            assert check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("inbox",)]

    def test_rolls_back_cancelled_writer_and_restores_foreign_keys(self):
        async def exercise():
            async with await AsyncSQLite.open(":memory:") as database:
                await database.execute("CREATE TABLE parents (id INTEGER PRIMARY KEY)")
                await database.execute("CREATE TABLE children (parent INTEGER REFERENCES parents(id))")
                inserted = asyncio.Event()

                async def write():
                    async with database.transaction() as transaction:
                        await transaction.execute("INSERT INTO parents VALUES (1)")
                        inserted.set()
                        await asyncio.Future()

                writer = asyncio.create_task(write())
                await inserted.wait()
                writer.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await writer
                assert await database.fetch_all("SELECT * FROM parents") == []

                with self.assertRaises(ConstraintError):
                    async with database.transaction(rebuild=True) as transaction:
                        await transaction.execute("INSERT INTO children VALUES (1)")
                assert await database.fetch_all("SELECT * FROM children") == []
                assert await database.fetch_all("PRAGMA foreign_keys") == [{"foreign_keys": 1}]
                with self.assertRaises(ConstraintError):
                    await database.execute("INSERT INTO children VALUES (1)")

        asyncio.run(exercise())
