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
import shlex
import socket
import sys
import time
from urllib.parse import quote, unquote, urlencode, urlsplit, urlunsplit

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
VALID_SSLMODES = frozenset({"disable", "allow", "prefer", "require", "verify-ca", "verify-full"})
STRONG_SSLMODE_PRECEDENCE = ("verify-full", "verify-ca", "require")
MIN_PROXIED_TLS_VERSION = (1, 2)
_NEON_ENDPOINT_RE = re.compile(r"^ep-[a-z0-9-]+$")
_ENDPOINT_VALUE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_OPTIONS_ENDPOINT_RE = re.compile(
    r"(?:^|\s)(?:--endpoint=|-c\s*endpoint=|endpoint=)([^\s]*)",
    re.IGNORECASE,
)
_TLS_VERSION_RE = re.compile(r"^TLSv(\d+)(?:\.(\d+))?$")
_INVALID_PCT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_SAFE_SQLSTATE_RE = re.compile(r"^[0-9A-Z]{5}$")
_LIBPQ_SUPPORTED_PARAMS = frozenset({
    "application_name",
    "channel_binding",
    "client_encoding",
    "connect_timeout",
    "dbname",
    "fallback_application_name",
    "gssdelegation",
    "gssencmode",
    "gsslib",
    "host",
    "hostaddr",
    "keepalives",
    "keepalives_count",
    "keepalives_idle",
    "keepalives_interval",
    "krbsrvname",
    "load_balance_hosts",
    "oauth_client_id",
    "oauth_client_secret",
    "oauth_issuer",
    "oauth_scope",
    "options",
    "passfile",
    "password",
    "port",
    "replication",
    "require_auth",
    "requirepeer",
    "requiressl",
    "service",
    "servicefile",
    "ssl_max_protocol_version",
    "ssl_min_protocol_version",
    "sslcert",
    "sslcertmode",
    "sslcompression",
    "sslcrl",
    "sslcrldir",
    "sslkey",
    "sslmode",
    "sslnegotiation",
    "sslpassword",
    "sslrootcert",
    "sslsni",
    "target_session_attrs",
    "tcp_user_timeout",
    "user",
})
_QUERY_AT_VALUE_PARAMS = frozenset({"user", "password", "options", "application_name"})


class _MigrationValueError(ValueError):
    """Credential-safe validation error raised by migration helpers."""


class _MigrationRuntimeError(RuntimeError):
    """Credential-safe runtime/identity error raised by migration helpers."""


def _sanitize_cli_error(exc: Exception) -> str:
    """Return a credential-safe error description for CLI stderr JSON output.

    Never emits raw ``str(exc)`` from external drivers (e.g. psycopg2/libpq),
    socket/DNS errors, or unexpected exceptions.
    """
    if isinstance(exc, (_MigrationValueError, _MigrationRuntimeError)):
        return str(exc)

    exc_type = type(exc).__name__
    pgcode_raw = getattr(exc, "pgcode", None)
    pgcode = pgcode_raw.strip().upper() if isinstance(pgcode_raw, str) else ""
    sqlstate_suffix = f", sqlstate={pgcode}" if _SAFE_SQLSTATE_RE.match(pgcode) else ""

    raw_msg = str(exc).lower()
    if any(tok in raw_msg for tok in ("verify-full", "certificate", "sslrootcert", "ssl", "tls")):
        return f"PostgreSQL TLS/certificate verification failed ({exc_type}{sqlstate_suffix})"
    if pgcode in {"28P01", "28000"} or "authentication failed" in raw_msg or ("role " in raw_msg and "does not exist" in raw_msg):
        return f"PostgreSQL authentication failed ({exc_type}{sqlstate_suffix})"
    if pgcode == "3D000" or ("database" in raw_msg and "does not exist" in raw_msg):
        return f"Target PostgreSQL database does not exist ({exc_type}{sqlstate_suffix})"
    if any(tok in raw_msg for tok in ("invalid dsn", "invalid connection option", "percent-encoded", "conninfo", "missing \"=\"")):
        return f"Invalid PostgreSQL connection string rejected by PostgreSQL client ({exc_type}{sqlstate_suffix})"
    if "could not translate host name" in raw_msg:
        return f"PostgreSQL host name resolution failed ({exc_type}{sqlstate_suffix})"
    if any(tok in raw_msg for tok in ("could not connect", "connection refused", "timed out", "timeout", "no such file or directory")):
        return f"PostgreSQL network or Unix socket connection failed ({exc_type}{sqlstate_suffix})"
    if isinstance(exc, OSError):
        return f"System I/O or network failure during migration ({exc_type})"
    return f"PostgreSQL migration failed ({exc_type}{sqlstate_suffix})"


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


def _split_host_list(spec: str | None) -> list[str]:
    if not spec or not spec.strip():
        return []
    return [part.strip() for part in spec.split(",") if part.strip()]


def _is_effective_local(host: str | None, hostaddr: str | None) -> bool:
    raw_host = (host or "").strip()
    raw_ha = (hostaddr or "").strip()
    if not raw_host and not raw_ha:
        return True
    if raw_host:
        entries = _split_host_list(raw_host)
        if not entries or any(not _is_local_host(h) for h in entries):
            return False
    if raw_ha:
        ha_entries = _split_host_list(raw_ha)
        if not ha_entries or any(not _is_local_host(ha) for ha in ha_entries):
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


def _is_malformed_url_like_dsn(dsn: str) -> bool:
    sl = dsn.strip().lower()
    if sl.startswith(("postgresql:", "postgres:")) and not sl.startswith(("postgresql://", "postgres://")):
        return True
    return False


def _parse_uri_port(raw_port: str) -> str:
    p = unquote(raw_port).strip()
    if not p or not p.isascii() or not p.isdigit():
        raise _MigrationValueError("Invalid port in PostgreSQL URI authority")
    port_num = int(p)
    if not (1 <= port_num <= 65535):
        raise _MigrationValueError("Out-of-range port in PostgreSQL URI authority")
    return p


def _parse_conninfo_port(raw_port: str) -> str:
    items = [part.strip() for part in raw_port.split(",")]
    if not items or any((not p) or (not p.isascii()) or (not p.isdigit()) or not (1 <= int(p) <= 65535) for p in items):
        raise _MigrationValueError("Invalid port in PostgreSQL connection parameters")
    return ",".join(items)


def _split_validated_uri(dsn: str):
    """Split and structurally validate a PostgreSQL URI before reading authority/query."""
    if any(ch in dsn for ch in ("\r", "\n", "\x00")) or "#" in dsn:
        raise _MigrationValueError("Malformed PostgreSQL URI (unsupported control characters or '#')")
    if _INVALID_PCT_RE.search(dsn):
        raise _MigrationValueError("Malformed PostgreSQL URI (invalid percent-encoding sequence)")
    try:
        parts = urlsplit(dsn)
    except ValueError:
        raise _MigrationValueError("Malformed PostgreSQL URI (invalid URL syntax)") from None
    if parts.scheme.lower() not in ("postgresql", "postgres"):
        raise _MigrationValueError("DSN must use postgresql:// or postgres:// scheme")
    if parts.fragment:
        raise _MigrationValueError("Malformed PostgreSQL URI (fragment not permitted)")
    if parts.path.startswith("//"):
        raise _MigrationValueError("Malformed PostgreSQL URI (excess leading slashes)")
    if "@" in parts.path:
        raise _MigrationValueError("Malformed PostgreSQL URI (unexpected '@' in path)")
    if parts.netloc.count("@") > 1:
        raise _MigrationValueError("Malformed PostgreSQL URI (unencoded '@' in authority)")
    return parts


def _parse_uri_authority(netloc: str) -> tuple[str, str]:
    """Parse URI authority (supporting multi-host host:port, bracketed IPv6, and %2F Unix sockets)."""
    if netloc.count("@") > 1:
        raise _MigrationValueError("Malformed PostgreSQL URI (unencoded '@' in authority)")
    host_part = netloc.rsplit("@", 1)[1] if "@" in netloc else netloc
    host_part = host_part.strip()
    if not host_part:
        return "", ""
    hosts = []
    ports = []
    for raw_item in host_part.split(","):
        item = raw_item.strip()
        if not item:
            raise _MigrationValueError("Empty host entry in PostgreSQL URI authority")
        if item.startswith("["):
            end_bracket = item.find("]")
            if end_bracket <= 1:
                raise _MigrationValueError("Invalid bracketed IPv6 host in PostgreSQL URI")
            h = unquote(item[1:end_bracket]).strip()
            if not h or any(ch.isspace() or ch in "/?#@[]" for ch in h):
                raise _MigrationValueError("Invalid IPv6 host in PostgreSQL URI authority")
            addr_part = h.split("%", 1)[0]
            if "%" in h and not h.split("%", 1)[1]:
                raise _MigrationValueError("Invalid IPv6 zone ID in PostgreSQL URI authority")
            try:
                ip_obj = ipaddress.ip_address(addr_part)
            except ValueError as exc:
                raise _MigrationValueError("Invalid bracketed IPv6 literal in PostgreSQL URI") from exc
            if not isinstance(ip_obj, ipaddress.IPv6Address):
                raise _MigrationValueError("Bracketed URI host must be an IPv6 literal")
            rest = item[end_bracket + 1 :].strip()
            if rest:
                if not rest.startswith(":"):
                    raise _MigrationValueError("Invalid host:port suffix in PostgreSQL URI")
                p = _parse_uri_port(rest[1:])
            else:
                p = ""
        elif ":" in item:
            if item.count(":") == 1:
                raw_h, raw_p = item.split(":", 1)
                h = unquote(raw_h).strip()
                p = _parse_uri_port(raw_p)
            elif _parse_ip_literal(item) is not None:
                h = item
                p = ""
            else:
                raise _MigrationValueError("Invalid host:port entry in PostgreSQL URI")
        else:
            h = unquote(item).strip()
            p = ""
        if any(ch.isspace() or ch in "?#@[]" for ch in h):
            raise _MigrationValueError("Invalid host character in PostgreSQL URI authority")
        if "/" in h and not (h.startswith("/") and len(h) > 1):
            raise _MigrationValueError("Invalid '/' in PostgreSQL URI host authority")
        hosts.append(h)
        ports.append(p)
    joined_ports = ",".join(ports) if any(ports) else ""
    return ",".join(hosts), joined_ports


def _parse_uri_query(query: str, *, authority_without_userinfo: bool = False) -> list[tuple[str, str]]:
    """Parse and validate PostgreSQL URI query string per RFC 3986 (preserve literal '+')."""
    if not query:
        return []
    out = []
    for segment in query.split("&"):
        if not segment:
            continue
        if "=" not in segment:
            raise _MigrationValueError("Malformed PostgreSQL URI query parameter (missing '=')")
        raw_k, raw_v = segment.split("=", 1)
        k = unquote(raw_k)
        v = unquote(raw_v)
        if k not in _LIBPQ_SUPPORTED_PARAMS:
            raise _MigrationValueError("Unsupported PostgreSQL URI query parameter")
        if "@" in k:
            raise _MigrationValueError("Malformed PostgreSQL URI query parameter key")
        if "@" in v:
            if k not in _QUERY_AT_VALUE_PARAMS:
                raise _MigrationValueError("Malformed PostgreSQL URI (unexpected '@' in query parameter)")
            if authority_without_userinfo and "/" in v.split("@", 1)[1]:
                raise _MigrationValueError("Malformed PostgreSQL URI (unexpected '@' in query parameter)")
        if k == "port" and v.strip():
            _parse_conninfo_port(v.strip())
        out.append((k, v))
    return out


def _resolve_sslmode(
    sslmode_values: list[str],
    *,
    is_local: bool,
    sslrootcert: str = "",
) -> str | None:
    """Validate all explicit sslmode values and return a single deduplicated mode."""
    cleaned = []
    for raw in sslmode_values:
        mode = raw.strip().lower()
        if mode not in VALID_SSLMODES:
            raise _MigrationValueError("Invalid PostgreSQL sslmode")
        cleaned.append(mode)

    if is_local:
        return cleaned[-1] if cleaned else None

    for candidate in STRONG_SSLMODE_PRECEDENCE:
        if candidate in cleaned:
            return candidate
    if (sslrootcert or "").strip().lower() == "system":
        return "verify-full"
    return "require"


def _parse_kv_conninfo(dsn: str) -> list[tuple[str, str]]:
    if any(ch in dsn for ch in ("\r", "\n", "\x00")):
        raise _MigrationValueError("Invalid PostgreSQL conninfo syntax: unsupported control characters")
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
            raise _MigrationValueError("Invalid PostgreSQL conninfo syntax")
        key = dsn[i:eq].strip()
        if not key or any(c.isspace() for c in key):
            raise _MigrationValueError("Invalid PostgreSQL conninfo key")
        if key not in _LIBPQ_SUPPORTED_PARAMS:
            raise _MigrationValueError("Unsupported PostgreSQL conninfo parameter")
        i = eq + 1
        while i < n and dsn[i].isspace():
            i += 1
        if i < n and dsn[i] == "'":
            i += 1
            buf = []
            closed = False
            while i < n:
                ch = dsn[i]
                if ch == "\\":
                    if i + 1 >= n:
                        raise _MigrationValueError("Invalid PostgreSQL conninfo syntax: trailing backslash")
                    buf.append(dsn[i + 1])
                    i += 2
                elif ch == "'":
                    i += 1
                    closed = True
                    break
                else:
                    buf.append(ch)
                    i += 1
            if not closed:
                raise _MigrationValueError("Invalid PostgreSQL conninfo syntax: unterminated quoted value")
            val = "".join(buf)
        else:
            buf = []
            while i < n and not dsn[i].isspace():
                ch = dsn[i]
                if ch == "\\":
                    if i + 1 >= n:
                        raise _MigrationValueError("Invalid PostgreSQL conninfo syntax: trailing backslash")
                    buf.append(dsn[i + 1])
                    i += 2
                else:
                    buf.append(ch)
                    i += 1
            val = "".join(buf)
        tokens.append((key, val))
    return tokens


def enforce_secure_postgres_dsn(dsn: str) -> str:
    """Require validated TLS and deduplicated sslmode for non-local PostgreSQL DSNs.

    Honors libpq host precedence (URI ``?host=`` overrides URI netloc; omitted
    host/hostaddr/service falls back to ``PGHOST``/``PGHOSTADDR``/``PGSERVICE``),
    handles multi-host strings conservatively (non-local if any host is non-local),
    rejects ambiguous ``service=`` DSNs without host/hostaddr, validates and
    deduplicates ``sslmode`` values, upgrades weak/absent remote modes to
    ``require`` (or ``verify-full`` when ``sslrootcert=system``), preserves
    ``postgresql:///`` triple-slash URIs and ``%2F`` Unix socket authorities,
    and percent-encodes spaces as ``%20``.
    """
    if not dsn or not isinstance(dsn, str):
        raise _MigrationValueError("PostgreSQL DSN must be a non-empty string")
    stripped = dsn.strip()
    if not stripped:
        raise _MigrationValueError("PostgreSQL DSN must be a non-empty string")

    env_host = (os.environ.get("PGHOST") or "").strip()
    env_hostaddr = (os.environ.get("PGHOSTADDR") or "").strip()
    env_service = (os.environ.get("PGSERVICE") or "").strip()
    env_rootcert = (os.environ.get("PGSSLROOTCERT") or "").strip()

    if _is_url_dsn(stripped):
        parts = _split_validated_uri(stripped)
        auth_host, _auth_port = _parse_uri_authority(parts.netloc)
        authority_without_userinfo = bool(parts.netloc and "@" not in parts.netloc)
        query_params = _parse_uri_query(
            parts.query,
            authority_without_userinfo=authority_without_userinfo,
        )
        qdict = {}
        for k, v in query_params:
            qdict[k] = v

        # libpq rule: query ?host= overrides netloc host even when empty.
        dsn_host = (qdict.get("host") or "").strip() if "host" in qdict else auth_host
        dsn_hostaddr = (qdict.get("hostaddr") or "").strip()
        dsn_service = (qdict.get("service") or "").strip()
        effective_host = dsn_host or env_host
        effective_hostaddr = dsn_hostaddr or env_hostaddr
        effective_service = dsn_service or env_service
        if effective_service and not effective_host and not effective_hostaddr:
            raise _MigrationValueError(
                "Ambiguous service-only PostgreSQL DSN without explicit host/hostaddr "
                "cannot be verified for TLS enforcement"
            )

        is_local = _is_effective_local(effective_host, effective_hostaddr)
        sslmode_vals = [v for k, v in query_params if k == "sslmode"]
        rootcert = (qdict.get("sslrootcert") or "").strip() or env_rootcert
        resolved_mode = _resolve_sslmode(sslmode_vals, is_local=is_local, sslrootcert=rootcert)

        needs_rewrite = (not is_local) or (len(sslmode_vals) > 1) or (
            resolved_mode is not None and (not sslmode_vals or sslmode_vals != [resolved_mode])
        )
        if not needs_rewrite:
            return stripped

        other = [(k, v) for k, v in query_params if k != "sslmode"]
        if resolved_mode is not None:
            other.append(("sslmode", resolved_mode))
        new_query = urlencode(other, quote_via=quote)
        res = urlunsplit(parts._replace(query=new_query))
        if (
            not parts.netloc
            and stripped.lower().startswith(f"{parts.scheme.lower()}:///")
            and not res.lower().startswith(f"{parts.scheme.lower()}:///")
        ):
            res = f"{parts.scheme}:///" + res[len(f"{parts.scheme}:"):].lstrip("/")
        return res

    if _is_malformed_url_like_dsn(stripped):
        raise _MigrationValueError("Malformed PostgreSQL URI (expected postgresql:// or postgres:// scheme)")

    # Key=value libpq conninfo DSN
    if "=" in stripped:
        kv = _parse_kv_conninfo(stripped)
        kv_dict = dict(kv)
        if kv_dict.get("port", "").strip():
            _parse_conninfo_port(kv_dict["port"].strip())
        effective_host = (kv_dict.get("host") or "").strip() or env_host
        effective_hostaddr = (kv_dict.get("hostaddr") or "").strip() or env_hostaddr
        effective_service = (kv_dict.get("service") or "").strip() or env_service
        if effective_service and not effective_host and not effective_hostaddr:
            raise _MigrationValueError(
                "Ambiguous service-only PostgreSQL DSN without explicit host/hostaddr "
                "cannot be verified for TLS enforcement"
            )

        is_local = _is_effective_local(effective_host, effective_hostaddr)
        sslmode_vals = [v for k, v in kv if k == "sslmode"]
        rootcert = (kv_dict.get("sslrootcert") or "").strip() or env_rootcert
        resolved_mode = _resolve_sslmode(sslmode_vals, is_local=is_local, sslrootcert=rootcert)

        needs_rewrite = (not is_local) or (len(sslmode_vals) > 1) or (
            resolved_mode is not None and (not sslmode_vals or sslmode_vals != [resolved_mode])
        )
        if not needs_rewrite:
            return stripped

        filtered = [(k, v) for k, v in kv if k != "sslmode"]
        if resolved_mode is not None:
            filtered.append(("sslmode", resolved_mode))

        def _fmt(k, v):
            escaped = v.replace("\\", "\\\\").replace("'", "\\'")
            return (
                f"{k}='{escaped}'"
                if (not v or any(c.isspace() or c in "'\\" for c in v))
                else f"{k}={v}"
            )

        return " ".join(_fmt(k, v) for k, v in filtered)

    raise _MigrationValueError("DSN must use postgresql://, postgres://, or libpq key=value format")


def redact_dsn(dsn: str) -> str:
    """Return a display-safe DSN without password/userinfo credentials."""
    try:
        if not dsn or not isinstance(dsn, str):
            return "postgresql://<redacted>"
        s = dsn.strip()
        if not s:
            return "postgresql://<redacted>"
        if _is_url_dsn(s):
            parts = _split_validated_uri(s)
            parsed = _parse_dsn_params(s)
            host = parsed["host"] or parsed["hostaddr"] or "unix-socket"
            port = f":{parsed['port']}" if parsed["port"] else ""
            db_name = unquote(parts.path or "").lstrip("/") or "(default)"
            return f"{parts.scheme.lower()}://{host}{port}/{db_name}"
        if _is_malformed_url_like_dsn(s):
            return "postgresql://<redacted>"
        kv_dict = dict(_parse_kv_conninfo(s))
        host = kv_dict.get("hostaddr") or kv_dict.get("host") or "unix-socket"
        raw_port = str(kv_dict.get("port") or "").strip()
        if raw_port:
            raw_port = _parse_conninfo_port(raw_port)
        port = f":{raw_port}" if raw_port else ""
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
        "NULL, "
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
        ip_obj = ipaddress.ip_address(cleaned)
    except ValueError:
        return None
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _parse_target_endpoint(target_host: str | None, target_port: int | None):
    raw_host = (target_host or "").strip()
    parsed_port = None
    if not raw_host:
        return "", int(target_port) if target_port is not None else None
    if "," in raw_host:
        raise _MigrationValueError(f"target_host must specify a single PostgreSQL host or socket path: {raw_host!r}")

    if raw_host.startswith("/") or raw_host.startswith("."):
        host_part = raw_host
    elif raw_host.startswith("["):
        end_bracket = raw_host.find("]")
        if end_bracket <= 1:
            raise _MigrationValueError(f"Invalid IPv6 target host specification: {raw_host!r}")
        host_part = raw_host[1:end_bracket].strip()
        rest = raw_host[end_bracket + 1 :].strip()
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                raise _MigrationValueError(f"Invalid port suffix in target host specification: {raw_host!r}")
            parsed_port = int(rest[1:])
    elif _parse_ip_literal(raw_host) is not None:
        host_part = raw_host
    elif raw_host.count(":") == 1:
        host_part, port_str = raw_host.split(":", 1)
        host_part = host_part.strip()
        if not port_str.isdigit():
            raise _MigrationValueError(f"Invalid port suffix in target host specification: {raw_host!r}")
        parsed_port = int(port_str)
    elif ":" in raw_host:
        raise _MigrationValueError(f"Ambiguous or invalid target host specification: {raw_host!r}")
    else:
        host_part = raw_host

    if not host_part:
        raise _MigrationValueError("target_host cannot be empty")
    if parsed_port is not None and not (1 <= parsed_port <= 65535):
        raise _MigrationValueError(f"Invalid port in target_host: {parsed_port}")
    if target_port is not None:
        if not (1 <= int(target_port) <= 65535):
            raise _MigrationValueError(f"Invalid target_port: {target_port}")
        if parsed_port is not None and parsed_port != int(target_port):
            raise _MigrationValueError(
                f"Conflicting ports: target_host specifies {parsed_port}, "
                f"target_port specifies {int(target_port)}"
            )
        effective_port = int(target_port)
    else:
        effective_port = parsed_port
    return host_part, effective_port


def _parse_dsn_params(dsn: str) -> dict:
    out = {
        "host": "",
        "hostaddr": "",
        "port": "",
        "sslmode": "",
        "sslrootcert": "",
        "options": "",
    }
    if not dsn:
        return out
    if _is_url_dsn(dsn):
        parts = _split_validated_uri(dsn.strip())
        auth_host, auth_port = _parse_uri_authority(parts.netloc)
        authority_without_userinfo = bool(parts.netloc and "@" not in parts.netloc)
        query_params = _parse_uri_query(
            parts.query,
            authority_without_userinfo=authority_without_userinfo,
        )
        qdict = {}
        for k, v in query_params:
            qdict[k] = v
        out["host"] = (qdict.get("host") or "").strip() if "host" in qdict else auth_host
        if "port" in qdict:
            q_port = qdict["port"].strip()
            out["port"] = _parse_conninfo_port(q_port) if q_port else ""
        else:
            out["port"] = auth_port
        for key in ("hostaddr", "sslmode", "sslrootcert", "options"):
            vals = [v.strip() for k, v in query_params if k == key]
            if vals:
                out[key] = vals[-1]
        return out
    try:
        kv = dict(_parse_kv_conninfo(dsn))
        for key in out:
            if key in kv:
                out[key] = str(kv.get(key) or "").strip()
    except Exception:
        pass
    return out


def _extract_endpoint_option(options_str: str) -> str:
    """Extract and validate any Neon endpoint option across all Postgres options syntaxes."""
    text = (options_str or "").strip()
    if not text:
        return ""
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        raise _MigrationRuntimeError("Malformed PostgreSQL connection options string") from None

    found = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        tok_lower = tok.lower()
        if tok_lower == "--endpoint":
            raise _MigrationRuntimeError("Malformed Neon --endpoint option (expected --endpoint=<id>)")
        if tok_lower == "-c":
            if idx + 1 >= len(tokens):
                raise _MigrationRuntimeError("Malformed PostgreSQL connection options: dangling -c flag")
            nxt = tokens[idx + 1]
            nxt_lower = nxt.lower()
            if nxt_lower == "endpoint":
                raise _MigrationRuntimeError("Malformed Neon -c endpoint option (expected -c endpoint=<id>)")
            if nxt_lower.startswith("endpoint="):
                found.append(nxt.split("=", 1)[1])
                idx += 2
                continue
            idx += 1
            continue
        if tok_lower.startswith("-c"):
            rest = tok[2:].lstrip()
            if rest.lower().startswith("endpoint="):
                found.append(rest.split("=", 1)[1])
            elif rest.lower() == "endpoint":
                raise _MigrationRuntimeError("Malformed Neon -cendpoint option (expected -cendpoint=<id>)")
        elif tok_lower.startswith("--endpoint="):
            found.append(tok.split("=", 1)[1])
        elif tok_lower.startswith("endpoint="):
            found.append(tok.split("=", 1)[1])
        idx += 1

    # Regex check only as fallback when shlex yields no direct matches.
    if not found:
        raw_matches = [m.strip("'\"") for m in _OPTIONS_ENDPOINT_RE.findall(text)]
        found.extend(raw_matches)

    if not found:
        return ""

    normalized_vals = set()
    for raw_val in found:
        val = raw_val.strip().lower()
        if not val:
            raise _MigrationRuntimeError("Empty Neon endpoint option in connection parameters")
        if not _ENDPOINT_VALUE_RE.match(val):
            raise _MigrationRuntimeError("Malformed Neon endpoint option")
        normalized_vals.add(val)

    if len(normalized_vals) > 1:
        raise _MigrationRuntimeError(
            f"Ambiguous Neon endpoint options in connection parameters: {sorted(normalized_vals)!r}"
        )
    return next(iter(normalized_vals))


def _parse_neon_endpoint_host(hostname: str) -> dict:
    normalized = (hostname or "").strip().rstrip(".").lower()
    if not normalized:
        return {"is_neon": False, "is_pooled": False, "endpoint_id": None}
    labels = normalized.split(".")
    is_neon = normalized == "neon.tech" or normalized.endswith(".neon.tech")
    first = labels[0] if labels else ""
    is_pooled = is_neon and (first.endswith("-pooler") or "pooler" in labels[1:])
    endpoint_id = None
    if is_neon and first:
        candidate = first[:-len("-pooler")] if first.endswith("-pooler") else first
        if _NEON_ENDPOINT_RE.match(candidate):
            endpoint_id = candidate
    return {
        "is_neon": is_neon,
        "is_pooled": is_pooled,
        "endpoint_id": endpoint_id,
    }


def _extract_conn_endpoint(conn, secure_dsn: str) -> dict:
    dsn_parsed = _parse_dsn_params(secure_dsn)
    host = ""
    hostaddr = ""
    port = ""
    sslmode = ""
    sslrootcert = ""
    options = ""

    params = {}
    getter = getattr(conn, "get_dsn_parameters", None)
    if callable(getter):
        try:
            params = getter() or {}
        except Exception:
            params = {}
    info = getattr(conn, "info", None)
    if not params and info is not None:
        raw_info_params = getattr(info, "dsn_parameters", None)
        if isinstance(raw_info_params, dict):
            params = raw_info_params

    if isinstance(params, dict) and params:
        host = str(params.get("host") or "").strip()
        hostaddr = str(params.get("hostaddr") or "").strip()
        port = str(params.get("port") or "").strip()
        sslmode = str(params.get("sslmode") or "").strip().lower()
        sslrootcert = str(params.get("sslrootcert") or "").strip()
        options = str(params.get("options") or "").strip()

    if not host and not hostaddr:
        host = dsn_parsed["host"]
        hostaddr = dsn_parsed["hostaddr"]
        port = port or dsn_parsed["port"]
    else:
        if not hostaddr:
            hostaddr = dsn_parsed["hostaddr"]
        if not port:
            port = dsn_parsed["port"]

    dsn_sslmode = dsn_parsed["sslmode"].lower()
    if not sslmode:
        sslmode = dsn_sslmode
    if not sslrootcert:
        sslrootcert = dsn_parsed["sslrootcert"]
    if not options:
        options = dsn_parsed["options"]
    if not options and info is not None:
        raw_opt = getattr(info, "options", None)
        if isinstance(raw_opt, str) and raw_opt.strip():
            options = raw_opt.strip()

    ssl_in_use = None
    ssl_protocol = None
    if info is not None:
        raw_ssl = getattr(info, "ssl_in_use", None)
        if isinstance(raw_ssl, bool):
            ssl_in_use = raw_ssl
        attr_fn = getattr(info, "ssl_attribute", None)
        if callable(attr_fn):
            try:
                proto = attr_fn("protocol")
                if isinstance(proto, str) and proto.strip():
                    ssl_protocol = proto.strip()
            except Exception:
                pass

    return {
        "host": host,
        "hostaddr": hostaddr,
        "port": port,
        "sslmode": sslmode,
        "dsn_sslmode": dsn_sslmode,
        "sslrootcert": sslrootcert,
        "options": options,
        "ssl_in_use": ssl_in_use,
        "ssl_protocol": ssl_protocol,
    }


def _extract_socket_peer(conn):
    fileno_fn = getattr(conn, "fileno", None)
    if not callable(fileno_fn):
        return None
    try:
        fd = fileno_fn()
    except Exception:
        return None
    if isinstance(fd, bool) or not isinstance(fd, int) or fd < 0:
        return None
    for family in (socket.AF_INET6, socket.AF_INET):
        try:
            with socket.fromfd(fd, family, socket.SOCK_STREAM) as sock:
                peer = sock.getpeername()
        except OSError:
            continue
        if isinstance(peer, tuple) and len(peer) >= 2:
            return str(peer[0]), int(peer[1])
        return None
    return None


def _is_tls_protocol_acceptable(protocol: str | None) -> bool:
    if not protocol:
        return False
    match = _TLS_VERSION_RE.match(protocol.strip())
    if not match:
        return False
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    return (major, minor) >= MIN_PROXIED_TLS_VERSION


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


def _resolve_host_ips_checked(resolver, expected_host: str) -> set:
    try:
        resolved_ips = resolver(expected_host.rstrip("."))
    except OSError as exc:
        raise _MigrationRuntimeError(
            f"Target server identity unavailable: failed resolving expected host {expected_host!r} ({type(exc).__name__})"
        ) from exc
    if not resolved_ips:
        raise _MigrationRuntimeError(
            f"Target server identity unavailable: no addresses resolved for {expected_host!r}"
        )
    return resolved_ips


def _verify_unix_socket_identity(
    state: dict,
    conn_endpoint: dict,
    expected_host: str,
    expected_port: int | None,
    cur=None,
) -> dict:
    server_addr_raw = state.get("server_addr")
    server_port_raw = state.get("server_port")
    if server_addr_raw is not None or server_port_raw is not None:
        raise _MigrationRuntimeError(
            "Target server identity mismatch: expected Unix socket directory "
            f"{expected_host!r}, but connection uses TCP {server_addr_raw}:{server_port_raw}"
        )
    raw_dirs = (state.get("unix_socket_directories") or "").strip()
    if not raw_dirs and cur is not None:
        try:
            cur.execute("SELECT pg_catalog.current_setting('unix_socket_directories', true)")
            row = cur.fetchone()
            raw_dirs = (row[0] or "").strip() if row else ""
        except Exception as exc:
            raise _MigrationRuntimeError(
                f"Target server Unix socket identity unavailable ({type(exc).__name__})"
            ) from exc
    if not raw_dirs:
        raise _MigrationRuntimeError("Target server Unix socket identity unavailable (unix_socket_directories empty)")
    expected_real = os.path.realpath(expected_host)
    actual_dirs = [os.path.realpath(d.strip()) for d in raw_dirs.split(",") if d.strip()]
    if expected_real not in actual_dirs:
        raise _MigrationRuntimeError(
            f"Target server socket mismatch: connected server unix_socket_directories={actual_dirs!r}, "
            f"expected {expected_real!r}"
        )
    conn_host = (conn_endpoint.get("host") or "").strip()
    conn_port = (conn_endpoint.get("port") or "").strip()
    if not conn_host or not (conn_host.startswith("/") or conn_host.startswith(".")):
        raise _MigrationRuntimeError("Target client connection host unavailable or not a Unix socket path")
    if os.path.realpath(conn_host) != expected_real:
        raise _MigrationRuntimeError(
            f"Client connection socket mismatch: connected host={conn_host!r}, expected {expected_host!r}"
        )
    setting_port = state.get("setting_port")
    if not setting_port or not str(setting_port).strip().isdigit():
        raise _MigrationRuntimeError("Target server port identity unavailable")
    actual_port = int(str(setting_port).strip())
    if expected_port is not None and actual_port != expected_port:
        raise _MigrationRuntimeError(
            f"Target server port mismatch: connected server port={actual_port}, expected {expected_port}"
        )
    if conn_port and conn_port.isdigit() and int(conn_port) != actual_port:
        raise _MigrationRuntimeError(
            f"Client/server port mismatch: client port={conn_port}, server port={actual_port}"
        )
    return {
        "transport": "unix",
        "server_host": expected_real,
        "server_port": actual_port,
    }


def _verify_tcp_ports(
    *,
    expected_port: int | None,
    observed_port: int,
    conn_port: str,
    target_label: str,
    mismatch_label: str,
) -> None:
    if expected_port is not None and observed_port != expected_port:
        raise _MigrationRuntimeError(
            f"{target_label}: connected {target_label.lower().split()[1]} port={observed_port}, "
            f"expected {expected_port}"
        )
    if conn_port and conn_port.isdigit() and int(conn_port) != observed_port:
        raise _MigrationRuntimeError(
            f"{mismatch_label}: configured port={conn_port}, observed port={observed_port}"
        )


def _verify_conn_hostname(conn_host: str, expected_host: str) -> None:
    if not conn_host or conn_host.startswith("/") or conn_host.startswith(".") or "," in conn_host:
        raise _MigrationRuntimeError(
            f"Target host mismatch: expected hostname {expected_host!r}, "
            f"client connected to {conn_host or '<empty>'!r}"
        )
    if conn_host.rstrip(".").lower() != expected_host.rstrip(".").lower():
        raise _MigrationRuntimeError(
            f"Target host mismatch: connected host={conn_host!r}, expected {expected_host!r}"
        )


def _verify_proxied_tls_identity(
    conn_endpoint: dict,
    *,
    actual_ip,
    actual_port: int,
    expected_host: str,
    expected_port: int | None,
    expected_neon: dict,
    conn_neon: dict,
    options_endpoint: str,
    conn,
    resolver,
    peer_getter,
    peer_fn,
) -> dict:
    """Verify proxied endpoints (link-local server addr) via verify-full TLS + socket peer."""
    expected_ip = _parse_ip_literal(expected_host)
    if expected_ip is not None:
        raise _MigrationRuntimeError(
            f"Target server IP mismatch: connected server inet_server_addr={str(actual_ip)!r} "
            f"is a proxy link-local address and cannot satisfy IP-literal target {str(expected_ip)!r}"
        )
    conn_host = (conn_endpoint.get("host") or "").strip()
    conn_hostaddr = (conn_endpoint.get("hostaddr") or "").strip()
    conn_port = (conn_endpoint.get("port") or "").strip()
    _verify_conn_hostname(conn_host, expected_host)
    if conn_hostaddr:
        raise _MigrationRuntimeError(
            "Client hostaddr override is forbidden for proxied TLS host verification"
        )
    if expected_neon["is_neon"] and not expected_neon["endpoint_id"] and not options_endpoint:
        raise _MigrationRuntimeError(
            f"Ambiguous Neon endpoint identity for {expected_host!r}: "
            "expected an ep-<id> host or explicit options endpoint=<id>"
        )

    effective_sslmode = (conn_endpoint.get("sslmode") or "").strip().lower()
    dsn_sslmode = (conn_endpoint.get("dsn_sslmode") or "").strip().lower()
    if effective_sslmode != "verify-full" or (dsn_sslmode and dsn_sslmode != "verify-full"):
        reported = effective_sslmode or dsn_sslmode or "none"
        raise _MigrationRuntimeError(
            f"Proxy-reported link-local server address {str(actual_ip)!r} requires "
            f"sslmode='verify-full' TLS identity verification (got sslmode={reported!r})"
        )
    if conn_endpoint.get("ssl_in_use") is not True:
        raise _MigrationRuntimeError(
            f"Proxy-reported link-local server address {str(actual_ip)!r} requires "
            "an active verified TLS session (libpq ssl_in_use is false/unavailable)"
        )
    ssl_protocol = conn_endpoint.get("ssl_protocol")
    if not _is_tls_protocol_acceptable(ssl_protocol):
        raise _MigrationRuntimeError(
            f"Proxied TLS protocol {ssl_protocol!r} is missing or below TLSv1.2"
        )

    peer_info = peer_getter(conn) if conn is not None or peer_fn is not None else None
    if not peer_info:
        raise _MigrationRuntimeError(
            "Client TCP socket peer address unavailable for proxied TLS verification"
        )
    peer_ip = _parse_ip_literal(str(peer_info[0]))
    peer_port = int(peer_info[1])
    if (
        peer_ip is None
        or peer_ip.is_link_local
        or peer_ip.is_unspecified
        or peer_ip.is_multicast
    ):
        raise _MigrationRuntimeError(
            f"Invalid client TCP socket peer address {peer_info[0]!r} for proxied connection"
        )
    _verify_tcp_ports(
        expected_port=expected_port,
        observed_port=peer_port,
        conn_port=conn_port,
        target_label="Target proxy port mismatch",
        mismatch_label="Client/proxy port mismatch",
    )

    normalized_host = expected_host.rstrip(".")
    resolved_ips = _resolve_host_ips_checked(resolver, expected_host)
    if peer_ip not in resolved_ips:
        raise _MigrationRuntimeError(
            f"Client socket peer IP mismatch: connected peer={str(peer_ip)!r} "
            f"does not match resolved addresses for {expected_host!r}"
        )

    return {
        "transport": "tls_proxy",
        "server_host": normalized_host,
        "peer_addr": str(peer_ip),
        "peer_port": peer_port,
        "proxy_internal_server_addr": str(actual_ip),
        "proxy_internal_server_port": actual_port,
        "sslmode": "verify-full",
        "tls_protocol": ssl_protocol,
        "neon_endpoint_id": options_endpoint or expected_neon["endpoint_id"],
        "neon_pooled": bool(
            expected_neon["is_pooled"]
            or conn_neon["is_pooled"]
            or options_endpoint.endswith("-pooler")
        ),
    }


def _verify_direct_tcp_identity(
    conn_endpoint: dict,
    *,
    actual_ip,
    actual_port: int,
    expected_host: str,
    expected_port: int | None,
    conn,
    resolver,
    peer_getter,
    peer_fn,
) -> dict:
    """Verify ordinary non-proxied TCP PostgreSQL identity."""
    conn_host = (conn_endpoint.get("host") or "").strip()
    conn_hostaddr = (conn_endpoint.get("hostaddr") or "").strip()
    conn_port = (conn_endpoint.get("port") or "").strip()

    _verify_tcp_ports(
        expected_port=expected_port,
        observed_port=actual_port,
        conn_port=conn_port,
        target_label="Target server port mismatch",
        mismatch_label="Client/server port mismatch",
    )

    effective_conn_peer = conn_hostaddr or conn_host
    if not effective_conn_peer:
        raise _MigrationRuntimeError("Client connection host identity unavailable")

    expected_ip = _parse_ip_literal(expected_host)
    if expected_ip is not None:
        if actual_ip != expected_ip:
            raise _MigrationRuntimeError(
                f"Target server IP mismatch: connected server inet_server_addr={str(actual_ip)!r}, "
                f"expected {str(expected_ip)!r}"
            )
        conn_ip = _parse_ip_literal(effective_conn_peer)
        if conn_ip is not None:
            if conn_ip != expected_ip:
                raise _MigrationRuntimeError(
                    f"Client connection IP mismatch: connected to {str(conn_ip)!r}, "
                    f"expected {str(expected_ip)!r}"
                )
        else:
            resolved_conn_ips = _resolve_host_ips_checked(resolver, effective_conn_peer)
            if expected_ip not in resolved_conn_ips:
                raise _MigrationRuntimeError(
                    f"Client connection host {effective_conn_peer!r} does not resolve to {str(expected_ip)!r}"
                )
    else:
        _verify_conn_hostname(conn_host, expected_host)
        resolved_ips = _resolve_host_ips_checked(resolver, expected_host)
        if actual_ip not in resolved_ips:
            raise _MigrationRuntimeError(
                f"Target server IP mismatch: connected server inet_server_addr={str(actual_ip)!r} "
                f"does not match resolved addresses for {expected_host!r}"
            )
        if conn_hostaddr:
            conn_addr_ip = _parse_ip_literal(conn_hostaddr)
            if conn_addr_ip is None or conn_addr_ip != actual_ip:
                raise _MigrationRuntimeError(
                    f"Client hostaddr mismatch: hostaddr={conn_hostaddr!r}, server={str(actual_ip)!r}"
                )

    peer_info = peer_getter(conn) if conn is not None or peer_fn is not None else None
    if peer_info is not None:
        peer_ip = _parse_ip_literal(str(peer_info[0]))
        peer_port = int(peer_info[1])
        if peer_ip is None or peer_ip != actual_ip or peer_port != actual_port:
            raise _MigrationRuntimeError(
                f"Client TCP socket peer mismatch: socket connected to {peer_info[0]}:{peer_port}, "
                f"server reported {str(actual_ip)}:{actual_port}"
            )

    return {
        "transport": "tcp",
        "server_host": expected_host,
        "server_addr": str(actual_ip),
        "server_port": actual_port,
    }


def _verify_target_identity(
    state: dict,
    conn_endpoint: dict,
    *,
    target_database: str,
    target_host: str | None,
    target_port: int | None,
    require_host: bool,
    allow_pooled: bool = False,
    conn=None,
    cur=None,
    resolve_fn=None,
    peer_fn=None,
) -> dict:
    """Validate database, TLS, socket peer, and host identity before any DDL runs."""
    actual_db = state.get("database")
    if not actual_db:
        raise _MigrationRuntimeError("Target database identity unavailable from PostgreSQL server")
    if actual_db != target_database:
        raise _MigrationRuntimeError(
            f"Target database mismatch: connected to {actual_db!r}, "
            f"expected {target_database!r}"
        )

    expected_host, expected_port = _parse_target_endpoint(target_host, target_port)
    if require_host and not expected_host:
        raise _MigrationRuntimeError("target_host is required for apply mode")

    server_addr_raw = state.get("server_addr")
    server_port_raw = state.get("server_port")
    transport = "tcp" if server_addr_raw is not None else "unix"

    if not expected_host:
        raw_port = server_port_raw if server_port_raw is not None else state.get("setting_port")
        if expected_port is not None:
            if raw_port is None or not str(raw_port).strip().isdigit():
                raise _MigrationRuntimeError("Target server port identity unavailable")
            if int(str(raw_port).strip()) != expected_port:
                raise _MigrationRuntimeError(
                    f"Target server port mismatch: connected server port={int(str(raw_port).strip())}, "
                    f"expected {expected_port}"
                )
        return {
            "transport": transport,
            "server_host": str(server_addr_raw) if server_addr_raw else (conn_endpoint.get("host") or "unix-socket"),
            "server_port": int(str(raw_port).strip()) if raw_port is not None and str(raw_port).strip().isdigit() else None,
        }

    if expected_host.startswith("/") or expected_host.startswith("."):
        return _verify_unix_socket_identity(state, conn_endpoint, expected_host, expected_port, cur=cur)

    resolver = resolve_fn or _default_resolve_host_ips
    peer_getter = peer_fn or _extract_socket_peer
    conn_host = (conn_endpoint.get("host") or "").strip()

    expected_neon = _parse_neon_endpoint_host(expected_host)
    conn_neon = _parse_neon_endpoint_host(conn_host)
    if not allow_pooled and (expected_neon["is_pooled"] or conn_neon["is_pooled"]):
        raise _MigrationRuntimeError(
            "Neon pooled endpoint (-pooler) is not supported for --apply DDL migrations "
            "(PgBouncer transaction pooling breaks CREATE INDEX CONCURRENTLY, session advisory locks, "
            "and SET timeouts); use the direct non-pooled Neon endpoint."
        )

    options_endpoint = _extract_endpoint_option(conn_endpoint.get("options") or "")
    if options_endpoint and expected_neon["is_neon"] and not _NEON_ENDPOINT_RE.match(options_endpoint):
        raise _MigrationRuntimeError(
            f"Malformed Neon endpoint option {options_endpoint!r}: expected ep-<id>"
        )
    if options_endpoint and expected_neon["endpoint_id"] and options_endpoint != expected_neon["endpoint_id"]:
        raise _MigrationRuntimeError(
            f"Neon endpoint option mismatch: options specifies {options_endpoint!r}, "
            f"expected {expected_neon['endpoint_id']!r} from {expected_host!r}"
        )
    if options_endpoint and not expected_neon["is_neon"] and options_endpoint != expected_host.rstrip(".").lower():
        raise _MigrationRuntimeError(
            f"Unexpected Neon endpoint option {options_endpoint!r} for non-Neon host {expected_host!r}"
        )
    if not allow_pooled and options_endpoint.endswith("-pooler"):
        raise _MigrationRuntimeError(
            "Neon pooled endpoint option is not supported for --apply DDL migrations; "
            "use the direct Neon endpoint."
        )

    if server_addr_raw is None or server_port_raw is None:
        raise _MigrationRuntimeError(
            f"Target server TCP identity unavailable for expected host {expected_host!r} "
            "(connected over Unix socket or inet_server_addr() unavailable)"
        )
    actual_ip = _parse_ip_literal(str(server_addr_raw))
    if actual_ip is None:
        raise _MigrationRuntimeError(f"Unparseable server address from PostgreSQL: {server_addr_raw!r}")
    actual_port = int(server_port_raw)

    if actual_ip.is_link_local:
        return _verify_proxied_tls_identity(
            conn_endpoint,
            actual_ip=actual_ip,
            actual_port=actual_port,
            expected_host=expected_host,
            expected_port=expected_port,
            expected_neon=expected_neon,
            conn_neon=conn_neon,
            options_endpoint=options_endpoint,
            conn=conn,
            resolver=resolver,
            peer_getter=peer_getter,
            peer_fn=peer_fn,
        )

    return _verify_direct_tcp_identity(
        conn_endpoint,
        actual_ip=actual_ip,
        actual_port=actual_port,
        expected_host=expected_host,
        expected_port=expected_port,
        conn=conn,
        resolver=resolver,
        peer_getter=peer_getter,
        peer_fn=peer_fn,
    )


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
    peer_fn=None,
) -> dict:
    """Inspect or apply the concurrent idx_posts_geo migration safely.

    Never wraps ``CREATE INDEX CONCURRENTLY`` in a transaction block. Validates
    ``current_database() == target_database`` and independently verifies the
    connected PostgreSQL server endpoint (host/IP/socket, TLS verify-full for
    proxied links, client socket peer, and port) against ``target_host`` before
    any DDL, and verifies ``pg_index.indisvalid`` after completion.
    """
    if not target_database or not target_database.strip():
        raise _MigrationValueError("target_database is required")
    if apply and not confirm_apply:
        raise _MigrationValueError("confirm_apply=True is required when apply=True")
    if apply and (not target_host or not target_host.strip()):
        raise _MigrationValueError("target_host is required when apply=True")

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
                allow_pooled=not bool(apply),
                conn=conn,
                cur=cur,
                resolve_fn=resolve_fn,
                peer_fn=peer_fn,
            )
            if not state["has_posts_table"]:
                raise _MigrationRuntimeError(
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
                raise _MigrationRuntimeError(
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
                raise _MigrationRuntimeError(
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
                    "error": _sanitize_cli_error(exc),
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
