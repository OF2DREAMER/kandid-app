#!/usr/bin/env python3
"""Real PostgreSQL 16 + SQLite parity tests for init_db() / _init_db_schema().

PostgreSQL isolation & safety
-----------------------------
``PostgresInitDbSchemaTests`` creates its own disposable PostgreSQL cluster in
a unique ``tempfile.mkdtemp(prefix="kandid_pr58_pg_")`` directory listening
only on a private UNIX domain socket inside that temp directory, and shuts down
and removes the directory on cleanup. It never connects to an existing user or
production database, and skips explicitly (never claiming PostgreSQL coverage
via SQLite or mocks) if no PostgreSQL engine or driver is available.

``SqliteInitDbParityTests`` runs unconditionally against isolated temp SQLite
databases to verify that ``_ensure_column()`` and the ``connections_from``
block preserve pre-fix SQLite exception semantics on both ``except Exception:``
and bare ``except:`` sites.

Run with:
    python3 -m unittest -v test_init_db_schema_postgres
"""

import os
import shutil
import sqlite3
import socket
import subprocess
import tempfile
import threading
import time
import unittest

import server


class _SyntheticBaseInterrupt(BaseException):
    """Non-Exception BaseException used to distinguish bare except / BaseException from Exception."""


def _reset_pg_pool():
    pool = server._PG_POOL
    if pool is not None:
        try:
            pool.close_all()
        except Exception:
            pass
    server._PG_POOL = None
    server._PG_POOL_DSN = None
    try:
        server._release_checked_out_pooled_connections()
    except Exception:
        pass


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _resolve_pg_binaries():
    """Return (initdb_path, pg_ctl_path) for an isolated local PostgreSQL install, or (None, None)."""
    initdb = shutil.which("initdb")
    pg_ctl = shutil.which("pg_ctl")
    if initdb and pg_ctl:
        return initdb, pg_ctl
    for prefix in ("/opt/homebrew/opt/postgresql@16/bin", "/usr/local/opt/postgresql@16/bin", "/opt/homebrew/bin"):
        cand_initdb = os.path.join(prefix, "initdb")
        cand_pg_ctl = os.path.join(prefix, "pg_ctl")
        if os.path.isfile(cand_initdb) and os.path.isfile(cand_pg_ctl):
            return cand_initdb, cand_pg_ctl
    return None, None


class PostgresInitDbSchemaTests(unittest.TestCase):
    """Real PostgreSQL tests running against a disposable isolated cluster."""

    _tmp_base = None
    _pgdata = None
    _sock_dir = None
    _log_file = None
    _port = None
    _pg_ctl = None
    _pgserver_handle = None
    _dsn = None
    _pg_version = None
    _orig_state = None

    @classmethod
    def _stop_and_cleanup_cluster(cls):
        _reset_pg_pool()
        if cls._orig_state is not None:
            server.DATABASE_URL, server.ENVIRONMENT, server.SESSION_SECRET, server.DB_FILE = cls._orig_state
            cls._orig_state = None

        if cls._pgserver_handle is not None:
            handle, cls._pgserver_handle = cls._pgserver_handle, None
            try:
                handle.cleanup()
            except Exception:
                pass

        if cls._pg_ctl and cls._pgdata and os.path.isdir(cls._pgdata):
            try:
                subprocess.run(
                    [cls._pg_ctl, "-D", cls._pgdata, "-m", "immediate", "stop"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
            except Exception:
                pass

        if cls._tmp_base:
            base = os.path.abspath(cls._tmp_base)
            tmp_root = os.path.realpath(tempfile.gettempdir())
            if (
                os.path.isdir(base)
                and (base.startswith(tmp_root + os.sep) or base.startswith("/tmp/"))
                and os.path.basename(base).startswith("kandid_pr58_pg_")
            ):
                shutil.rmtree(base, ignore_errors=True)
            cls._tmp_base = None

    @classmethod
    def setUpClass(cls):
        try:
            import psycopg2  # noqa: F401
        except Exception as exc:
            raise unittest.SkipTest(f"psycopg2 unavailable: {exc}")

        cls._orig_state = (
            server.DATABASE_URL,
            server.ENVIRONMENT,
            server.SESSION_SECRET,
            server.DB_FILE,
        )
        cls.addClassCleanup(cls._stop_and_cleanup_cluster)

        cls._tmp_base = tempfile.mkdtemp(prefix="kandid_pr58_pg_")
        cls._pgdata = os.path.join(cls._tmp_base, "pgdata")
        cls._sock_dir = os.path.join(cls._tmp_base, "sock")
        cls._log_file = os.path.join(cls._tmp_base, "postgres.log")
        os.makedirs(cls._sock_dir, exist_ok=True)

        # Prefer pgserver if installed (CI parity); otherwise use local PostgreSQL binaries in an isolated mkdtemp().
        pgserver_started = False
        try:
            import pgserver

            handle = pgserver.get_server(cls._pgdata, cleanup_mode="delete")
            handle.ensure_postgres_running()
            info = handle.get_postmaster_info()
            cls._pgserver_handle = handle
            cls._dsn = f"postgresql://postgres:@/postgres?host={info.socket_dir}&port={info.port}"
            pgserver_started = True
        except ImportError:
            pass

        if not pgserver_started:
            initdb_bin, pg_ctl_bin = _resolve_pg_binaries()
            if not initdb_bin or not pg_ctl_bin:
                raise unittest.SkipTest("Neither pgserver nor local PostgreSQL binaries (initdb/pg_ctl) are installed")
            cls._pg_ctl = pg_ctl_bin
            cls._port = _find_free_port()

            subprocess.run(
                [initdb_bin, "-D", cls._pgdata, "-U", "postgres", "-A", "trust", "--encoding=UTF8", "--no-locale"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            pg_opts = f"-k {cls._sock_dir} -h '' -p {cls._port} -F"
            subprocess.run(
                [pg_ctl_bin, "-D", cls._pgdata, "-l", cls._log_file, "-o", pg_opts, "-w", "start"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            cls._dsn = f"postgresql://postgres:@/postgres?host={cls._sock_dir}&port={cls._port}"

        import psycopg2

        conn = psycopg2.connect(cls._dsn)
        try:
            with conn.cursor() as cur:
                cur.execute("SHOW server_version")
                cls._pg_version = cur.fetchone()[0]
        finally:
            conn.close()

    def setUp(self):
        self._reset_public_schema()
        server.DATABASE_URL = self._dsn
        server.ENVIRONMENT = "production"
        server.SESSION_SECRET = server.SESSION_SECRET or "pr58-test-secret-0123456789abcdef0123456789"
        _reset_pg_pool()

    def tearDown(self):
        _reset_pg_pool()
        server.DATABASE_URL, server.ENVIRONMENT, server.SESSION_SECRET, server.DB_FILE = self._orig_state

    def _raw_connect(self):
        import psycopg2
        return psycopg2.connect(self._dsn)

    def _reset_public_schema(self):
        _reset_pg_pool()
        conn = self._raw_connect()
        try:
            with conn.cursor() as cur:
                cur.execute("DROP SCHEMA IF EXISTS public CASCADE")
                cur.execute("CREATE SCHEMA public")
            conn.commit()
        finally:
            conn.close()

    def _list_public_tables(self):
        conn = self._raw_connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
                return [row[0] for row in cur.fetchall()]
        finally:
            conn.close()

    def _try_acquire_advisory_lock_from_other_session(self):
        conn = self._raw_connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_xact_lock(%s)", (server.NOTIFICATION_MIGRATION_LOCK_KEY,))
                acquired = bool(cur.fetchone()[0])
            conn.rollback()
            return acquired
        finally:
            conn.close()

    def test_01_fresh_init_db_is_idempotent_and_creates_valid_schema(self):
        self.assertIsNotNone(self._pg_version)
        server.init_db()
        server.init_db()  # Second boot against populated PostgreSQL schema

        tables = self._list_public_tables()
        for required in ("users", "posts", "notifications", "messages", "communities", "reports"):
            self.assertIn(required, tables)

        conn = self._raw_connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT i.indisvalid
                    FROM pg_class c
                    JOIN pg_index i ON i.indexrelid = c.oid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = 'idx_notifications_reaction_unique'
                    """
                )
                row = cur.fetchone()
                self.assertIsNotNone(row)
                self.assertTrue(row[0], "idx_notifications_reaction_unique must be valid")

                cur.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'users'
                    """
                )
                user_cols = {r[0] for r in cur.fetchall()}
                for expected_col in ("profile_visibility", "cover_url", "connections_from", "admin_totp_secret"):
                    self.assertIn(expected_col, user_cols)
        finally:
            conn.close()

    def test_02_mandatory_ensure_column_failure_propagates_and_releases_lock(self):
        import psycopg2

        orig_execute = server.PostgresCursorWrapper.execute
        triggered = {"count": 0}

        def faulty_execute(cursor_self, sql, params=None):
            if "ALTER TABLE messages ADD COLUMN media_url" in sql and triggered["count"] == 0:
                triggered["count"] += 1
                # Execute invalid SQL directly against real PostgreSQL inside the active transaction.
                cursor_self.raw_cursor.execute("ALTER TABLE messages ADD COLUMN media_url INVALID_TYPE_SYNTAX")
            return orig_execute(cursor_self, sql, params)

        server.PostgresCursorWrapper.execute = faulty_execute
        try:
            with self.assertRaises(psycopg2.Error) as ctx:
                server.init_db()
        finally:
            server.PostgresCursorWrapper.execute = orig_execute

        self.assertEqual(triggered["count"], 1)
        self.assertNotIsInstance(ctx.exception, psycopg2.errors.InFailedSqlTransaction)
        self.assertEqual(self._list_public_tables(), [], "Rollback must leave zero committed tables")
        self.assertTrue(
            self._try_acquire_advisory_lock_from_other_session(),
            "Advisory lock must be released immediately after rollback",
        )

    def test_03_pragma_table_info_failure_aborts_cleanly_without_25p02(self):
        import psycopg2

        orig_execute = server.PostgresCursorWrapper.execute
        triggered = {"count": 0}

        def faulty_execute(cursor_self, sql, params=None):
            if sql.strip().upper() == "PRAGMA TABLE_INFO(MESSAGES)" and triggered["count"] == 0:
                triggered["count"] += 1
                cursor_self.raw_cursor.execute("SELECT * FROM nonexistent_pg_metadata_table_pr58")
            return orig_execute(cursor_self, sql, params)

        server.PostgresCursorWrapper.execute = faulty_execute
        try:
            with self.assertRaises(psycopg2.Error) as ctx:
                server.init_db()
        finally:
            server.PostgresCursorWrapper.execute = orig_execute

        self.assertEqual(triggered["count"], 1)
        self.assertIsInstance(ctx.exception, psycopg2.errors.UndefinedTable)
        self.assertEqual(self._list_public_tables(), [])
        self.assertTrue(self._try_acquire_advisory_lock_from_other_session())

    def test_04_executescript_option_a_propagates_pg_error_instead_of_swallowing_already_exists(self):
        import psycopg2

        conn = server.get_db()
        self.assertIsInstance(conn, server.PostgresConnectionWrapper)
        try:
            cur = conn.cursor()
            cur.execute("SELECT pg_advisory_xact_lock(?)", (server.NOTIFICATION_MIGRATION_LOCK_KEY,))
            # Non-IF-NOT-EXISTS duplicate creation hits PostgreSQL DuplicateTable ("already exists").
            # Option A must let the error propagate rather than swallowing it and triggering 25P02 downstream.
            with self.assertRaises(psycopg2.errors.DuplicateTable):
                cur.executescript(
                    "CREATE TABLE pr58_opt_a_check (id INT); CREATE TABLE pr58_opt_a_check (id INT);"
                )
            conn.rollback()
            # After explicit rollback, subsequent queries on a fresh transaction work cleanly.
            cur.execute("SELECT 1")
            self.assertEqual(cur.fetchone()[0], 1)
            conn.commit()
        finally:
            conn.close()

    def test_05_connections_from_update_failure_propagates_and_no_mid_init_commit(self):
        import psycopg2

        # 5a. Normal PostgreSQL run executes exactly one final commit (never mid-init after connections_from).
        commit_calls = {"count": 0}
        orig_pooled_commit = server.PooledPostgresConnectionWrapper.commit

        def counting_commit(conn_self):
            commit_calls["count"] += 1
            return orig_pooled_commit(conn_self)

        server.PooledPostgresConnectionWrapper.commit = counting_commit
        try:
            server.init_db()
        finally:
            server.PooledPostgresConnectionWrapper.commit = orig_pooled_commit
        self.assertEqual(commit_calls["count"], 1)

        # 5b. On a fresh PG database, failure on the profile_visibility UPDATE aborts init_db() cleanly.
        self._reset_public_schema()
        orig_execute = server.PostgresCursorWrapper.execute
        triggered = {"count": 0}

        def faulty_update(cursor_self, sql, params=None):
            if "UPDATE users SET profile_visibility = 'private'" in sql and triggered["count"] == 0:
                triggered["count"] += 1
                cursor_self.raw_cursor.execute("UPDATE nonexistent_pr58_table SET profile_visibility = 'private'")
            return orig_execute(cursor_self, sql, params)

        server.PostgresCursorWrapper.execute = faulty_update
        try:
            with self.assertRaises(psycopg2.Error) as ctx:
                server.init_db()
        finally:
            server.PostgresCursorWrapper.execute = orig_execute

        self.assertEqual(triggered["count"], 1)
        self.assertIsInstance(ctx.exception, psycopg2.errors.UndefinedTable)
        self.assertEqual(self._list_public_tables(), [])
        self.assertTrue(self._try_acquire_advisory_lock_from_other_session())

    def test_06_retry_succeeds_cleanly_after_fault_is_cleared(self):
        import psycopg2

        orig_execute = server.PostgresCursorWrapper.execute
        fail_once = {"armed": True}

        def transient_failure(cursor_self, sql, params=None):
            if fail_once["armed"] and "ALTER TABLE posts ADD COLUMN moderation_status" in sql:
                fail_once["armed"] = False
                cursor_self.raw_cursor.execute("ALTER TABLE posts ADD COLUMN moderation_status BAD_SYNTAX")
            return orig_execute(cursor_self, sql, params)

        server.PostgresCursorWrapper.execute = transient_failure
        try:
            with self.assertRaises(psycopg2.Error):
                server.init_db()
        finally:
            server.PostgresCursorWrapper.execute = orig_execute

        self.assertEqual(self._list_public_tables(), [])
        server.init_db()
        tables = self._list_public_tables()
        self.assertIn("posts", tables)
        self.assertIn("reports", tables)

    def test_07_pg_notification_dedup_and_unique_index_enforcement(self):
        import psycopg2

        server.init_db()
        conn = self._raw_connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES "
                    "('u_recv', 'recv@test.local', 'recv', 'Recv', 'h', 's'), "
                    "('u_send', 'send@test.local', 'send', 'Send', 'h', 's')"
                )
                cur.execute("DROP INDEX IF EXISTS idx_notifications_reaction_unique")
                # Duplicate reaction notifications for same (user_id, sender_id, target_id), including empty created_at.
                cur.execute(
                    "INSERT INTO notifications (id, user_id, sender_id, type, title, body, is_read, target_id, created_at) VALUES "
                    "('n_b', 'u_recv', 'u_send', 'reaction', 'T', 'r2', 0, 'post_1', '2026-01-02T00:00:00'), "
                    "('n_a', 'u_recv', 'u_send', 'reaction', 'T', 'r1', 0, 'post_1', '2026-01-01T00:00:00'), "
                    "('n_c', 'u_recv', 'u_send', 'reaction', 'T', 'r3', 0, 'post_1', ''), "
                    "('n_tie_2', 'u_recv', 'u_send', 'reaction', 'T', 't2', 0, 'post_2', '2026-01-05T00:00:00'), "
                    "('n_tie_1', 'u_recv', 'u_send', 'reaction', 'T', 't1', 0, 'post_2', '2026-01-05T00:00:00'), "
                    "('n_non_react', 'u_recv', 'u_send', 'comment', 'T', 'c1', 0, 'post_1', '2026-01-01T00:00:00'), "
                    "('n_legacy_empty_1', 'u_recv', 'u_send', 'reaction', 'T', 'e1', 0, '', '2026-01-01T00:00:00'), "
                    "('n_legacy_empty_2', 'u_recv', 'u_send', 'reaction', 'T', 'e2', 0, '', '2026-01-02T00:00:00')"
                )
            conn.commit()
        finally:
            conn.close()

        server.init_db()

        conn = self._raw_connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM notifications ORDER BY id")
                kept_ids = [r[0] for r in cur.fetchall()]
                self.assertEqual(
                    kept_ids,
                    ["n_a", "n_legacy_empty_1", "n_legacy_empty_2", "n_non_react", "n_tie_1"],
                )
                with self.assertRaises(psycopg2.errors.UniqueViolation):
                    cur.execute(
                        "INSERT INTO notifications (id, user_id, sender_id, type, title, body, is_read, target_id) VALUES "
                        "('n_dup', 'u_recv', 'u_send', 'reaction', 'T', 'dup', 0, 'post_1')"
                    )
            conn.rollback()
        finally:
            conn.close()

    def test_08_pg_concurrent_startup_advisory_lock_serialization(self):
        blocker = self._raw_connect()
        results = []
        errors = []
        entered_init = threading.Event()

        def worker():
            entered_init.set()
            try:
                server.init_db()
                results.append("ok")
            except BaseException as exc:
                errors.append(exc)

        try:
            with blocker.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (server.NOTIFICATION_MIGRATION_LOCK_KEY,))

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            entered_init.wait(timeout=2.0)
            time.sleep(0.35)

            # While blocker holds the advisory lock, neither worker can execute DDL or finish.
            self.assertEqual(self._list_public_tables(), [])
            self.assertEqual(results, [])

            blocker.commit()
            t1.join(timeout=15.0)
            t2.join(timeout=15.0)
        finally:
            blocker.close()

        self.assertEqual(errors, [])
        self.assertEqual(results, ["ok", "ok"])
        self.assertIn("notifications", self._list_public_tables())


class _FaultySqliteCursor:
    """Thin sqlite3 cursor proxy for SQLite parity tests (no production hooks needed)."""

    def __init__(self, real_cursor, on_execute):
        self._real = real_cursor
        self._on_execute = on_execute

    def execute(self, sql, params=()):
        self._on_execute(sql, params)
        if params == ():
            return self._real.execute(sql)
        return self._real.execute(sql, params)

    def executemany(self, sql, seq_of_params):
        return self._real.executemany(sql, seq_of_params)

    def executescript(self, sql_script):
        for stmt in sql_script.split(";"):
            clean = stmt.strip()
            if clean:
                self._on_execute(clean, ())
        return self._real.executescript(sql_script)

    def fetchone(self):
        return self._real.fetchone()

    def fetchall(self):
        return self._real.fetchall()

    def __getattr__(self, name):
        return getattr(self._real, name)


class _FaultySqliteConnection:
    """Thin sqlite3 connection proxy that records commits and allows execute/commit fault injection."""

    def __init__(self, real_conn, on_execute, on_commit=None):
        self._real = real_conn
        self._on_execute = on_execute
        self._on_commit = on_commit
        self.commit_attempts = 0
        self.commit_count = 0
        self.rollback_count = 0
        self.closed = False

    def cursor(self):
        return _FaultySqliteCursor(self._real.cursor(), self._on_execute)

    def commit(self):
        self.commit_attempts += 1
        if self._on_commit is not None:
            self._on_commit(self.commit_attempts)
        self.commit_count += 1
        return self._real.commit()

    def rollback(self):
        self.rollback_count += 1
        return self._real.rollback()

    def close(self):
        self.closed = True
        return self._real.close()

    def __getattr__(self, name):
        return getattr(self._real, name)


class SqliteInitDbParityTests(unittest.TestCase):
    """Unconditional SQLite parity tests for _ensure_column() and connections_from."""

    def setUp(self):
        _reset_pg_pool()
        self._orig_state = (
            server.DATABASE_URL,
            server.DB_FILE,
            server.get_db,
            server.start_drop_lifecycle_scheduler,
        )
        self._tmpdir = tempfile.mkdtemp(prefix="kandid_pr58_sqlite_")
        self._db_path = os.path.join(self._tmpdir, "parity.db")
        server.DATABASE_URL = ""
        server.DB_FILE = self._db_path
        server.start_drop_lifecycle_scheduler = lambda: None

    def tearDown(self):
        server.DATABASE_URL, server.DB_FILE, server.get_db, server.start_drop_lifecycle_scheduler = self._orig_state
        _reset_pg_pool()
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _connect_with_proxy(self, on_execute, on_commit=None):
        raw = sqlite3.connect(self._db_path, timeout=30.0)
        raw.row_factory = sqlite3.Row
        return _FaultySqliteConnection(raw, on_execute, on_commit)

    def test_01_sqlite_preserves_except_exception_vs_bare_except_handlers(self):
        # 1a. Originally `except Exception:` site (messages.read_at):
        # OperationalError is swallowed and init completes; non-Exception BaseException propagates.
        recorded_sql = []

        def fault_exception_on_read_at(sql, _params):
            recorded_sql.append(sql)
            if "ALTER TABLE messages ADD COLUMN read_at" in sql:
                raise sqlite3.OperationalError("simulated sqlite ALTER failure")

        server.get_db = lambda: self._connect_with_proxy(fault_exception_on_read_at)
        server.init_db()
        self.assertTrue(any("ALTER TABLE reports ADD COLUMN status" in s for s in recorded_sql))

        # Fresh DB: non-Exception BaseException at an `except Exception:` site must propagate out.
        os.remove(self._db_path)

        def fault_base_on_read_at(sql, _params):
            if "ALTER TABLE messages ADD COLUMN read_at" in sql:
                raise _SyntheticBaseInterrupt("base interrupt not caught by except Exception")

        server.get_db = lambda: self._connect_with_proxy(fault_base_on_read_at)
        with self.assertRaises(_SyntheticBaseInterrupt):
            server.init_db()

        # 1b. Originally bare `except:` site (posts.moderation_status -> catch=BaseException):
        # BOTH OperationalError and non-Exception BaseException are swallowed cleanly on SQLite.
        os.remove(self._db_path)
        op_err_later_sql = []

        def fault_exception_on_moderation_status(sql, _params):
            op_err_later_sql.append(sql)
            if "ALTER TABLE posts ADD COLUMN moderation_status" in sql:
                raise sqlite3.OperationalError("simulated bare except OperationalError")

        server.get_db = lambda: self._connect_with_proxy(fault_exception_on_moderation_status)
        server.init_db()
        self.assertTrue(any("ALTER TABLE reports ADD COLUMN status" in s for s in op_err_later_sql))

        os.remove(self._db_path)
        later_sql = []

        def fault_base_on_moderation_status(sql, _params):
            later_sql.append(sql)
            if "ALTER TABLE posts ADD COLUMN moderation_status" in sql:
                raise _SyntheticBaseInterrupt("base interrupt swallowed by bare except parity")

        server.get_db = lambda: self._connect_with_proxy(fault_base_on_moderation_status)
        server.init_db()
        self.assertTrue(any("ALTER TABLE reports ADD COLUMN status" in s for s in later_sql))

    def test_02_sqlite_connections_from_alter_failure_skips_update_and_mid_commit(self):
        seen_sql = []
        proxy_holder = {}

        def on_execute(sql, _params):
            seen_sql.append(sql)
            if "ALTER TABLE users ADD COLUMN connections_from" in sql:
                raise sqlite3.OperationalError("simulated connections_from failure")

        def make_conn():
            proxy = self._connect_with_proxy(on_execute)
            proxy_holder["conn"] = proxy
            return proxy

        server.get_db = make_conn
        server.init_db()

        self.assertFalse(
            any("UPDATE users SET profile_visibility = 'private'" in s for s in seen_sql),
            "Original compound try/except skips UPDATE when connections_from ALTER raises Exception",
        )
        # Only the final init_db() conn.commit() ran; the mid-init commit inside 4034-4045 was skipped.
        self.assertEqual(proxy_holder["conn"].commit_count, 1)
        self.assertTrue(any("ALTER TABLE reports ADD COLUMN status" in s for s in seen_sql))

    def test_03_sqlite_connections_from_update_failure_skips_mid_commit(self):
        seen_sql = []
        proxy_holder = {}

        def on_execute(sql, _params):
            seen_sql.append(sql)
            if "UPDATE users SET profile_visibility = 'private'" in sql:
                raise sqlite3.OperationalError("simulated update failure")

        def make_conn():
            proxy = self._connect_with_proxy(on_execute)
            proxy_holder["conn"] = proxy
            return proxy

        server.get_db = make_conn
        server.init_db()

        # Mid-init commit was skipped because UPDATE raised inside the compound try/except; only final commit ran.
        self.assertEqual(proxy_holder["conn"].commit_count, 1)
        self.assertTrue(any("ALTER TABLE reports ADD COLUMN status" in s for s in seen_sql))

    def test_04_sqlite_connections_from_commit_error_swallowed_and_base_exception_propagates(self):
        # 4a. Mid-init commit error inside 4034-4045 is swallowed on SQLite and init completes.
        commit_errors = {"raised": 0}
        proxy_holder = {}

        def on_commit(call_num):
            if call_num == 1:
                commit_errors["raised"] += 1
                raise sqlite3.OperationalError("simulated mid-init commit error")

        def make_conn():
            proxy = self._connect_with_proxy(lambda _s, _p: None, on_commit=on_commit)
            proxy_holder["conn"] = proxy
            return proxy

        server.get_db = make_conn
        server.init_db()
        self.assertEqual(commit_errors["raised"], 1)
        # First commit raised before increment, final commit at end of init_db() succeeded -> commit_count == 1.
        self.assertEqual(proxy_holder["conn"].commit_count, 1)

        # 4b. Non-Exception BaseException inside connections_from block propagates (uses except Exception: pass).
        os.remove(self._db_path)

        def raise_base_in_update(sql, _params):
            if "UPDATE users SET profile_visibility = 'private'" in sql:
                raise _SyntheticBaseInterrupt("must not be swallowed by except Exception")

        server.get_db = lambda: self._connect_with_proxy(raise_base_in_update)
        with self.assertRaises(_SyntheticBaseInterrupt):
            server.init_db()

    def test_05_sqlite_connections_from_normal_path_commits_and_sets_private(self):
        seen_sql = []
        proxy_holder = {}

        def make_conn():
            proxy = self._connect_with_proxy(lambda s, _p: seen_sql.append(s))
            proxy_holder["conn"] = proxy
            return proxy

        # First init creates schema cleanly (mid-init commit + final commit = 2 commits).
        server.get_db = make_conn
        server.init_db()
        self.assertEqual(proxy_holder["conn"].commit_count, 2)
        self.assertFalse(any("pg_advisory" in s.lower() for s in seen_sql))

        # Seed accounts, re-run init_db(), and confirm aman/ceo are set private while others stay public.
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt, profile_visibility) VALUES "
                "('u1', 'aman@test.local', 'Aman', 'Aman', 'h', 's', 'public'), "
                "('u2', 'ceo@test.local', 'ceo', 'CEO', 'h', 's', 'public'), "
                "('u3', 'other@test.local', 'other', 'Other', 'h', 's', 'public')"
            )
            conn.commit()
        finally:
            conn.close()

        server.init_db()
        conn = sqlite3.connect(self._db_path)
        try:
            vis = dict(conn.execute("SELECT handle, profile_visibility FROM users").fetchall())
        finally:
            conn.close()
        self.assertEqual(vis["Aman"], "private")
        self.assertEqual(vis["ceo"], "private")
        self.assertEqual(vis["other"], "public")


if __name__ == "__main__":
    unittest.main(verbosity=2)
