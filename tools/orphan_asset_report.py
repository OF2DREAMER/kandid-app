#!/usr/bin/env python3
"""
Kindid — Cloudinary orphan-asset candidate reporter (READ-ONLY, local only).

Reads the `media_assets` ledger and the `posts` table and classifies each
ledger row. It never deletes anything, never calls the Cloudinary API, never
creates or migrates tables, and never writes to any row.

Safety design
-------------
* SQLite is opened with `mode=ro` (the file is never opened writable).
* PostgreSQL is opened with a read-only session (`default_transaction_read_only
  = on`) and the reporter verifies that flag before it queries.
* Only SELECT statements are issued. There is no UPDATE/INSERT/DELETE/DDL path
  in this file, and it does not import `server` (importing it would load the
  app's configuration and, in some paths, prepare media directories).

Classification
--------------
  referenced       The asset is provably in use: an attached post references
                   its delivery URL, or a post for the same client_post_id does.
  stale_candidate  Older than --min-age-hours, unattributed, and no post
                   anywhere references the asset. A human should review it.
  ambiguous        Evidence is incomplete (attach may have failed, the URL
                   cannot be matched safely, the post is missing, ...).
                   Ambiguous assets are NEVER counted as candidates.
  recent           Younger than --min-age-hours: pending, not a candidate.

`post_id IS NULL` alone is never treated as proof of an orphan: a winning
attempt can have a committed post whose attach step failed.

URL matching rules
------------------
The capture path stores the EXACT `secure_url` Cloudinary returned (see
`save_base64_image` / `AssetLedger.record` in server.py), so the primary rule
is exact string equality with a post media field, after stripping whitespace.

A secondary rule (documented, conservative) accepts a URL from
`res.cloudinary.com` whose path segment ends with the ledger `public_id`
(optionally with an extension), which covers a different Cloudinary version
or format of the SAME asset. Anything else is not considered a match. The
public_id is never reconstructed from a URL to decide deletion.

Usage
-----
  python3 tools/orphan_asset_report.py                      # local defaults
  python3 tools/orphan_asset_report.py --min-age-hours 72
  python3 tools/orphan_asset_report.py --json
  DATABASE_URL=... python3 tools/orphan_asset_report.py      # read-only PG

Exit codes: 0 ok (even when the ledger is empty), 2 database/query error,
3 ledger table missing, 4 usage error.
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(TOOL_DIR)
DEFAULT_DB_FILE = os.path.join(APP_DIR, "data", "kandid.db")
DEFAULT_MIN_AGE_HOURS = 24.0

MEDIA_FIELDS = ("main_img", "pip_img", "audio_url", "motion_url")
CLASSIFICATIONS = ("referenced", "stale_candidate", "ambiguous", "recent")


class ReportError(Exception):
    """A database/query/setup failure that must make the reporter exit nonzero."""

    def __init__(self, message, exit_code=2):
        super().__init__(message)
        self.exit_code = exit_code


# ---------------------------------------------------------------------------
# Configuration (mirrors server.py's resolution WITHOUT importing it)
# ---------------------------------------------------------------------------
def load_env_file(filepath=None):
    """Same lightweight .env semantics as server.py, without touching the app."""
    path = filepath or os.path.join(APP_DIR, ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip("'\"")
                if key and key not in os.environ:
                    os.environ[key] = value
    except Exception:
        pass


def resolve_db_file(explicit=None):
    return explicit or os.environ.get("DB_FILE") or DEFAULT_DB_FILE


def resolve_database_url(explicit=None):
    return explicit if explicit is not None else os.environ.get("DATABASE_URL", "")


# ---------------------------------------------------------------------------
# Read-only connections
# ---------------------------------------------------------------------------
def _connect_sqlite_readonly(db_file):
    if not db_file or not os.path.exists(db_file):
        raise ReportError("SQLite database not found: %s" % (db_file or "(none)"), 2)
    try:
        uri = "file:%s?mode=ro" % unquote(os.path.abspath(db_file))
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("SELECT 1").fetchone()
        return conn, "sqlite (read-only)"
    except ReportError:
        raise
    except Exception as exc:
        raise ReportError("could not open SQLite database read-only: %s" % exc, 2)


def _pg8000_kwargs(dsn):
    """pg8000 has no URL parser: translate a postgresql:// URL into kwargs."""
    parsed = urlsplit(dsn)
    if parsed.scheme not in ("postgresql", "postgres"):
        raise ValueError(
            "pg8000 needs a postgresql:// URL (got a non-URL DSN); use --driver psycopg2"
        )
    query = dict(__import__("urllib.parse", fromlist=["parse_qsl"]).parse_qsl(parsed.query))
    kwargs = {
        "user": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
        "host": parsed.hostname or "localhost",
        "port": parsed.port or 5432,
        "database": (parsed.path or "").lstrip("/") or "postgres",
    }
    if query.get("sslmode", "").lower() in ("require", "verify-ca", "verify-full"):
        kwargs["ssl_context"] = True
    return kwargs


def _connect_postgres_readonly(dsn, prefer=None):
    if not dsn or not str(dsn).strip():
        raise ReportError("DATABASE_URL is empty; nothing to read", 2)
    dsn = str(dsn).strip()
    order = [prefer] if prefer in ("psycopg2", "pg8000") else ["psycopg2", "pg8000"]
    errors = []
    for name in order:
        try:
            if name == "psycopg2":
                import psycopg2
                import psycopg2.extras

                conn = psycopg2.connect(dsn)
                conn.set_session(readonly=True, autocommit=True)
                cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                cur.execute("SHOW transaction_read_only")
                state = _scalar(cur.fetchone())
                if str(state).lower() not in ("on", "true", "1"):
                    conn.close()
                    raise RuntimeError("server did not honour a read-only session")
                return conn, "postgres (read-only, psycopg2)"
            else:
                import pg8000.dbapi as pg8000

                conn = pg8000.connect(**_pg8000_kwargs(dsn))
                try:
                    conn.autocommit = True
                except Exception:
                    pass
                cur = conn.cursor()
                cur.execute("SET default_transaction_read_only = on")
                cur.execute("SHOW transaction_read_only")
                state = _scalar(cur.fetchone())
                if str(state).lower() not in ("on", "true", "1"):
                    conn.close()
                    raise RuntimeError("server did not honour a read-only session")
                return conn, "postgres (read-only, pg8000)"
        except ImportError as exc:
            errors.append("%s: not installed (%s)" % (name, exc))
        except ReportError:
            raise
        except Exception as exc:
            errors.append("%s: %s" % (name, exc))
    raise ReportError("could not open PostgreSQL read-only (%s)" % "; ".join(errors), 2)


def _scalar(row):
    if row is None:
        return None
    if isinstance(row, dict):
        return list(row.values())[0]
    if hasattr(row, "keys"):
        return row[list(row.keys())[0]]
    if isinstance(row, (list, tuple)):
        return row[0]
    return row


# ---------------------------------------------------------------------------
# Driver-agnostic query helpers
# ---------------------------------------------------------------------------
def _fetch_dicts(cursor):
    description = getattr(cursor, "description", None) or []
    names = [col[0] for col in description]
    out = []
    for row in cursor.fetchall():
        if isinstance(row, dict):
            out.append({str(k).lower(): row[k] for k in row})
        elif hasattr(row, "keys"):
            out.append({str(k).lower(): row[k] for k in row.keys()})
        else:
            out.append({names[i].lower(): row[i] for i in range(len(names))})
    return out


def _fetch_one(cursor):
    rows = _fetch_dicts(cursor)
    return rows[0] if rows else None


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_text(value):
    return "" if value is None else str(value)


# ---------------------------------------------------------------------------
# Time handling
# ---------------------------------------------------------------------------
def parse_created_at(value):
    """Parse the ledger's TEXT timestamp; None when it cannot be trusted."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        dt = None
        for candidate in (text, text.replace("Z", "+00:00"), text.replace(" ", "T")):
            try:
                dt = datetime.fromisoformat(candidate)
                break
            except ValueError:
                continue
        if dt is None:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
        if dt is None:
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


# ---------------------------------------------------------------------------
# URL matching
# ---------------------------------------------------------------------------
def reference_matches(url, asset):
    """True when `url` provably points at this ledger asset.

    Returns (matched, rule) where rule explains the evidence used.
    """
    if not isinstance(url, str):
        return False, ""
    candidate = url.strip()
    if not candidate:
        return False, ""
    delivery = _as_text(asset.get("delivery_url")).strip()
    if delivery and candidate == delivery:
        return True, "exact delivery URL"

    public_id = _as_text(asset.get("public_id")).strip().strip("/")
    if not public_id:
        return False, ""
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return False, ""
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "res.cloudinary.com":
        return False, ""
    path = unquote(parsed.path or "")
    # Either the exact object path, or the same object with an extension
    # (different Cloudinary version/format). The leading slash keeps
    # ".../asset_9." from matching ".../asset_10.".
    if path.endswith("/" + public_id) or ("/" + public_id + ".") in path:
        return True, "public_id path match"
    return False, ""


def match_post(post, asset):
    """First media field of `post` that provably references `asset`."""
    if not post:
        return None, ""
    for field in MEDIA_FIELDS:
        matched, rule = reference_matches(post.get(field), asset)
        if matched:
            return field, rule
    return None, ""


# ---------------------------------------------------------------------------
# Data access (SELECT only)
# ---------------------------------------------------------------------------
class LedgerReader:
    def __init__(self, conn, is_postgres):
        self.conn = conn
        self.is_postgres = is_postgres
        self.ph = "%s" if is_postgres else "?"
        self._cursor = conn.cursor() if is_postgres else conn.cursor()

    # -- discovery ------------------------------------------------------
    def ledger_exists(self):
        cur = self.conn.cursor()
        if self.is_postgres:
            cur.execute("SELECT to_regclass('media_assets') AS present")
        else:
            cur.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'media_assets'"
            )
        row = _fetch_one(cur)
        if self.is_postgres:
            return bool(row and row.get("present"))
        return bool(row)

    def fetch_assets(self):
        cur = self.conn.cursor()
        cur.execute(
            "SELECT id, public_id, asset_type, resource_type, delivery_url, format, bytes, "
            "user_id, client_post_id, publish_attempt_id, post_id, status, created_at, updated_at "
            "FROM media_assets ORDER BY created_at, id"
        )
        return _fetch_dicts(cur)

    def posts_by_id(self, post_ids):
        ids = [p for p in dict.fromkeys(post_ids) if p]
        if not ids:
            return {}
        placeholders = ", ".join([self.ph] * len(ids))
        cur = self.conn.cursor()
        cur.execute(
            "SELECT id, user_id, client_post_id, main_img, pip_img, audio_url, motion_url "
            "FROM posts WHERE id IN (%s)" % placeholders,
            tuple(ids),
        )
        return {row["id"]: row for row in _fetch_dicts(cur)}

    def posts_for_client(self, user_id, client_post_id):
        if not user_id or not client_post_id:
            return []
        cur = self.conn.cursor()
        cur.execute(
            "SELECT id, user_id, client_post_id, main_img, pip_img, audio_url, motion_url "
            "FROM posts WHERE user_id = %s AND client_post_id = %s" % (self.ph, self.ph),
            (user_id, client_post_id),
        )
        return _fetch_dicts(cur)

    def posts_referencing_url(self, delivery_url):
        if not delivery_url:
            return []
        cur = self.conn.cursor()
        cur.execute(
            "SELECT id, user_id, client_post_id, main_img, pip_img, audio_url, motion_url "
            "FROM posts WHERE main_img = %s OR pip_img = %s OR audio_url = %s OR motion_url = %s"
            % (self.ph, self.ph, self.ph, self.ph),
            (delivery_url, delivery_url, delivery_url, delivery_url),
        )
        return _fetch_dicts(cur)

    def attempts_for_client(self, user_id, client_post_id):
        if not user_id or not client_post_id:
            return []
        cur = self.conn.cursor()
        cur.execute(
            "SELECT publish_attempt_id, post_id, status, id FROM media_assets "
            "WHERE user_id = %s AND client_post_id = %s" % (self.ph, self.ph),
            (user_id, client_post_id),
        )
        return _fetch_dicts(cur)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
def classify_asset(asset, reader, post_index, now, min_age_hours):
    """Return (classification, evidence_list) for one ledger row."""
    asset = dict(asset)
    post_id = _as_text(asset.get("post_id")).strip()
    delivery_url = _as_text(asset.get("delivery_url")).strip()

    # 1. A recorded association: verify it against the post's actual media.
    if post_id:
        post = post_index.get(post_id)
        if not post:
            return "ambiguous", [
                "ledger post_id %s is not present in posts (post deleted or never committed)" % post_id
            ]
        field, rule = match_post(post, asset)
        if field:
            return "referenced", ["post %s references this asset via %s (%s)" % (post_id, field, rule)]
        return "ambiguous", [
            "post %s exists but none of its media fields reference this asset "
            "(attach may be wrong, or the URL was rewritten)" % post_id
        ]

    created = parse_created_at(asset.get("created_at"))
    if created is None:
        return "ambiguous", ["created_at %r cannot be parsed; age is unknown" % asset.get("created_at")]
    age_hours = round((now - created).total_seconds() / 3600.0, 2)
    if age_hours < min_age_hours:
        return "recent", ["age %.2fh is below the %.2fh minimum" % (age_hours, min_age_hours)]

    user_id = _as_text(asset.get("user_id"))
    client_post_id = _as_text(asset.get("client_post_id"))
    attempt_id = _as_text(asset.get("publish_attempt_id"))

    client_posts = []
    attempts = []
    attached_attempts = []
    if client_post_id:
        # 2. A post exists for this capture. If it references the asset, only the
        #    attach step failed: the asset is in use, never a candidate.
        client_posts = reader.posts_for_client(user_id, client_post_id)
        for post in client_posts:
            field, rule = match_post(post, asset)
            if field:
                return "referenced", [
                    "post %s (same client_post_id) references this asset via %s (%s); attach missing"
                    % (post.get("id"), field, rule)
                ]
        attempts = reader.attempts_for_client(user_id, client_post_id)
        attached_attempts = [a for a in attempts if _as_text(a.get("post_id")).strip()]

    # 3. Referenced somewhere else without an attached ledger row -> cannot prove
    #    it is unused, so it must never be reported as a candidate.
    referencing = reader.posts_referencing_url(delivery_url)
    if referencing:
        ids = ", ".join(str(row.get("id")) for row in referencing[:3])
        return "ambiguous", [
            "delivery URL is referenced by post(s) %s without an attached ledger row" % ids
        ]

    if not client_post_id:
        return "ambiguous", ["no client_post_id; the owning publish attempt cannot be identified"]

    if client_posts and not attached_attempts:
        return "ambiguous", [
            "post(s) %s exist for this client_post_id but no attempt is attached "
            "(attach may have failed)" % ", ".join(str(p.get("id")) for p in client_posts[:3])
        ]

    if attached_attempts:
        winner = attached_attempts[0]
        return "stale_candidate", [
            "attempt %s is attached to post %s and no post references this asset "
            "(this looks like a losing attempt %s)"
            % (winner.get("publish_attempt_id"), winner.get("post_id"), attempt_id or "(unknown)")
        ]

    return "stale_candidate", [
        "no post exists for this client_post_id and no post references this asset "
        "(capture failed after upload, or the attempt never committed)"
    ]


def build_report(conn, driver_label, is_postgres, min_age_hours=DEFAULT_MIN_AGE_HOURS, now=None):
    if min_age_hours < 0:
        raise ReportError("--min-age-hours must be >= 0", 4)
    now = now or datetime.utcnow()
    reader = LedgerReader(conn, is_postgres)
    if not reader.ledger_exists():
        raise ReportError(
            "the media_assets ledger table is missing; this reporter never creates it. "
            "Start the app once against this database so init_db() adds the table.",
            3,
        )
    assets = reader.fetch_assets()

    post_index = reader.posts_by_id([a.get("post_id") for a in assets])

    results = []
    counts = {name: 0 for name in CLASSIFICATIONS}
    by_type = {}
    for asset in assets:
        classification, evidence = classify_asset(asset, reader, post_index, now, min_age_hours)
        counts[classification] = counts.get(classification, 0) + 1
        asset_type = _as_text(asset.get("asset_type")) or "other"
        by_type[asset_type] = by_type.get(asset_type, 0) + 1
        created = parse_created_at(asset.get("created_at"))
        results.append(
            {
                "ledger_id": _as_text(asset.get("id")),
                "public_id": _as_text(asset.get("public_id")),
                "asset_type": asset_type,
                "resource_type": _as_text(asset.get("resource_type")),
                "format": _as_text(asset.get("format")),
                "bytes": _as_int(asset.get("bytes")),
                "created_at": _as_text(asset.get("created_at")),
                "age_hours": round((now - created).total_seconds() / 3600.0, 2) if created else None,
                "user_id": _as_text(asset.get("user_id")),
                "publish_attempt_id": _as_text(asset.get("publish_attempt_id")),
                "client_post_id": _as_text(asset.get("client_post_id")),
                "post_id": _as_text(asset.get("post_id")),
                "ledger_status": _as_text(asset.get("status")),
                "delivery_url": _as_text(asset.get("delivery_url")),
                "classification": classification,
                "evidence": evidence,
            }
        )

    return {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": driver_label,
        "read_only": True,
        "min_age_hours": float(min_age_hours),
        "summary": {
            "total_ledger_rows": len(results),
            "by_classification": counts,
            "by_asset_type": by_type,
            "candidates": counts.get("stale_candidate", 0),
        },
        "assets": results,
    }


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def render_human(report):
    summary = report["summary"]
    counts = summary["by_classification"]
    lines = []
    lines.append("Kindid orphan-asset candidate report (READ-ONLY)")
    lines.append("  source:      %s" % report["source"])
    lines.append("  generated:   %s" % report["generated_at"])
    lines.append("  min age:     %.2fh" % report["min_age_hours"])
    lines.append("  ledger rows: %d" % summary["total_ledger_rows"])
    lines.append("")
    lines.append("Classifications")
    for name in CLASSIFICATIONS:
        lines.append("  %-16s %d" % (name, counts.get(name, 0)))
    if summary["by_asset_type"]:
        lines.append("  by asset type:  " + ", ".join(
            "%s=%d" % (key, value) for key, value in sorted(summary["by_asset_type"].items())
        ))
    lines.append("")
    lines.append("Stale cleanup candidates: %d (nothing deleted; review only)" % summary["candidates"])

    for name in ("stale_candidate", "ambiguous", "referenced", "recent"):
        group = [a for a in report["assets"] if a["classification"] == name]
        if not group:
            continue
        lines.append("")
        lines.append("--- %s (%d) ---" % (name, len(group)))
        for asset in group:
            age = "unknown" if asset["age_hours"] is None else "%.2fh" % asset["age_hours"]
            lines.append(
                "  %s  %-6s %-8s age=%-8s attempt=%s client=%s post=%s"
                % (
                    asset["ledger_id"],
                    asset["asset_type"],
                    asset["resource_type"],
                    age,
                    asset["publish_attempt_id"] or "-",
                    asset["client_post_id"] or "-",
                    asset["post_id"] or "-",
                )
            )
            lines.append("    public_id: %s" % (asset["public_id"] or "-"))
            lines.append("    created:   %s" % (asset["created_at"] or "-"))
            for reason in asset["evidence"]:
                lines.append("    reason:    %s" % reason)
    if not report["assets"]:
        lines.append("")
        lines.append("The ledger is empty: no assets recorded yet.")
    lines.append("")
    lines.append("No database writes, no Cloudinary calls, no deletions were performed.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Read-only report of possibly orphaned Cloudinary assets (never deletes).",
    )
    parser.add_argument("--min-age-hours", type=float, default=DEFAULT_MIN_AGE_HOURS,
                        help="assets younger than this stay pending (default: 24)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--db-file", default=None, help="SQLite database file (default: data/kandid.db)")
    parser.add_argument("--database-url", default=None,
                        help="PostgreSQL URL (default: $DATABASE_URL); never echoed")
    parser.add_argument("--driver", choices=("auto", "psycopg2", "pg8000"), default="auto",
                        help="PostgreSQL driver preference (default: auto)")
    args = parser.parse_args(argv)

    load_env_file()
    conn = None
    try:
        database_url = resolve_database_url(args.database_url)
        if database_url:
            conn, label = _connect_postgres_readonly(
                database_url, None if args.driver == "auto" else args.driver
            )
            is_postgres = True
        else:
            conn, label = _connect_sqlite_readonly(resolve_db_file(args.db_file))
            is_postgres = False
        report = build_report(conn, label, is_postgres, args.min_age_hours)
    except ReportError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return exc.exit_code
    except Exception as exc:  # pragma: no cover - unexpected driver failure
        print("ERROR: unexpected failure while reading the ledger: %s" % exc, file=sys.stderr)
        return 2
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_human(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
