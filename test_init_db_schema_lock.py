#!/usr/bin/env python3
"""Structural tests for the Phase 4 init_db() schema-lock scope.

These tests do NOT replace a PostgreSQL runtime test. They verify, on the code
path both drivers share, that:

* the PostgreSQL advisory lock is the first statement init_db() issues, i.e.
  before any CREATE TABLE / ALTER TABLE / DELETE / CREATE INDEX;
* everything init_db() does runs inside that single transaction: exactly one
  commit, issued after the notification cleanup and the unique-index build;
* a failure anywhere inside initialisation rolls back (releasing the
  transaction-scoped lock) and re-raises instead of serving;
* SQLite never executes the PostgreSQL-only lock statement.

The same properties are what the PostgreSQL runtime checks (concurrent boot,
forced DDL failure, mixed-version writer) have to confirm on a real server;
see PHASE4 report section 9.
"""

import os

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

import sqlite3
import sys
import tempfile
import unittest

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server


class _FakeRawCursor:
    """Records every statement a PostgresConnectionWrapper forwards."""

    def __init__(self, conn):
        self._conn = conn
        self.description = ("value",)
        self.rowcount = 0

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        self._conn.log.append(("SQL", text))
        if self._conn.fail_on and self._conn.fail_on in text:
            raise RuntimeError("forced failure: " + self._conn.fail_on)
        return self

    def executemany(self, sql, seq_of_params):
        for params in seq_of_params:
            self.execute(sql, params)
        return self

    def fetchone(self):
        return (0,)

    def fetchall(self):
        return []

    def __iter__(self):
        return iter([])

    def close(self):
        pass


class _FakeRawConn:
    def __init__(self, fail_on=None):
        self.log = []
        self.fail_on = fail_on
        self.closed = False

    def cursor(self, *args, **kwargs):
        return _FakeRawCursor(self)

    def commit(self):
        self.log.append(("COMMIT",))

    def rollback(self):
        self.log.append(("ROLLBACK",))

    def close(self):
        self.closed = True
        self.log.append(("CLOSE",))


class InitDbSchemaLockScopeTest(unittest.TestCase):
    def _run_fake_postgres(self, fail_on=None):
        raw = _FakeRawConn(fail_on=fail_on)
        conn = server.PostgresConnectionWrapper(raw)
        orig_get_db = server.get_db
        orig_scheduler = server.start_drop_lifecycle_scheduler
        server.get_db = lambda: conn
        server.start_drop_lifecycle_scheduler = lambda: None
        try:
            server.init_db()
        finally:
            server.get_db = orig_get_db
            server.start_drop_lifecycle_scheduler = orig_scheduler
        return raw

    @staticmethod
    def _first_index(log, needle, kind="SQL"):
        for idx, entry in enumerate(log):
            if entry[0] != kind:
                continue
            if needle in (entry[1] if len(entry) > 1 else ""):
                return idx
        raise AssertionError(f"no {kind} entry containing {needle!r}")

    def test_01_lock_is_the_first_statement_and_holds_the_whole_init(self):
        raw = self._run_fake_postgres()
        log = raw.log

        self.assertEqual(log[0][0], "SQL", log[0])
        self.assertIn("pg_advisory_xact_lock", log[0][1])

        lock_idx = 0
        self.assertEqual(
            sum(1 for e in log if e[0] == "SQL" and "pg_advisory_xact_lock" in e[1]), 1
        )
        commit_idx = self._first_index(log, "", kind="COMMIT")

        for ddl in (
            "CREATE TABLE IF NOT EXISTS users",
            "ALTER TABLE posts ADD COLUMN IF NOT EXISTS",
            "DELETE FROM notifications",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_reaction_unique",
            "CREATE TABLE IF NOT EXISTS admin_audit_log",
            "ALTER TABLE reports ADD COLUMN IF NOT EXISTS",
        ):
            idx = self._first_index(log, ddl)
            self.assertGreater(idx, lock_idx, f"{ddl} ran before the lock")
            self.assertLess(idx, commit_idx, f"{ddl} ran after the commit")

        self.assertEqual(sum(1 for e in log if e[0] == "COMMIT"), 1)
        self.assertEqual(log[-2], ("COMMIT",))
        self.assertEqual(log[-1], ("CLOSE",))
        self.assertTrue(raw.closed)

        # Cleanup happens before the unique index is built.
        self.assertLess(
            self._first_index(log, "DELETE FROM notifications"),
            self._first_index(log, "CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_reaction_unique"),
        )

    def test_02_failure_rolls_back_and_reraises_without_committing(self):
        raw = _FakeRawConn(
            fail_on="CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_reaction_unique"
        )
        conn = server.PostgresConnectionWrapper(raw)
        orig_get_db = server.get_db
        orig_scheduler = server.start_drop_lifecycle_scheduler
        server.get_db = lambda: conn
        server.start_drop_lifecycle_scheduler = lambda: None
        try:
            with self.assertRaises(RuntimeError) as ctx:
                server.init_db()
        finally:
            server.get_db = orig_get_db
            server.start_drop_lifecycle_scheduler = orig_scheduler
        self.assertIn("forced failure", str(ctx.exception))

        self.assertEqual(raw.log[0][0], "SQL")
        self.assertIn("pg_advisory_xact_lock", raw.log[0][1])
        self.assertIn(("ROLLBACK",), raw.log)
        self.assertNotIn(("COMMIT",), raw.log)
        self.assertEqual(raw.log[-1], ("CLOSE",))
        self.assertTrue(raw.closed)

    def test_03_sqlite_never_executes_the_postgres_lock_and_stays_idempotent(self):
        tmpdir = tempfile.mkdtemp(prefix="kandid_lock_scope_")
        db_path = os.path.join(tmpdir, "scope.db")
        orig_db_file = server.DB_FILE
        orig_get_db = server.get_db
        orig_scheduler = server.start_drop_lifecycle_scheduler
        server.DB_FILE = db_path
        server.start_drop_lifecycle_scheduler = lambda: None
        traces = []

        def _connect():
            conn = sqlite3.connect(db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.set_trace_callback(lambda statement: traces.append(statement))
            return conn

        server.get_db = _connect
        try:
            server.init_db()
            server.init_db()  # second boot against an existing schema
        finally:
            server.get_db = orig_get_db
            server.start_drop_lifecycle_scheduler = orig_scheduler
            server.DB_FILE = orig_db_file

        try:
            self.assertTrue(traces, "init_db produced no SQL")
            for statement in traces:
                self.assertNotIn("pg_advisory", statement.lower())

            conn = sqlite3.connect(db_path)
            try:
                indexes = [r[1] for r in conn.execute("PRAGMA index_list(notifications)")]
                self.assertIn("idx_notifications_reaction_unique", indexes)
            finally:
                conn.close()
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
