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
           --target-database <expected_db_name> \\
           --target-host <expected_db_host> \\
           --apply --confirm-apply
  3. Re-verify index validity (read-only):
       DATABASE_URL="<postgres-dsn>" python3 scripts/migrate_posts_geo_index.py \\
           --target-database <expected_db_name> \\
           --target-host <expected_db_host> \\
           --verify-only
  4. Deploy the application only after step 3 exits 0 and reports ``ok=true, index_valid=true``.
  5. Monitor application startup logs, database locks, and Nearby queries.

Required environment / arguments:
  * ``--dsn-env`` (default: ``DATABASE_URL``): environment variable containing
    the PostgreSQL connection URI. Credentials are never printed or logged.
  * ``--target-database``: exact PostgreSQL ``current_database()`` name that the
    connection must match before any inspection or DDL proceeds.
  * ``--target-host`` (required with ``--apply``; verified in ``--verify-only``
    when provided): expected PostgreSQL server host (or ``host:port`` / local
    Unix socket directory) verified independently against the connected server.
  * ``--target-port`` (optional): expected PostgreSQL TCP/server port.
  * Exactly one mode flag:
      - ``--verify-only``: read-only check that ``posts``, the geo columns,
        and a valid ``idx_posts_geo`` (``pg_index.indisvalid = true``) exist.
      - ``--apply --confirm-apply``: adds missing geo columns (preserving any
        existing ``REAL`` columns without table rewrites), drops any invalid
        ``idx_posts_geo`` via ``DROP INDEX CONCURRENTLY IF EXISTS``, builds
        ``CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_posts_geo``, and verifies
        ``pg_index.indisvalid = true``.

Exit codes:
  * 0: Verification or migration succeeded and ``idx_posts_geo`` is valid.
  * 1: Verification failed, database/server mismatch, unavailable server
       identity, lock/migration error, or invalid index.
  * 2: Invalid CLI arguments, missing safety confirmation, or missing DSN env var.
"""

import argparse
import ipaddress
import json
import os
import re
import socket
import sys
import time
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

GEO_COLUMN_DEFS = (
    ("location_lat", "DOUBLE PRECISION DEFAULT NULL"),
    ("location_lon", "DOUBLE PRECISION DEFAULT NULL"),
    ("location_accuracy", "DOUBLE PRECISION DEFAULT NULL"),
    ("location_geo_status", "TEXT DEFAULT ''"),
)
GEO_COLUMNS = tuple(name for name, _ in GEO_COLUMN_DEFS)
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


def _is_effective_local(host: str | None, hostaddr: str | None) -> bool:
    h = (host or "").strip()
    ha = (hostaddr or "").strip()
    if not h and not ha:
        return True
    if h and not _is_local_host(h):
        return False
    if ha and not _is_local_host(ha):
        return False
    return True


def _is_url_dsn(dsn: str) -> bool:
    s = dsn.strip()
    sl = s.lower()
    if sl.startswith("postgresql://") or sl.startswith("postgres://"):
        return True
    if "://" in s:
        prefix = s.split("://", 1)[0]
        if " " not in prefix and "=" not in prefix:
            return True
    return False


def _parse_kv_conninfo(dsn: str) -> list[tuple[str, str]]:
    tokens = []
    i = 0
    n = len(dsn)
    while i < n:
        while i < n and dsn[i].isspace():
            i += 1
        if i >= n:
            break
        eq = dsn.find("=", i)
        if eq <= i:
            raise ValueError("Invalid PostgreSQL conninfo syntax")
        key = dsn[i:eq].strip()
        i = eq + 1
        while i < n and dsn[i].isspace():
            i += 1
        if i < n and dsn[i] == "'":
            i += 1
            buf = []
            while i < n:
                ch = dsn[i]
                if ch == "\\" and i + 1 < n:
                    buf.append(dsn[i + 1])
                    i += 2
                elif ch == "'":
                    i += 1
                    break
                else:
                    buf.append(ch)
                    i += 1
            val = "".join(buf)
        else:
            start = i
            while i < n and not dsn[i].isspace():
                i += 1
            val = dsn[start:i]
        tokens.append((key, val))
    return tokens


def enforce_secure_postgres_dsn(dsn: str) -> str:
    """Require SSL/TLS (at least sslmode=require) for non-local PostgreSQL hosts."""
    if not dsn or not isinstance(dsn, str):
        raise ValueError("PostgreSQL DSN must be a non-empty string")
    stripped = dsn.strip()
    if not stripped:
        raise ValueError("PostgreSQL DSN must be a non-empty string")

    if _is_url_dsn(stripped):
        parts = urlsplit(stripped)
        if parts.scheme.lower() not in ("postgresql", "postgres"):
            raise ValueError("DSN must use postgresql:// or postgres:// scheme")
        query_params = parse_qsl(parts.query, keep_blank_values=True)
        qdict = {}
        for k, v in query_params:
            qdict[k] = v
        raw_host = parts.hostname or (qdict.get("host") or "").strip() or None
        raw_hostaddr = (qdict.get("hostaddr") or "").strip() or None
        is_local = _is_effective_local(raw_host, raw_hostaddr)
        if not is_local:
            current_modes = [v.strip().lower() for k, v in query_params if k == "sslmode" and v.strip()]
            if not current_modes or current_modes[-1] not in SAFE_REMOTE_SSLMODES:
                other = [(k, v) for k, v in query_params if k != "sslmode"]
                other.append(("sslmode", "require"))
                parts = parts._replace(query=urlencode(other))
                return urlunsplit(parts)
        return stripped

    # Key=value libpq conninfo DSN
    if "=" in stripped:
        kv = _parse_kv_conninfo(stripped)
        kv_dict = dict(kv)
        raw_host = (kv_dict.get("host") or "").strip() or None
        raw_hostaddr = (kv_dict.get("hostaddr") or "").strip() or None
        if not _is_effective_local(raw_host, raw_hostaddr):
            current_modes = [v.strip().lower() for k, v in kv if k == "sslmode" and v.strip()]
            if not current_modes or current_modes[-1] not in SAFE_REMOTE_SSLMODES:
                filtered = [(k, v) for k, v in kv if k != "sslmode"]
                filtered.append(("sslmode", "require"))
                def _fmt(k, v):
                    escaped = v.replace("\\", "\\\\").replace("'", "\\'")
                    return f"{k}='{escaped}'" if (not v or any(c.isspace() or c in "'\\" for c in v)) else f"{k}={v}"
                return " ".join(_fmt(k, v) for k, v in filtered)
        return stripped

    raise ValueError("DSN must use postgresql://, postgres://, or libpq key=value format")


def redact_dsn(dsn: str) -> str:
    """Return a display-safe DSN without password/userinfo credentials."""
    try:
        if _is_url_dsn(dsn):
            parts = urlsplit(dsn)
            host = parts.hostname or "unix-socket"
            port = f":{parts.port}" if parts.port else ""
            db_name = (parts.path or "").lstrip("/") or "(default)"
            return f"{parts.scheme.lower()}://{host}{port}/{db_name}"
        kv_dict = dict(_parse_kv_conninfo(dsn))
        host = kv_dict.get("hostaddr") or kv_dict.get("host") or "unix-socket"
        port = f":{kv_dict['port']}" if kv_dict.get("port") else ""
        db_name = kv_dict.get("dbname") or "(default)"
        return f"postgresql://{host}{port}/{db_name}"
    except Exception:
        return "postgresql://<redacted>"


def _connect_postgres(secure_dsn: str):
    import psycopg2
    return psycopg2.connect(secure_dsn)


def _fetch_geo_state(cur):
    cur.execute(
        "SELECT current_database(), current_schema(), "
        "host(inet_server_addr()), inet_server_port(), "
        "pg_catalog.current_setting('unix_socket_directories', true), "
        "pg_catalog.current_setting('port', true)"
    )
    (
        db_name,
        schema_name,
        server_addr,
        server_port,
        unix_socket_dirs,
        setting_port,
    ) = cur.fetchone()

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
          AND column_name IN ('location_lat', 'location_lon', 'location_accuracy', 'location_geo_status')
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
        "server_addr": server_addr,
        "server_port": server_port,
        "unix_socket_directories": unix_socket_dirs,
        "setting_port": setting_port,
        "has_posts_table": has_posts,
        "columns": col_types,
        "index_exists": index_valid is not None,
        "index_valid": index_valid,
    }


def _parse_ip_literal(value: str):
    if not value:
        return None
    cleaned = value.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    cleaned = cleaned.split("%", 1)[0]
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        return None


def _parse_target_endpoint(target_host: str | None, target_port: int | None):
    raw_host = (target_host or "").strip()
    parsed_port = None
    if not raw_host:
        return "", int(target_port) if target_port is not None else None

    if raw_host.startswith("/") or raw_host.startswith("."):
        host_part = raw_host
    elif raw_host.startswith("["):
        end_bracket = raw_host.find("]")
        if end_bracket <= 1:
            raise ValueError(f"Invalid IPv6 target host specification: {raw_host!r}")
        host_part = raw_host[1:end_bracket].strip()
        rest = raw_host[end_bracket + 1 :].strip()
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                raise ValueError(f"Invalid port suffix in target host specification: {raw_host!r}")
            parsed_port = int(rest[1:])
    elif _parse_ip_literal(raw_host) is not None:
        host_part = raw_host
    elif raw_host.count(":") == 1:
        host_part, port_str = raw_host.split(":", 1)
        host_part = host_part.strip()
        if not port_str.isdigit():
            raise ValueError(f"Invalid port suffix in target host specification: {raw_host!r}")
        parsed_port = int(port_str)
    elif ":" in raw_host:
        raise ValueError(f"Ambiguous or invalid target host specification: {raw_host!r}")
    else:
        host_part = raw_host

    if not host_part:
        raise ValueError("target_host cannot be empty")
    if parsed_port is not None and not (1 <= parsed_port <= 65535):
        raise ValueError(f"Invalid port in target_host: {parsed_port}")
    if target_port is not None:
        if not (1 <= int(target_port) <= 65535):
            raise ValueError(f"Invalid target_port: {target_port}")
        if parsed_port is not None and parsed_port != int(target_port):
            raise ValueError(
                f"Conflicting ports: target_host specifies {parsed_port}, "
                f"target_port specifies {int(target_port)}"
            )
        effective_port = int(target_port)
    else:
        effective_port = parsed_port
    return host_part, effective_port


def _extract_conn_endpoint(conn, secure_dsn: str) -> dict:
    host = ""
    hostaddr = ""
    port = ""
    getter = getattr(conn, "get_dsn_parameters", None)
    if callable(getter):
        try:
            params = getter() or {}
            host = str(params.get("host") or "").strip()
            hostaddr = str(params.get("hostaddr") or "").strip()
            port = str(params.get("port") or "").strip()
        except Exception:
            pass
    if not host and not hostaddr:
        if _is_url_dsn(secure_dsn):
            parts = urlsplit(secure_dsn)
            qs = parse_qs(parts.query, keep_blank_values=True)
            q_host = [h.strip() for h in qs.get("host", []) if h.strip()]
            q_hostaddr = [h.strip() for h in qs.get("hostaddr", []) if h.strip()]
            q_port = [p.strip() for p in qs.get("port", []) if p.strip()]
            host = (q_host[-1] if q_host else (parts.hostname or "")).strip()
            hostaddr = (q_hostaddr[-1] if q_hostaddr else "").strip()
            port = (q_port[-1] if q_port else (str(parts.port) if parts.port else "")).strip()
        else:
            try:
                kv = dict(_parse_kv_conninfo(secure_dsn))
                host = str(kv.get("host") or "").strip()
                hostaddr = str(kv.get("hostaddr") or "").strip()
                port = str(kv.get("port") or "").strip()
            except Exception:
                pass
    return {"host": host, "hostaddr": hostaddr, "port": port}


def _default_resolve_host_ips(hostname: str) -> set:
    infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    ips = set()
    for info in infos:
        sockaddr = info[4]
        if sockaddr and sockaddr[0]:
            ip_obj = _parse_ip_literal(str(sockaddr[0]))
            if ip_obj is not None:
                ips.add(ip_obj)
    return ips


def _verify_target_identity(
    state: dict,
    conn_endpoint: dict,
    *,
    target_database: str,
    target_host: str | None,
    target_port: int | None,
    require_host: bool,
    resolve_fn=None,
) -> dict:
    actual_db = state.get("database")
    if not actual_db:
        raise RuntimeError("Target database identity unavailable from PostgreSQL server")
    if actual_db != target_database:
        raise RuntimeError(
            f"Target database mismatch: connected to {actual_db!r}, "
            f"expected {target_database!r}"
        )

    expected_host, expected_port = _parse_target_endpoint(target_host, target_port)
    if require_host and not expected_host:
        raise RuntimeError("target_host is required for apply mode")

    server_addr_raw = state.get("server_addr")
    server_port_raw = state.get("server_port")
    transport = "tcp" if server_addr_raw is not None else "unix"

    if expected_host:
        resolver = resolve_fn or _default_resolve_host_ips
        conn_host = (conn_endpoint.get("host") or "").strip()
        conn_hostaddr = (conn_endpoint.get("hostaddr") or "").strip()
        conn_port = (conn_endpoint.get("port") or "").strip()

        if expected_host.startswith("/") or expected_host.startswith("."):
            if server_addr_raw is not None or server_port_raw is not None:
                raise RuntimeError(
                    "Target server identity mismatch: expected Unix socket directory "
                    f"{expected_host!r}, but connection uses TCP {server_addr_raw}:{server_port_raw}"
                )
            raw_dirs = (state.get("unix_socket_directories") or "").strip()
            if not raw_dirs:
                raise RuntimeError("Target server Unix socket identity unavailable (unix_socket_directories empty)")
            expected_real = os.path.realpath(expected_host)
            actual_dirs = [os.path.realpath(d.strip()) for d in raw_dirs.split(",") if d.strip()]
            if expected_real not in actual_dirs:
                raise RuntimeError(
                    f"Target server socket mismatch: connected server unix_socket_directories={actual_dirs!r}, "
                    f"expected {expected_real!r}"
                )
            if not conn_host or not (conn_host.startswith("/") or conn_host.startswith(".")):
                raise RuntimeError(
                    "Target client connection host unavailable or not a Unix socket path"
                )
            if os.path.realpath(conn_host) != expected_real:
                raise RuntimeError(
                    f"Client connection socket mismatch: connected host={conn_host!r}, expected {expected_host!r}"
                )
            setting_port = state.get("setting_port")
            if not setting_port or not str(setting_port).strip().isdigit():
                raise RuntimeError("Target server port identity unavailable")
            actual_port = int(str(setting_port).strip())
            if expected_port is not None and actual_port != expected_port:
                raise RuntimeError(
                    f"Target server port mismatch: connected server port={actual_port}, expected {expected_port}"
                )
            if conn_port and conn_port.isdigit() and int(conn_port) != actual_port:
                raise RuntimeError(
                    f"Client/server port mismatch: client port={conn_port}, server port={actual_port}"
                )
            return {
                "transport": "unix",
                "server_host": expected_real,
                "server_port": actual_port,
            }

        # TCP endpoint verification against both SQL inet_server_addr()/inet_server_port()
        # and active libpq connection parameters.
        if server_addr_raw is None or server_port_raw is None:
            raise RuntimeError(
                f"Target server TCP identity unavailable for expected host {expected_host!r} "
                "(connected over Unix socket or inet_server_addr() unavailable)"
            )
        actual_ip = _parse_ip_literal(str(server_addr_raw))
        if actual_ip is None:
            raise RuntimeError(f"Unparseable server address from PostgreSQL: {server_addr_raw!r}")
        actual_port = int(server_port_raw)

        if expected_port is not None and actual_port != expected_port:
            raise RuntimeError(
                f"Target server port mismatch: connected server port={actual_port}, expected {expected_port}"
            )
        if conn_port and conn_port.isdigit() and int(conn_port) != actual_port:
            raise RuntimeError(
                f"Client/server port mismatch: client port={conn_port}, server port={actual_port}"
            )

        effective_conn_peer = conn_hostaddr or conn_host
        if not effective_conn_peer:
            raise RuntimeError("Client connection host identity unavailable")

        expected_ip = _parse_ip_literal(expected_host)
        if expected_ip is not None:
            if actual_ip != expected_ip:
                raise RuntimeError(
                    f"Target server IP mismatch: connected server inet_server_addr={str(actual_ip)!r}, "
                    f"expected {str(expected_ip)!r}"
                )
            conn_ip = _parse_ip_literal(effective_conn_peer)
            if conn_ip is not None:
                if conn_ip != expected_ip:
                    raise RuntimeError(
                        f"Client connection IP mismatch: connected to {str(conn_ip)!r}, "
                        f"expected {str(expected_ip)!r}"
                    )
            else:
                try:
                    resolved_conn_ips = resolver(effective_conn_peer)
                except OSError as exc:
                    raise RuntimeError(
                        f"Failed to verify connected host {effective_conn_peer!r} against {str(expected_ip)!r}: {exc}"
                    ) from exc
                if expected_ip not in resolved_conn_ips:
                    raise RuntimeError(
                        f"Client connection host {effective_conn_peer!r} does not resolve to {str(expected_ip)!r}"
                    )
        else:
            if not conn_host or conn_host.startswith("/") or conn_host.startswith("."):
                raise RuntimeError(
                    f"Target host mismatch: expected hostname {expected_host!r}, "
                    f"client connected to {conn_host or '<empty>'!r}"
                )
            if conn_host.lower() != expected_host.lower():
                raise RuntimeError(
                    f"Target host mismatch: connected host={conn_host!r}, expected {expected_host!r}"
                )
            try:
                resolved_ips = resolver(expected_host)
            except OSError as exc:
                raise RuntimeError(
                    f"Target server identity unavailable: failed resolving expected host {expected_host!r}: {exc}"
                ) from exc
            if not resolved_ips:
                raise RuntimeError(
                    f"Target server identity unavailable: no addresses resolved for {expected_host!r}"
                )
            if actual_ip not in resolved_ips:
                raise RuntimeError(
                    f"Target server IP mismatch: connected server inet_server_addr={str(actual_ip)!r} "
                    f"does not match resolved addresses for {expected_host!r}"
                )
            if conn_hostaddr:
                conn_addr_ip = _parse_ip_literal(conn_hostaddr)
                if conn_addr_ip is None or conn_addr_ip != actual_ip:
                    raise RuntimeError(
                        f"Client hostaddr mismatch: hostaddr={conn_hostaddr!r}, server={str(actual_ip)!r}"
                    )

        return {
            "transport": "tcp",
            "server_host": expected_host,
            "server_addr": str(actual_ip),
            "server_port": actual_port,
        }

    # Optional port-only check during --verify-only without --target-host
    raw_port = server_port_raw if server_port_raw is not None else state.get("setting_port")
    if expected_port is not None:
        if raw_port is None or not str(raw_port).strip().isdigit():
            raise RuntimeError("Target server port identity unavailable")
        if int(str(raw_port).strip()) != expected_port:
            raise RuntimeError(
                f"Target server port mismatch: connected server port={int(str(raw_port).strip())}, "
                f"expected {expected_port}"
            )
    return {
        "transport": transport,
        "server_host": str(server_addr_raw) if server_addr_raw else (conn_endpoint.get("host") or "unix-socket"),
        "server_port": int(str(raw_port).strip()) if raw_port is not None and str(raw_port).strip().isdigit() else None,
    }


def run_migration(
    dsn: str,
    *,
    target_database: str,
    target_host: str | None = None,
    target_port: int | None = None,
    apply: bool = False,
    confirm_apply: bool = False,
    lock_timeout_ms: int = 5000,
    statement_timeout_ms: int = 0,
    connect_fn=None,
    resolve_fn=None,
) -> dict:
    """Inspect or apply the concurrent idx_posts_geo migration safely.

    Never wraps ``CREATE INDEX CONCURRENTLY`` in a transaction block. Validates
    ``current_database() == target_database`` and independently verifies the
    connected PostgreSQL server endpoint (host/IP/socket and port) against
    ``target_host`` before any DDL, and verifies ``pg_index.indisvalid`` after
    completion.
    """
    if not target_database or not target_database.strip():
        raise ValueError("target_database is required")
    if apply and not confirm_apply:
        raise ValueError("confirm_apply=True is required when apply=True")
    if apply and (not target_host or not target_host.strip()):
        raise ValueError("target_host is required when apply=True")

    secure_dsn = enforce_secure_postgres_dsn(dsn)
    connector = connect_fn or _connect_postgres
    t0 = time.monotonic()
    conn = connector(secure_dsn)
    advisory_locked = False
    actions = []
    try:
        # Autocommit is mandatory for CREATE INDEX CONCURRENTLY and DROP INDEX CONCURRENTLY.
        conn.autocommit = True
        conn_endpoint = _extract_conn_endpoint(conn, secure_dsn)
        cur = conn.cursor()
        try:
            state = _fetch_geo_state(cur)
            identity = _verify_target_identity(
                state,
                conn_endpoint,
                target_database=target_database,
                target_host=target_host,
                target_port=target_port,
                require_host=bool(apply),
                resolve_fn=resolve_fn,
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
                    "server": identity,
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
            for col, col_def in GEO_COLUMN_DEFS:
                if col not in state["columns"]:
                    cur.execute(
                        f"ALTER TABLE posts ADD COLUMN IF NOT EXISTS {col} {col_def}"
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
                "server": identity,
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
    parser.add_argument(
        "--target-host",
        default="",
        help=(
            "Expected PostgreSQL server host (or host:port / Unix socket dir), "
            "verified independently against the connected server (required for --apply)."
        ),
    )
    parser.add_argument(
        "--target-port",
        type=int,
        default=None,
        help="Optional expected PostgreSQL server port safety check.",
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
        help="Create missing columns / idx_posts_geo CONCURRENTLY (requires --target-host and --confirm-apply).",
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
    if args.apply and not (args.target_host or "").strip():
        print(
            "ERROR: --apply requires explicit --target-host safety flag.",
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
            target_host=(args.target_host or "").strip() or None,
            target_port=args.target_port,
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
