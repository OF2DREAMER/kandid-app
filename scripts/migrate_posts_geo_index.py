#!/usr/bin/env python3
"""Standalone concurrent PostgreSQL migration for posts geographic eligibility.

Manages the additive columns and ``idx_posts_geo ON posts (location_lat,
location_lon)`` explicitly outside Gunicorn / ``server.init_db()`` startup so
index creation on a populated production table never runs inside ``init_db()``
or acquires a write-blocking ``SHARE`` lock against live writes.

Deployment sequence (run in order):
  1. Back up and inspect the target database.
  2. Run this script explicitly as a maintenance step:
       DATABASE_URL="<postgres-dsn>" python3 scripts/migrate_posts_geo_index.py \\
           --target-database <expected_db_name> --apply --confirm-apply
  3. Re-verify index validity (read-only):
       DATABASE_URL="<postgres-dsn>" python3 scripts/migrate_posts_geo_index.py \\
           --target-database <expected_db_name> --verify-only
  4. Deploy the application only after step 3 exits 0 and reports ``valid=true``.
  5. Monitor application startup logs, database locks, and Nearby queries.

Required environment / arguments:
  * ``--dsn-env`` (default: ``DATABASE_URL``): environment variable containing
    the PostgreSQL connection URI. Credentials are never printed or logged.
  * ``--target-database``: exact PostgreSQL ``current_database()`` name that the
    connection must match before any inspection or DDL proceeds.
  * Exactly one mode flag:
      - ``--verify-only``: read-only check that ``posts``, the three geo columns,
        and a valid ``idx_posts_geo`` (``pg_index.indisvalid = true``) exist.
      - ``--apply --confirm-apply``: adds missing geo columns as
        ``DOUBLE PRECISION DEFAULT NULL`` (preserving any existing ``REAL``
        columns without table rewrites), drops any invalid/incomplete
        ``idx_posts_geo`` via ``DROP INDEX CONCURRENTLY IF EXISTS``, builds
        ``CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_posts_geo``, and verifies
        ``pg_index.indisvalid = true``.

Exit codes:
  * 0: Verification or migration succeeded and ``idx_posts_geo`` is valid.
  * 1: Verification failed, database mismatch, lock/migration error, or invalid index.
  * 2: Invalid CLI arguments, missing safety confirmation, or missing DSN env var.
"""

import argparse
import ipaddress
import json
import os
import sys
import time
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

GEO_COLUMNS = ("location_lat", "location_lon", "location_accuracy")
INDEX_NAME = "idx_posts_geo"
INDEX_LOCK_KEY = 5423936712
SAFE_REMOTE_SSLMODES = frozenset({"require", "verify-ca", "verify-full"})


def _is_local_host(host: str) -> bool:
    if not host:
        return True
    s = host.strip()
    if not s or s.startswith("/") or s.startswith(".") or s.lower() == "localhost":
        return True
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    try:
        return ipaddress.ip_address(s).is_loopback
    except ValueError:
        return False


def enforce_secure_postgres_dsn(dsn: str) -> str:
    """Require SSL/TLS (at least sslmode=require) for non-local PostgreSQL hosts."""
    if not dsn or not isinstance(dsn, str):
        raise ValueError("PostgreSQL DSN must be a non-empty string")
    stripped = dsn.strip()
    if not (stripped.startswith("postgresql://") or stripped.startswith("postgres://")):
        raise ValueError("DSN must use postgresql:// or postgres:// scheme")

    parts = urlsplit(stripped)
    qs = parse_qs(parts.query, keep_blank_values=True)
    host_list = qs.get("host") or ([parts.hostname] if parts.hostname else [])
    is_local = all(_is_local_host(h) for h in host_list) if host_list else True
    if not is_local:
        current_modes = [m.strip().lower() for m in qs.get("sslmode", []) if m.strip()]
        if not current_modes or current_modes[-1] not in SAFE_REMOTE_SSLMODES:
            qs["sslmode"] = ["require"]
            flat_params = []
            for key, values in qs.items():
                for val in values:
                    flat_params.append((key, val))
            parts = parts._replace(query=urlencode(flat_params))
            return urlunsplit(parts)
    return stripped


def redact_dsn(dsn: str) -> str:
    """Return a display-safe DSN without password/userinfo credentials."""
    try:
        parts = urlsplit(dsn)
        host = parts.hostname or "unix-socket"
        port = f":{parts.port}" if parts.port else ""
        db_name = (parts.path or "").lstrip("/") or "(default)"
        return f"{parts.scheme}://{host}{port}/{db_name}"
    except Exception:
        return "postgresql://<redacted>"


def _connect_postgres(secure_dsn: str):
    import psycopg2
    return psycopg2.connect(secure_dsn)


def _fetch_geo_state(cur):
    cur.execute("SELECT current_database(), current_schema()")
    db_name, schema_name = cur.fetchone()

    cur.execute(
        """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = current_schema() AND table_name = 'posts'
        LIMIT 1
        """
    )
    has_posts = cur.fetchone() is not None

    cur.execute(
        """
        SELECT column_name, data_type
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'posts'
          AND column_name IN ('location_lat', 'location_lon', 'location_accuracy')
        ORDER BY column_name
        """
    )
    col_types = {row[0]: row[1] for row in cur.fetchall()}

    cur.execute(
        """
        SELECT i.indisvalid
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_class t ON t.oid = i.indrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = current_schema()
          AND t.relname = 'posts'
          AND c.relname = %s
        LIMIT 1
        """,
        (INDEX_NAME,),
    )
    idx_row = cur.fetchone()
    index_valid = None if idx_row is None else bool(idx_row[0])

    return {
        "database": db_name,
        "schema": schema_name,
        "has_posts_table": has_posts,
        "columns": col_types,
        "index_exists": index_valid is not None,
        "index_valid": index_valid,
    }


def run_migration(
    dsn: str,
    *,
    target_database: str,
    apply: bool = False,
    confirm_apply: bool = False,
    lock_timeout_ms: int = 5000,
    statement_timeout_ms: int = 0,
    connect_fn=None,
) -> dict:
    """Inspect or apply the concurrent idx_posts_geo migration safely.

    Never wraps ``CREATE INDEX CONCURRENTLY`` in a transaction block. Validates
    ``current_database() == target_database`` before any inspection/DDL and
    verifies ``pg_index.indisvalid`` after completion.
    """
    if not target_database or not target_database.strip():
        raise ValueError("target_database is required")
    if apply and not confirm_apply:
        raise ValueError("confirm_apply=True is required when apply=True")

    secure_dsn = enforce_secure_postgres_dsn(dsn)
    connector = connect_fn or _connect_postgres
    t0 = time.monotonic()
    conn = connector(secure_dsn)
    advisory_locked = False
    actions = []
    try:
        # Autocommit is mandatory for CREATE INDEX CONCURRENTLY and DROP INDEX CONCURRENTLY.
        conn.autocommit = True
        cur = conn.cursor()
        try:
            state = _fetch_geo_state(cur)
            if state["database"] != target_database:
                raise RuntimeError(
                    f"Target database mismatch: connected to {state['database']!r}, "
                    f"expected {target_database!r}"
                )
            if not state["has_posts_table"]:
                raise RuntimeError(
                    f"Required table 'posts' does not exist in schema {state['schema']!r}"
                )

            missing_cols = [c for c in GEO_COLUMNS if c not in state["columns"]]
            if not apply:
                valid = (not missing_cols) and (state["index_valid"] is True)
                result = {
                    "mode": "verify_only",
                    "ok": valid,
                    "database": state["database"],
                    "schema": state["schema"],
                    "columns": state["columns"],
                    "missing_columns": missing_cols,
                    "index": INDEX_NAME,
                    "index_exists": state["index_exists"],
                    "index_valid": state["index_valid"],
                    "actions": [],
                    "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
                }
                if not valid:
                    reasons = []
                    if missing_cols:
                        reasons.append(f"missing columns {missing_cols}")
                    if state["index_valid"] is None:
                        reasons.append(f"index {INDEX_NAME} does not exist")
                    elif state["index_valid"] is False:
                        reasons.append(f"index {INDEX_NAME} exists but is INVALID (indisvalid=false)")
                    result["error"] = "; ".join(reasons)
                return result

            # Prevent two operators/runs from colliding on concurrent index DDL.
            cur.execute("SELECT pg_try_advisory_lock(%s)", (INDEX_LOCK_KEY,))
            if not bool(cur.fetchone()[0]):
                raise RuntimeError(
                    f"Another migration already holds advisory lock {INDEX_LOCK_KEY}"
                )
            advisory_locked = True

            if lock_timeout_ms and int(lock_timeout_ms) > 0:
                cur.execute(f"SET lock_timeout = '{int(lock_timeout_ms)}ms'")
            if statement_timeout_ms and int(statement_timeout_ms) > 0:
                cur.execute(f"SET statement_timeout = '{int(statement_timeout_ms)}ms'")

            # Add only missing columns; preserve existing REAL columns without heap rewrite.
            state = _fetch_geo_state(cur)
            missing_cols = [c for c in GEO_COLUMNS if c not in state["columns"]]
            for col in missing_cols:
                cur.execute(
                    f"ALTER TABLE posts ADD COLUMN IF NOT EXISTS {col} DOUBLE PRECISION DEFAULT NULL"
                )
                actions.append(f"added_column:{col}")

            state = _fetch_geo_state(cur)
            if state["index_valid"] is False:
                cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX_NAME}")
                actions.append(f"dropped_invalid_index:{INDEX_NAME}")
                state = _fetch_geo_state(cur)

            if state["index_valid"] is not True:
                cur.execute(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX_NAME} "
                    "ON posts (location_lat, location_lon)"
                )
                actions.append(f"created_index_concurrently:{INDEX_NAME}")

            final_state = _fetch_geo_state(cur)
            final_missing = [c for c in GEO_COLUMNS if c not in final_state["columns"]]
            if final_missing or final_state["index_valid"] is not True:
                raise RuntimeError(
                    f"Post-migration verification failed: missing_columns={final_missing}, "
                    f"index_valid={final_state['index_valid']!r}"
                )

            return {
                "mode": "apply",
                "ok": True,
                "database": final_state["database"],
                "schema": final_state["schema"],
                "columns": final_state["columns"],
                "missing_columns": [],
                "index": INDEX_NAME,
                "index_exists": final_state["index_exists"],
                "index_valid": final_state["index_valid"],
                "actions": actions or ["already_valid_noop"],
                "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
            }
        finally:
            if advisory_locked:
                try:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (INDEX_LOCK_KEY,))
                except Exception:
                    pass
            try:
                cur.close()
            except Exception:
                pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely verify or create idx_posts_geo CONCURRENTLY on PostgreSQL."
    )
    parser.add_argument(
        "--dsn-env",
        default="DATABASE_URL",
        help="Environment variable holding the PostgreSQL DSN (default: DATABASE_URL).",
    )
    parser.add_argument(
        "--target-database",
        required=True,
        help="Exact expected PostgreSQL database name (current_database()) safety check.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--verify-only",
        action="store_true",
        help="Read-only inspection of posts geo columns and idx_posts_geo validity.",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Create missing columns / idx_posts_geo CONCURRENTLY (requires --confirm-apply).",
    )
    parser.add_argument(
        "--confirm-apply",
        action="store_true",
        help="Explicit acknowledgement required with --apply to run DDL.",
    )
    parser.add_argument(
        "--lock-timeout-ms",
        type=int,
        default=5000,
        help="PostgreSQL lock_timeout in ms for DDL metadata acquisition (default: 5000).",
    )
    parser.add_argument(
        "--statement-timeout-ms",
        type=int,
        default=0,
        help="Optional PostgreSQL statement_timeout in ms (default: 0 = disabled).",
    )
    return parser


def main(argv=None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code != 0 else EXIT_OK

    if args.apply and not args.confirm_apply:
        print(
            "ERROR: --apply requires explicit --confirm-apply safety flag.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    env_name = (args.dsn_env or "").strip()
    if not env_name:
        print("ERROR: --dsn-env cannot be empty.", file=sys.stderr)
        return EXIT_USAGE

    dsn = (os.environ.get(env_name) or "").strip()
    if not dsn:
        print(
            f"ERROR: Environment variable {env_name!r} is unset or empty.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    try:
        result = run_migration(
            dsn,
            target_database=args.target_database,
            apply=bool(args.apply),
            confirm_apply=bool(args.confirm_apply),
            lock_timeout_ms=args.lock_timeout_ms,
            statement_timeout_ms=args.statement_timeout_ms,
        )
    except Exception as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "target": redact_dsn(dsn),
                    "error": str(exc),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return EXIT_FAILED

    result["target"] = redact_dsn(dsn)
    print(json.dumps(result, sort_keys=True))
    return EXIT_OK if result.get("ok") else EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
