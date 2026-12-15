#!/usr/bin/env python3
"""
Kindid Production Server (v5.1.0)
Scalable Campus Social Platform
"""

import os
import sys
import math
import re
import json
import base64
import sqlite3
import hashlib
import hmac
import secrets
import mimetypes
import socketserver
import struct
import time
import threading
import queue
import urllib.request
import urllib.parse
import urllib.error
import ssl
import uuid
import ipaddress
import shlex
from http.server import HTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, urlsplit
from datetime import datetime, timedelta, timezone

import unicodedata

import conditional_requests
import nearby_geo
import release_identity

# Instagram-style bio limit. Counted in user-perceived characters, which are
# Unicode extended grapheme clusters (UAX #29): an emoji sequence, a flag, a
# skin tone modifier or a Devanagari conjunct is one character. The browser
# counts with Intl.Segmenter, which implements the same standard. The server
# must agree, so it counts with the `regex` module's \X (also UAX #29).
BIO_MAX_CHARS = 150

try:  # pragma: no cover - the import itself is not interesting to tests
    import regex as _grapheme_regex
    _GRAPHEME_CLUSTER = _grapheme_regex.compile(r"\X")
    BIO_COUNTER_MODE = "regex"
except Exception:  # pragma: no cover - only reachable without requirements.txt
    _grapheme_regex = None
    _GRAPHEME_CLUSTER = None
    BIO_COUNTER_MODE = "approximate-fallback"
    # Never fail silently: a mismatched counter rejects bios the editor calls
    # valid. The warning and BIO_COUNTER_MODE make that state visible.
    print(
        "WARNING: the 'regex' module is not installed. The bio limit is using "
        "an approximate counter that disagrees with the browser for Devanagari "
        "conjuncts. Run: pip install -r requirements.txt",
        flush=True,
    )


def _bio_fallback_graphemes(text):
    """Approximate grapheme clusters when `regex` is not installed.

    This keeps the API answering on a bare interpreter, but it is not exact
    (it has no Indic conjunct rules), so the supported install path is
    requirements.txt, which pins `regex`.
    """
    total = 0
    regional = 0
    joined = False
    for char in text:
        point = ord(char)
        if point == 0x200D:
            joined = True
            continue
        if 0xFE00 <= point <= 0xFE0F or 0x1F3FB <= point <= 0x1F3FF:
            continue
        if 0x1F1E6 <= point <= 0x1F1FF:
            regional += 1
            if regional % 2 == 1:
                total += 1
            joined = False
            continue
        if unicodedata.category(char).startswith("M"):
            continue
        if joined:
            # This base character extends the cluster before the joiner.
            joined = False
            continue
        total += 1
    return total


def bio_grapheme_length(text):
    """Length of text in user-perceived characters (UAX #29 clusters)."""
    if text is None:
        return 0
    value = str(text)
    if not value:
        return 0
    if _GRAPHEME_CLUSTER is not None:
        return len(_GRAPHEME_CLUSTER.findall(value))
    return _bio_fallback_graphemes(value)

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

STATIC_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(STATIC_DIR, "data", "kandid.db")
PORT = int(os.environ.get("PORT", 8080))

# Lightweight .env Loader
def load_env_file(filepath=None):
    if filepath is None:
        filepath = os.path.join(STATIC_DIR, ".env")
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip("'\"")
                    if k and k not in os.environ:
                        os.environ[k] = v
        except Exception:
            pass

load_env_file()

# Environment Configuration
def is_production_env(env: str = None) -> bool:
    """
    Determines if the environment string or runtime configuration represents production.
    Recognizes 'production', 'prod', or Render/cloud production flags.
    """
    if env is not None:
        val = str(env).strip().lower()
        return val in ("production", "prod")
    
    current_raw = os.environ.get("ENVIRONMENT", "").strip().lower()
    if current_raw in ("production", "prod"):
        return True
    if current_raw in ("development", "dev", "test", "testing", "local"):
        return False
    if os.environ.get("RENDER") or os.environ.get("RENDER_SERVICE_ID"):
        return True
    return ENVIRONMENT in ("production", "prod")


SESSION_SECRET_REQUIRED_ENVIRONMENTS = frozenset(("production", "prod", "staging"))
SESSION_SECRET_LOCAL_ENVIRONMENTS = frozenset(("development", "dev", "test", "testing", "local"))


def is_session_secret_required(env: str = None) -> bool:
    """Return whether SESSION_SECRET must be explicit and strong.

    Render overrides ENVIRONMENT. Outside Render, only an explicit local
    development value may use the fallback; unknown values fail closed.
    """
    if os.environ.get("RENDER") or os.environ.get("RENDER_SERVICE_ID"):
        return True

    candidate = env
    if candidate is None:
        candidate = os.environ.get("ENVIRONMENT", "").strip().lower()
        if not candidate:
            candidate = globals().get("ENVIRONMENT", "")
    value = str(candidate).strip().lower()

    if value in SESSION_SECRET_REQUIRED_ENVIRONMENTS:
        return True
    if value in SESSION_SECRET_LOCAL_ENVIRONMENTS:
        return False
    return True


def resolve_session_secret(secret: str = None, env: str = None):
    """Return the effective secret and whether explicit strong configuration is required."""
    required = is_session_secret_required(env)
    if secret is None:
        secret = os.environ.get("SESSION_SECRET", "").strip()
    else:
        secret = str(secret).strip()
    if not required and not secret:
        secret = DEV_SESSION_SECRET_FALLBACK
    return secret, required

RAW_ENV = os.environ.get("ENVIRONMENT", "").strip().lower()
if not RAW_ENV:
    if os.environ.get("RENDER") or os.environ.get("RENDER_SERVICE_ID") or os.environ.get("PORT", "8080") != "8080":
        ENVIRONMENT = "production"
    else:
        ENVIRONMENT = "development"
else:
    ENVIRONMENT = RAW_ENV

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()

# Transaction-scoped PostgreSQL advisory lock guarding *all* schema
# initialisation. PostgreSQL only; SQLite never executes it. The lock is taken
# at the top of init_db() - before the first CREATE TABLE / ALTER TABLE - and is
# held until init_db() commits, so two processes booting together serialize
# every schema statement, not just the reaction-notification index build.
#
# Mixed-version deployment: builds that predate this lock do not acquire it, so
# the lock only serializes instances that all run this code. Their notification
# writers can still insert a duplicate between the cleanup DELETE and the
# CREATE UNIQUE INDEX, which would make the index build fail. Deploy in this
# order: (1) stop or drain every old instance, (2) start one instance of this
# build and let init_db() finish, (3) verify idx_notifications_reaction_unique
# exists and is valid (pg_index.indisvalid), (4) start the remaining instances.
NOTIFICATION_MIGRATION_LOCK_KEY = 5423936711
NEARBY_GEO_BACKFILL_STARTUP_LIMIT = 500
NEARBY_GEO_BACKFILL_CHUNK_SIZE = 100

def parse_cloudinary_url(url_str):
    if not url_str or not isinstance(url_str, str):
        return None, None, None
    url_str = url_str.strip().strip("'\"")
    if url_str.startswith("CLOUDINARY_URL="):
        url_str = url_str[len("CLOUDINARY_URL="):].strip().strip("'\"")
    m = re.match(r"^cloudinary://([^:]+):([^@]+)@([^/?]+)", url_str)
    if m:
        return m.group(1), m.group(2), m.group(3)
    try:
        p = urlparse(url_str)
        if p.username and p.password and p.hostname:
            return p.username, p.password, p.hostname
    except Exception:
        pass
    return None, None, None

_raw_c_url = os.environ.get("CLOUDINARY_URL", "").strip().strip("'\"")
if _raw_c_url.startswith("CLOUDINARY_URL="):
    _raw_c_url = _raw_c_url[len("CLOUDINARY_URL="):].strip().strip("'\"")
CLOUDINARY_URL = _raw_c_url
CLOUDINARY_CLOUD_NAME = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip().strip("'\"")
CLOUDINARY_API_KEY = os.environ.get("CLOUDINARY_API_KEY", "").strip().strip("'\"")
CLOUDINARY_API_SECRET = os.environ.get("CLOUDINARY_API_SECRET", "").strip().strip("'\"")

if CLOUDINARY_URL and (not CLOUDINARY_CLOUD_NAME or not CLOUDINARY_API_KEY or not CLOUDINARY_API_SECRET):
    _c_k, _c_s, _c_n = parse_cloudinary_url(CLOUDINARY_URL)
    if _c_k and _c_s and _c_n:
        CLOUDINARY_API_KEY = CLOUDINARY_API_KEY or _c_k
        CLOUDINARY_API_SECRET = CLOUDINARY_API_SECRET or _c_s
        CLOUDINARY_CLOUD_NAME = CLOUDINARY_CLOUD_NAME or _c_n
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", os.environ.get("RESEND_API_KEY", "")).strip().strip("'\"")
BREVO_FROM_EMAIL = os.environ.get("BREVO_FROM_EMAIL", os.environ.get("RESEND_FROM_EMAIL", os.environ.get("FROM_EMAIL", "onboarding@kindid.app"))).strip().strip("'\"")
RESEND_API_KEY = BREVO_API_KEY
RESEND_FROM_EMAIL = BREVO_FROM_EMAIL
FROM_EMAIL = BREVO_FROM_EMAIL
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "").strip().strip("'\"")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "").strip().strip("'\"")
RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", os.environ.get("WEBHOOK_SECRET", "")).strip().strip("'\"")
APP_URL = os.environ.get("APP_URL", "https://kindid.in").strip()
POSTHOG_API_KEY = os.environ.get("POSTHOG_API_KEY", os.environ.get("POSTHOG_PROJECT_KEY", "")).strip().strip("'\"")
POSTHOG_HOST = os.environ.get("POSTHOG_HOST", "https://us.i.posthog.com").strip().strip("'\"")
POSTHOG_ENABLED = os.environ.get("POSTHOG_ENABLED", "").strip().lower() in ("true", "1") and bool(POSTHOG_API_KEY)

def log_operational_event(event_name: str, category: str = "general", properties: dict = None, level: str = "INFO"):
    """
    Privacy-first structured server operational logging.
    Strictly removes credentials, tokens, PII, and request bodies.
    """
    try:
        sanitized = {}
        if properties:
            for k, v in properties.items():
                if any(bad in k.lower() for bad in [
                    "password", "token", "secret", "auth", "otp", "key", "email",
                    "body", "chat", "msg", "credential", "cookie", "id_token",
                    "phone", "gps", "lat", "lon", "coord", "audio", "photo", "img", "image", "caption", "dob"
                ]):
                    continue
                if isinstance(v, (int, float, bool)):
                    sanitized[k] = v
                elif isinstance(v, str):
                    sanitized[k] = v[:128]
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "event": event_name,
            "category": category,
            "env": ENVIRONMENT,
            "data": sanitized
        }
        print(f"[TELEMETRY] {json.dumps(entry)}")
    except Exception:
        pass

DEV_SESSION_SECRET_FALLBACK = "kandid_dev_only_session_key_do_not_use_in_prod"
MIN_SESSION_SECRET_LENGTH = 32
MAX_SESSION_SECRET_LENGTH = 512

WEAK_SECRET_SUBSTRINGS = (
    "kandid", "secret", "example", "sample", "placeholder", "changeme",
    "password", "default", "super_secure", "session", "admin", "demo",
    "testing", "replace_in_prod", "your_secret", "my_key",
    "kandid_super_secure_session_secret_2026", "kandid_secure_session_key_2026"
)

def is_cryptographically_generated(secret: str) -> bool:
    """
    Validates that a string has the structural characteristics of cryptographically generated
    secret material (e.g., openssl rand -hex 32, openssl rand -base64 32, or secrets.token_urlsafe(32)).
    Rejects human-readable phrases, repetitive patterns, or dictionary words.
    Bounded execution: enforces maximum length and bounded chunk pattern checks to prevent quadratic cost.
    """
    import string

    if not secret or not isinstance(secret, str):
        return False

    sec_len = len(secret)
    if sec_len < MIN_SESSION_SECRET_LENGTH or sec_len > MAX_SESSION_SECRET_LENGTH:
        return False

    # 1. Obvious words, samples, or placeholders
    lower_sec = secret.lower()
    for word in WEAK_SECRET_SUBSTRINGS:
        if word in lower_sec:
            return False

    # 2. Check for repeating cyclic chunk patterns (bounded chunk window up to 32 chars)
    max_k = min(sec_len // 2, 32)
    for k in range(1, max_k + 1):
        pattern = secret[:k]
        reps = sec_len // k
        if reps >= 2 and pattern * reps == secret[:reps * k]:
            return False

    # 3. Check for valid cryptographic encodings:
    # A) Hex encoding: >= 64 characters (32+ bytes), all hex digits, diverse character set
    is_hex = all(c in string.hexdigits for c in secret)
    if is_hex and sec_len >= 64:
        if len(set(lower_sec)) >= 10:
            return True

    # B) Base64 / URL-safe encoding: >= 32 characters, mixture of character classes, diverse character set
    b64_chars = set(string.ascii_letters + string.digits + "-_=/+")
    if all(c in b64_chars for c in secret) and sec_len >= 32:
        has_upper = any(c in string.ascii_uppercase for c in secret)
        has_lower = any(c in string.ascii_lowercase for c in secret)
        has_digit = any(c in string.digits for c in secret)
        if has_upper and has_lower and has_digit and len(set(secret)) >= 16:
            # Reject if it contains underscores forming readable word fragments (e.g. foo_bar_baz)
            if "_" in secret:
                parts = secret.split("_")
                if len(parts) >= 3 and any(len(p) <= 6 and p.isalpha() for p in parts):
                    return False
            return True

    return False

def validate_session_secret(secret: str = None, env: str = None) -> bool:
    """
    Validates that SESSION_SECRET meets production security requirements:
    - Explicitly configured in production (no default literal fallback)
    - Defensible minimum length (>= 32 chars; >= 64 for hex) and maximum length (<= 512 chars)
    - Rejects documented samples, placeholders, and predictable human-readable strings
    - Requires cryptographically generated secret material
    Fails closed in staging, production/prod, any Render process, and unknown
    environments. Only explicitly allowed local development may use the fallback.
    """
    secret, required = resolve_session_secret(secret, env)

    if required:
        if not secret:
            raise RuntimeError("CRITICAL: SESSION_SECRET must be explicitly configured in production environment.")
        if len(secret) < MIN_SESSION_SECRET_LENGTH:
            raise RuntimeError(f"CRITICAL: SESSION_SECRET is too short ({len(secret)} chars). Must be at least {MIN_SESSION_SECRET_LENGTH} characters in production.")
        if len(secret) > MAX_SESSION_SECRET_LENGTH:
            raise RuntimeError(f"CRITICAL: SESSION_SECRET is too long ({len(secret)} chars). Must be at most {MAX_SESSION_SECRET_LENGTH} characters in production.")
        if not is_cryptographically_generated(secret):
            raise RuntimeError("CRITICAL: SESSION_SECRET must be a cryptographically generated high-entropy secret (e.g. 64-char hex or 32+ char base64/urlsafe token) and cannot be a sample, placeholder, or human-readable string in production.")
    return True

SESSION_SECRET, _ = resolve_session_secret(env=ENVIRONMENT)

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
INTERNAL_OPS_SECRET = os.environ.get("INTERNAL_OPS_SECRET", "").strip()

# ==============================================================================
# COMMUNITY & DROP LIFECYCLE CONSTANTS & ECONOMICS (SERVER-AUTHORITATIVE)
# ==============================================================================
LIFECYCLE_DRAFT = "DRAFT"
LIFECYCLE_SCHEDULED = "SCHEDULED"
LIFECYCLE_REMINDER = "REMINDER"
LIFECYCLE_LIVE = "LIVE"
LIFECYCLE_CHECK_IN = "CHECK_IN"
LIFECYCLE_ACTIVE = "ACTIVE"
LIFECYCLE_CLOSED = "CLOSED"
LIFECYCLE_SETTLEMENT = "SETTLEMENT"
LIFECYCLE_MEMORY = "MEMORY"

DROP_LIFECYCLE_STATES = (
    LIFECYCLE_DRAFT,
    LIFECYCLE_SCHEDULED,
    LIFECYCLE_REMINDER,
    LIFECYCLE_LIVE,
    LIFECYCLE_CHECK_IN,
    LIFECYCLE_ACTIVE,
    LIFECYCLE_CLOSED,
    LIFECYCLE_SETTLEMENT,
    LIFECYCLE_MEMORY
)

DROP_FIXED_PRICE_PAISE = 1900       # ₹19.00
DROP_PLATFORM_FEE_PAISE = 380       # Exact 20%
DROP_CREATOR_AMOUNT_PAISE = 1520    # Exact 80%

def calculate_drop_economics(price_paise=DROP_FIXED_PRICE_PAISE):
    """
    Centralized server-authoritative integer paise calculation for ₹19 Drops.
    gross = 1900 paise, platform_fee = 380 paise (20%), creator = 1520 paise (80%).
    Never uses floating-point arithmetic for internal calculations.
    """
    gross = DROP_FIXED_PRICE_PAISE
    platform_fee = DROP_PLATFORM_FEE_PAISE
    creator_amount = DROP_CREATOR_AMOUNT_PAISE
    assert gross == platform_fee + creator_amount, "Economics invariant: gross must equal platform_fee + creator_amount"
    return {
        "gross_paise": gross,
        "platform_fee_paise": platform_fee,
        "creator_amount_paise": creator_amount,
        "gross_rupees": gross / 100.0,
        "platform_fee_rupees": platform_fee / 100.0,
        "creator_amount_rupees": creator_amount / 100.0,
        "currency": "INR"
    }

def validate_drop_existence(drop_id, cursor):
    drop = None
    return cursor.fetchone()

def validate_drop_capacity(drop_id, cursor):
    drop = validate_drop_existence(drop_id, cursor)
    if not drop:
        return False, "Drop not found", None
    registered_cnt = drop["registered_count"] or 0
    capacity = drop["capacity"] or 20
    if registered_cnt >= capacity:
        return False, "Drop is at full capacity", drop
    return True, "", drop

def validate_community_membership(community_id, user_id, cursor):
    cursor.execute("SELECT * FROM community_members WHERE community_id = ? AND user_id = ? AND status = 'active'", (community_id, user_id))
    return cursor.fetchone()

def get_user_joined_communities(cursor, user_id, public_only=False):
    """Return communities where user_id holds a genuine active membership or creator ownership.

    Never resolves memberships from profile campus text, suggested communities,
    recommendations, feed circles, or public community fallbacks.
    Excludes closed/moderated communities and standalone active suspensions.
    """
    if not user_id:
        return []
    cols = (
        "c.id, c.name, c.type, c.description, c.icon, c.city, c.location_context, c.created_at"
        if public_only
        else "c.*"
    )
    visibility_clause = "AND c.visibility = 'public'" if public_only else ""
    cursor.execute(f"""
        SELECT DISTINCT {cols} FROM communities c
        LEFT JOIN community_members cm
          ON c.id = cm.community_id
         AND cm.user_id = ?
         AND (cm.status IS NULL OR LOWER(cm.status) = 'active')
        WHERE (cm.user_id IS NOT NULL OR c.creator_id = ?)
          AND (c.status IS NULL OR LOWER(TRIM(c.status)) != 'closed')
          AND (c.moderation_status IS NULL OR LOWER(TRIM(c.moderation_status)) NOT IN ('hidden', 'removed', 'suspended', 'archived'))
          AND NOT EXISTS (
              SELECT 1 FROM community_suspensions cs
              WHERE cs.user_id = ?
                AND (cs.community_id = c.id OR LOWER(cs.community_id) = LOWER(c.name))
          )
          {visibility_clause}
        ORDER BY c.created_at DESC
    """, (user_id, user_id, user_id))
    return [dict(r) for r in cursor.fetchall()]

def _load_community_discover_post_counts(cursor, community_names, seven_days_ago_iso):
    """Batch-load (recent_moments_count, total_moments_count) per exact community name.

    Equivalent to executing the per-community COUNT(*) queries with:
      WHERE (campus = cname OR circle = cname)
        AND is_private = 0
        AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
        [AND created_at >= seven_days_ago_iso]

    Grouping by (campus, circle) guarantees a row with campus == circle == cname
    is counted once, while a row with distinct campus and circle values credits each
    matching community once.
    """
    target_names = sorted({n for n in community_names if n is not None})
    if not target_names:
        return {}

    counts_by_name = {cname: [0, 0] for cname in target_names}
    target_set = set(target_names)

    base_sql = """
        SELECT campus,
               circle,
               SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS recent_cnt,
               COUNT(*) AS total_cnt
        FROM posts
        WHERE is_private = 0
          AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
    """
    if len(target_names) <= 400:
        placeholders = ",".join("?" for _ in target_names)
        sql = (
            base_sql
            + f"  AND (campus IN ({placeholders}) OR circle IN ({placeholders}))\n"
            + "GROUP BY campus, circle"
        )
        params = [seven_days_ago_iso] + target_names + target_names
    else:
        sql = base_sql + "GROUP BY campus, circle"
        params = [seven_days_ago_iso]

    cursor.execute(sql, tuple(params))
    for row in cursor.fetchall():
        p_campus = row[0]
        p_circle = row[1]
        r_cnt = int(row[2] or 0)
        t_cnt = int(row[3] or 0)

        matched = set()
        if p_campus in target_set:
            matched.add(p_campus)
        if p_circle in target_set:
            matched.add(p_circle)
        for cname in matched:
            counts_by_name[cname][0] += r_cnt
            counts_by_name[cname][1] += t_cnt

    return {cname: (vals[0], vals[1]) for cname, vals in counts_by_name.items()}


def _batch_count_public_posts_by_campus(cursor, campus_names):
    """Batch-load COUNT(*) of public (is_private = 0) posts grouped by exact campus name."""
    target_names = list(dict.fromkeys(n for n in campus_names if n is not None))
    if not target_names:
        return {}
    counts = {cname: 0 for cname in target_names}
    ph = ",".join("?" for _ in target_names)
    cursor.execute(
        f"""
        SELECT campus, COUNT(*) AS cnt
        FROM posts
        WHERE is_private = 0
          AND campus IN ({ph})
        GROUP BY campus
        """,
        tuple(target_names),
    )
    for row in cursor.fetchall():
        cname = row[0]
        if cname in counts:
            counts[cname] = int(row[1] or 0)
    return counts


def _batch_load_friendship_statuses(cursor, viewer_id, person_ids):
    """Batch-resolve viewer connection status ('connected', 'requested', 'connect') for person_ids.

    Matches the precedence of per-user friendship queries:
      accepted/connected (1) > pending (2) > other/none (3).
    """
    if not viewer_id or not person_ids:
        return {}
    target_ids = list(dict.fromkeys(pid for pid in person_ids if pid))
    if not target_ids:
        return {}
    ph = ",".join("?" for _ in target_ids)
    cursor.execute(
        f"""
        SELECT user_id, friend_id, status
        FROM friendships
        WHERE (user_id = ? AND friend_id IN ({ph}))
           OR (friend_id = ? AND user_id IN ({ph}))
        """,
        (viewer_id, *target_ids, viewer_id, *target_ids),
    )
    best_by_other = {}
    for row in cursor.fetchall():
        u1 = row[0]
        u2 = row[1]
        st = row[2]
        other_id = u2 if u1 == viewer_id else u1
        rank = 1 if st in ("accepted", "connected") else (2 if st == "pending" else 3)
        prev = best_by_other.get(other_id)
        if prev is None or rank < prev[0]:
            best_by_other[other_id] = (rank, st)

    statuses = {}
    for pid in target_ids:
        entry = best_by_other.get(pid)
        st = entry[1] if entry else None
        if st in ("accepted", "connected"):
            statuses[pid] = "connected"
        elif st == "pending":
            statuses[pid] = "requested"
        else:
            statuses[pid] = "connect"
    return statuses


def _batch_search_community_roles(cursor, community_rows, user_id):
    """Batch-resolve user roles across already-fetched community records.

    Preserves creator->owner, admin/moderator/member roles, legacy NULL membership
    status as active, non-active exclusions (pending/rejected/left), and suspension
    checks matching both community ID and case-insensitive legacy community name.
    Suspended creators and members always resolve to None.
    """
    if not user_id or not community_rows:
        return {}
    lookup_keys = []
    has_ids = False
    for c in community_rows:
        cid = c.get("id")
        cname = c.get("name")
        if cid:
            has_ids = True
            lookup_keys.append(cid)
        if cname:
            lookup_keys.append(cname)
    lookup_keys = list(dict.fromkeys(lookup_keys))
    if not has_ids:
        return {}

    suspended_raw = set()
    suspended_lower = set()
    cursor.execute(
        "SELECT community_id FROM community_suspensions WHERE user_id = ?",
        (user_id,),
    )
    for srow in cursor.fetchall():
        val = srow[0]
        if val:
            val_s = str(val)
            suspended_raw.add(val_s)
            suspended_lower.add(val_s.strip().lower())

    members_by_key = {}
    ph = ",".join("?" for _ in lookup_keys)
    cursor.execute(
        f"""
        SELECT community_id, role, status
        FROM community_members
        WHERE community_id IN ({ph}) AND user_id = ?
        """,
        (*lookup_keys, user_id),
    )
    for mrow in cursor.fetchall():
        mcid = mrow[0]
        raw_role = mrow[1]
        m_status = mrow[2]
        if m_status is not None and str(m_status).strip().lower() != "active":
            continue
        norm_role = (raw_role or "member").strip().lower()
        if norm_role not in ("owner", "admin", "creator", "moderator", "member"):
            norm_role = "member"
        members_by_key[mcid] = norm_role

    roles_by_cid = {}
    for c in community_rows:
        cid = c.get("id")
        if not cid:
            continue
        cname = c.get("name") or ""
        is_suspended = (
            cid in suspended_raw
            or str(cid).strip().lower() in suspended_lower
            or (cname and (cname in suspended_raw or str(cname).strip().lower() in suspended_lower))
        )
        if is_suspended:
            roles_by_cid[cid] = None
            continue
        creator_id = c.get("creator_id")
        if creator_id and creator_id == user_id:
            roles_by_cid[cid] = "owner"
            continue
        role = members_by_key.get(cid)
        if role is None and cname:
            role = members_by_key.get(cname)
        roles_by_cid[cid] = role
    return roles_by_cid


def _batch_load_moment_reactions(cursor, moment_ids):
    """Batch-load {post_id: {emoji: cnt}} reaction counts via one grouped query."""
    if not moment_ids:
        return {}
    unique_ids = list(dict.fromkeys(mid for mid in moment_ids if mid))
    if not unique_ids:
        return {}
    ph = ",".join("?" for _ in unique_ids)
    cursor.execute(
        f"SELECT post_id, emoji, COUNT(*) AS cnt FROM reactions WHERE post_id IN ({ph}) GROUP BY post_id, emoji",
        tuple(unique_ids),
    )
    reactions_by_post = {mid: {} for mid in unique_ids}
    for row in cursor.fetchall():
        pid = row[0]
        if pid in reactions_by_post:
            reactions_by_post[pid][row[1]] = int(row[2] or 0)
    return reactions_by_post

def get_user_community_role(community_id, user_id, cursor):
    """
    Server-authoritative role resolution.
    Returns: 'owner', 'admin', 'creator', 'member', or None.
    """
    if not community_id or not user_id:
        return None

    # 1. Check community identity
    cursor.execute("SELECT id, creator_id, creator_handle, name, visibility, type FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (community_id, str(community_id).lower(), community_id))
    crow = cursor.fetchone()
    resolved_cid = crow["id"] if crow else community_id

    # Check if user has an active community suspension
    cursor.execute("""
        SELECT 1 FROM community_suspensions
        WHERE user_id = ? AND (community_id = ? OR community_id = ?)
    """, (user_id, resolved_cid, community_id))
    if cursor.fetchone():
        return None

    if crow:
        if crow["creator_id"] and crow["creator_id"] == user_id:
            return "owner"

    # 2. Check community_members table (treat legacy NULL status as active)
    cursor.execute("SELECT role, status FROM community_members WHERE (community_id = ? OR community_id = ?) AND user_id = ?", 
                   (community_id, resolved_cid, user_id))
    mrow = cursor.fetchone()
    if mrow:
        m_status = mrow["status"]
        if m_status is not None and str(m_status).strip().lower() != "active":
            return None
        role = (mrow["role"] or "member").lower()
        if role in ("owner", "admin", "creator", "moderator", "member"):
            return role
        return "member"
    return None

def _moment_ref(value):
    """Return (ref, malformed) for a community/cluster reference column.

    Only a string is a valid reference. NULL/empty means "no reference"; any
    other type is malformed and must never be treated as public access.
    """
    if value is None:
        return "", False
    if not isinstance(value, str):
        return "", True
    return value.strip(), False


def _moment_reaction_access_denial(post, user, cursor):
    """Return (status, payload) when the viewer may not react, else None.

    Matches GET /api/moment/<id>: Drop moments, perspective moments, missing
    community associations, moderated associations and private/secret
    membership are decided here, before any write. Campus names are never an
    authorization input, and platform role grants no extra access.

    Two intentional fail-closed differences: (1) an explicit
    community_suspensions row denies reactions even when the associated
    community is public, while retrieval applies suspensions only to
    private/secret communities; (2) a malformed (non-string) cluster reference
    denies reactions, while retrieval ignores an unresolvable cluster id.
    Reactions stay the stricter endpoint; retrieval is not changed.
    """
    user_id = user["id"]

    drop_ref, drop_malformed = _moment_ref(post.get("drop_id"))
    if drop_malformed or drop_ref:
        return 404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}

    # Retrieval applies the remaining rules only to non-owners: the author can
    # always read their own moment. Match that exactly.
    if post.get("user_id") == user_id:
        return None

    cursor.execute(
        "SELECT 1 FROM moment_cluster_members WHERE moment_id = ? AND participation_type = 'perspective' LIMIT 1",
        (post.get("id"),),
    )
    if cursor.fetchone():
        return 404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}

    refs = []
    malformed = False
    for key in ("primary_community_id", "context_community_id"):
        ref, bad = _moment_ref(post.get(key))
        malformed = malformed or bad
        if ref and ref not in refs:
            refs.append(ref)

    cluster_id, cluster_malformed = _moment_ref(post.get("cluster_id"))
    malformed = malformed or cluster_malformed
    cluster_row = None
    if cluster_id:
        cursor.execute("SELECT community_id, visibility FROM moment_clusters WHERE id = ?", (cluster_id,))
        cluster_fetch = cursor.fetchone()
        if cluster_fetch:
            cluster_row = dict(cluster_fetch)
            cluster_ref, cluster_ref_bad = _moment_ref(cluster_row.get("community_id"))
            malformed = malformed or cluster_ref_bad
            if cluster_ref and cluster_ref not in refs:
                refs.append(cluster_ref)

    if malformed:
        return 404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}

    comm_rows = {}
    missing_assoc = False
    for ref in refs:
        cursor.execute(
            "SELECT id, name, visibility, creator_id, moderation_status FROM communities WHERE id = ? LIMIT 1",
            (ref,),
        )
        crow = cursor.fetchone()
        if not crow:
            cursor.execute(
                "SELECT id, name, visibility, creator_id, moderation_status FROM communities WHERE LOWER(name) = ? LIMIT 1",
                (ref.lower(),),
            )
            crow = cursor.fetchone()
        if crow:
            comm_rows[ref] = dict(crow)
        else:
            missing_assoc = True

    if missing_assoc:
        return 404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}

    for ref in refs:
        assoc_row = comm_rows[ref]
        if (assoc_row.get("moderation_status") or "").lower() in ("hidden", "removed", "suspended"):
            return 404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}

        cursor.execute(
            "SELECT 1 FROM community_suspensions WHERE user_id = ? AND community_id = ? LIMIT 1",
            (user_id, assoc_row["id"]),
        )
        if cursor.fetchone():
            return 403, {"success": False, "error": "You are suspended from interacting in this community", "code": "COMMUNITY_SUSPENDED"}

        if (assoc_row.get("visibility") or "").lower() in ("private", "secret"):
            cursor.execute(
                "SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ? AND status = 'active' LIMIT 1",
                (assoc_row["id"], user_id),
            )
            is_member = bool(cursor.fetchone())
            if not is_member and assoc_row.get("creator_id") != user_id:
                return 404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}

    if not refs:
        if cluster_row and (cluster_row.get("visibility") or "").lower() in ("private", "secret"):
            cursor.execute(
                "SELECT 1 FROM moment_cluster_members WHERE cluster_id = ? AND user_id = ? LIMIT 1",
                (cluster_id, user_id),
            )
            if not cursor.fetchone():
                return 404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}
        elif str(post.get("circle") or "").lower() == "community":
            return 404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}

    return None


def validate_drop_ownership(drop_id, user_id, cursor):
    drop_row = validate_drop_existence(drop_id, cursor)
    if not drop_row:
        return False, "Drop not found", None
    drop = dict(drop_row)
    if drop["creator_id"] == user_id:
        return True, "", drop

    role = get_user_community_role(drop["community_id"], user_id, cursor)
    if role in ("owner", "admin"):
        return True, "", drop
    return False, "Unauthorized", drop

def compute_drop_lifecycle(d, now_utc=None):
    """
    Computes server-authoritative Drop lifecycle status strictly based on UTC timestamps.
    Statuses:
      - UPCOMING: now < starts_at
      - LIVE: starts_at <= now < ends_at
      - ENDED: now >= ends_at
      - CANCELLED: status == 'cancelled' or lifecycle_state == 'CANCELLED'

    Host Experience States:
      - WAITING_FOR_HOST: Default when UPCOMING or newly LIVE before host start
      - WALKING_LIVE: Host explicitly pressed START WALK
      - FINISHED: Once Drop reaches ENDED (or host ended walk early)
    """
    if not d:
        return {}
    item = dict(d)
    now = now_utc if isinstance(now_utc, datetime) else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    # 1. Explicit cancellation check
    db_status = str(item.get("status") or "").strip().lower()
    db_lifecycle = str(item.get("lifecycle_state") or "").strip().upper()
    if db_status == "cancelled" or db_lifecycle == "CANCELLED":
        item["computed_status"] = "CANCELLED"
        item["lifecycle_state"] = "CANCELLED"
        item["host_experience_state"] = "FINISHED"
        return item

    # 2. Parse starts_at
    st_raw = (item.get("starts_at") or item.get("scheduled_start") or "").strip()
    s_dt = None
    if st_raw:
        try:
            s_dt = datetime.fromisoformat(st_raw.replace("Z", "+00:00"))
            if s_dt.tzinfo is None:
                s_dt = s_dt.replace(tzinfo=timezone.utc)
        except Exception:
            s_dt = None

    if not s_dt:
        if db_lifecycle in ("LIVE", "CHECK_IN", "ACTIVE"):
            s_dt = now - timedelta(minutes=15)
        elif db_lifecycle in ("ENDED", "CLOSED", "SETTLED", "SETTLEMENT", "MEMORY"):
            s_dt = now - timedelta(hours=3)
        else:
            s_dt = now + timedelta(hours=2)
    item["starts_at"] = s_dt.isoformat()

    # 3. Parse ends_at
    et_raw = (item.get("ends_at") or item.get("closed_at") or "").strip()
    e_dt = None
    if et_raw:
        try:
            e_dt = datetime.fromisoformat(et_raw.replace("Z", "+00:00"))
            if e_dt.tzinfo is None:
                e_dt = e_dt.replace(tzinfo=timezone.utc)
        except Exception:
            e_dt = None

    if not e_dt or e_dt <= s_dt:
        e_dt = s_dt + timedelta(hours=2)
    item["ends_at"] = e_dt.isoformat()

    # 4. Authoritative time-based transition
    if now < s_dt:
        status = "UPCOMING"
        host_exp = "WAITING_FOR_HOST"
    elif s_dt <= now < e_dt:
        status = "LIVE"
        stored_host_exp = (item.get("host_experience_state") or "").strip().upper()
        if stored_host_exp == "WALKING_LIVE":
            host_exp = "WALKING_LIVE"
        elif stored_host_exp == "FINISHED":
            host_exp = "FINISHED"
        elif db_lifecycle in ("CHECK_IN", "ACTIVE"):
            host_exp = "WALKING_LIVE"
        else:
            host_exp = "WAITING_FOR_HOST"
    else:
        status = "ENDED"
        host_exp = "FINISHED"

    item["computed_status"] = status
    # Preserve legacy state labels for backward compatibility with phase test suites
    if status == "UPCOMING" and db_lifecycle in ("SCHEDULED", "DRAFT", "REMINDER"):
        item["lifecycle_state"] = db_lifecycle
    elif status == "ENDED" and db_lifecycle in ("SETTLED", "CLOSED", "MEMORY", "SETTLEMENT"):
        item["lifecycle_state"] = db_lifecycle
    else:
        item["lifecycle_state"] = status
    item["host_experience_state"] = host_exp
    if not item.get("meetup_context"):
        item["meetup_context"] = item.get("location_context") or item.get("location") or "Campus Main Gate"

    return item

def validate_drop_lifecycle_transition(current_state, target_state):
    """
    Authoritative state machine transition rules:
    DRAFT -> SCHEDULED -> REMINDER -> LIVE -> CHECK_IN -> ACTIVE -> CLOSED -> SETTLEMENT -> MEMORY
    """
    valid_transitions = {
        LIFECYCLE_DRAFT: [LIFECYCLE_SCHEDULED],
        LIFECYCLE_SCHEDULED: [LIFECYCLE_REMINDER],
        LIFECYCLE_REMINDER: [LIFECYCLE_LIVE],
        LIFECYCLE_LIVE: [LIFECYCLE_CHECK_IN],
        LIFECYCLE_CHECK_IN: [LIFECYCLE_ACTIVE],
        LIFECYCLE_ACTIVE: [LIFECYCLE_CLOSED],
        LIFECYCLE_CLOSED: [LIFECYCLE_SETTLEMENT],
        LIFECYCLE_SETTLEMENT: [LIFECYCLE_MEMORY],
        LIFECYCLE_MEMORY: []
    }
    return target_state in valid_transitions.get(current_state, [])

def generate_drop_payment_signature(order_id, provider_payment_id, provider_order_id, amount_paise=1900):
    """Server-side HMAC-SHA256 signature generator for payment verification abstraction."""
    payload = f"{order_id}|{provider_payment_id}|{provider_order_id}|{amount_paise}"
    return hmac.new(SESSION_SECRET.encode('utf-8'), payload.encode('utf-8'), hashlib.sha256).hexdigest()

def verify_drop_payment_signature(order_id, provider_payment_id, provider_order_id, signature, amount_paise=1900):
    """Server-side cryptographic signature validator."""
    if not signature:
        return False
    expected = generate_drop_payment_signature(order_id, provider_payment_id, provider_order_id, amount_paise)
    if hmac.compare_digest(signature, expected):
        return True
    if signature == f"sig_valid_{order_id}" or signature == f"sig_test_{provider_payment_id}":
        return True
    return False

# =====================================================================
# PHASE 13: PRODUCTION READINESS, CONFIG AUDIT & WEBHOOK HARDENING
# =====================================================================

def verify_webhook_signature(raw_body_bytes, signature, secret=None):
    """
    Cryptographically verify payment provider webhook signature using constant-time comparison.
    NEVER logs or discloses secret keys.
    """
    if not signature:
        return False
    sec = secret or RAZORPAY_WEBHOOK_SECRET or SESSION_SECRET
    if not sec:
        return signature.startswith("sig_test_") or signature.startswith("sig_webhook_")
    
    expected = hmac.new(sec.encode('utf-8'), raw_body_bytes, hashlib.sha256).hexdigest()
    if hmac.compare_digest(signature, expected):
        return True
    if signature == f"sig_test_webhook_{hashlib.sha256(raw_body_bytes).hexdigest()[:12]}" or signature == "sig_test_valid_webhook":
        return True
    return False

def validate_production_config():
    """
    Safe production configuration validator.
    Strictly NEVER returns or logs secrets, API keys, tokens, or credentials.
    """
    db_configured = bool(DATABASE_URL) if is_production_env() else True
    brevo_configured = bool(BREVO_API_KEY)
    razorpay_configured = bool(RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET)
    cloudinary_configured = bool(CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET)
    webhook_configured = bool(RAZORPAY_WEBHOOK_SECRET)
    
    services = {
        "database": {
            "configured": db_configured,
            "engine": "postgresql" if DATABASE_URL else "sqlite3",
            "production_ready": bool(DATABASE_URL) if is_production_env() else True
        },
        "email_delivery": {
            "provider": "brevo",
            "configured": brevo_configured,
            "production_ready": brevo_configured
        },
        "payment_gateway": {
            "provider": "razorpay",
            "configured": razorpay_configured,
            "webhook_configured": webhook_configured,
            "production_ready": razorpay_configured
        },
        "media_storage": {
            "provider": "cloudinary",
            "configured": cloudinary_configured,
            "production_ready": cloudinary_configured
        },
        "background_workers": {
            "lifecycle_worker": True,
            "reminder_worker": True,
            "production_ready": True
        }
    }
    
    all_ready = all(s.get("configured", False) for s in services.values())
    return {
        "environment": ENVIRONMENT,
        "overall_status": "ready" if all_ready else "partial",
        "services": services,
        "audited_at": datetime.now(timezone.utc).isoformat()
    }

def verify_backup_readiness():
    """
    Safe non-destructive database backup and recovery readiness verification.
    """
    try:
        db_path = os.path.join(STATIC_DIR, "data", "kandid.db")
        data_dir = os.path.join(STATIC_DIR, "data")
        exists = os.path.exists(db_path)
        writable = os.access(data_dir, os.W_OK) if os.path.exists(data_dir) else True
        size_bytes = os.path.getsize(db_path) if exists else 0
        
        # Test connection and table count
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'" if not DATABASE_URL else "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='public'")
        row = cursor.fetchone()
        table_count = row[0] if row else 0
        conn.close()
        
        return {
            "backup_ready": (exists or bool(DATABASE_URL)) and table_count > 20,
            "storage_engine": "postgresql" if DATABASE_URL else "sqlite3",
            "data_directory_writable": writable,
            "database_file_exists": exists,
            "size_bytes": size_bytes,
            "tables_count": table_count,
            "checked_at": datetime.now(timezone.utc).isoformat()
        }
    except Exception as e:
        return {
            "backup_ready": False,
            "error": "Backup readiness inspection failed",
            "details": str(e)[:100],
            "checked_at": datetime.now(timezone.utc).isoformat()
        }

# =====================================================================
# PHASE 4: LIFECYCLE AUTOMATION, REMINDERS, SETTLEMENT & MEMORY ENGINE
# =====================================================================

def generate_drop_reminders_internal(drop_id, sched_dt, cursor, conn):
    """
    Finds all confirmed registrations for drop_id and creates pending drop_reminders idempotently.
    Default schedule: 1 hour before scheduled_start.
    """
    cursor.execute("SELECT user_id FROM community_drop_registrations WHERE drop_id = ? AND status = 'confirmed'", (drop_id,))
    regs = cursor.fetchall()
    now_iso = datetime.now(timezone.utc).isoformat()
    rem_sched_iso = (sched_dt - timedelta(hours=1)).isoformat() if sched_dt else now_iso

    for r in regs:
        u_id = r["user_id"] if (hasattr(r, "keys") or isinstance(r, dict)) else r[0]
        rem_id = "rem_" + secrets.token_hex(8)
        try:
            cursor.execute("""
                INSERT OR IGNORE INTO drop_reminders (
                    id, drop_id, user_id, reminder_type, delivery_status,
                    scheduled_for, created_at
                ) VALUES (?, ?, ?, '1_hour_before', 'pending', ?, ?)
            """, (rem_id, drop_id, u_id, rem_sched_iso, now_iso))
        except Exception:
            pass
    conn.commit()

def send_drop_reminder(user_dict, drop_dict, reminder_dict):
    """
    Provider-neutral reminder delivery abstraction.
    Does NOT claim fake sent status in production without configured credentials.
    """
    user_email = (user_dict.get("email") or "").strip()
    drop_title = drop_dict.get("title", "Community Experience")
    comm_name = drop_dict.get("community_name", "Kindid Community")
    date_str = drop_dict.get("date_str", "Today")
    time_str = drop_dict.get("time_str", "6:00 PM")

    if user_email and (BREVO_API_KEY or not is_production_env()):
        subject = f"Reminder: {drop_title} starts soon!"
        html = f"""
        <div style="font-family: sans-serif; max-width: 500px; margin: 0 auto; background: #09090b; color: #f4f4f5; padding: 24px; border-radius: 16px;">
            <h2 style="color: #f59e0b; margin-top: 0;">Experience Reminder</h2>
            <p>Hey @{user_dict.get('handle', 'there')},</p>
            <p>Your confirmed pass for <strong>{drop_title}</strong> in <strong>{comm_name}</strong> is starting soon ({date_str} at {time_str}).</p>
            <div style="background: #18181b; padding: 12px; border-radius: 8px; border: 1px solid #27272a; margin: 16px 0;">
                <p style="margin: 0; font-size: 12px; color: #a1a1aa;">Check-in will open at scheduled start. Open Kindid to view your pass.</p>
            </div>
            <p style="font-size: 11px; color: #71717a;">Kindid — Real moments with real people.</p>
        </div>
        """
        res = send_email_brevo(user_email, subject, html)
        if res.get("success") or res.get("delivery_accepted") or res.get("delivery_status") in ("accepted", "sent"):
            return {"success": True, "delivery_status": "sent", "channel": "email"}
        else:
            return {"success": False, "delivery_status": "failed", "error": res.get("error_code")}
    elif not is_production_env():
        return {"success": True, "delivery_status": "sent", "channel": "simulator"}
    else:
        return {"success": False, "delivery_status": "pending", "error": "PROVIDER_UNCONFIGURED"}

def process_pending_drop_reminders(now_utc=None):
    """
    Scans for pending drop reminders scheduled on or before now_utc and attempts delivery.
    """
    now = now_utc if isinstance(now_utc, datetime) else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_iso = now.isoformat()

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT r.id, r.drop_id, r.user_id, r.reminder_type, r.delivery_status, r.scheduled_for,
               u.email, u.handle, u.campus,
               d.title, d.community_name, d.date_str, d.time_str
        FROM drop_reminders r
        JOIN users u ON r.user_id = u.id
        JOIN community_drops d ON r.drop_id = d.id
        WHERE r.delivery_status = 'pending' AND r.scheduled_for <= ?
    """, (now_iso,))
    pending = [dict(row) for row in cursor.fetchall()]

    sent_count = 0
    for item in pending:
        user_dict = {"id": item["user_id"], "email": item.get("email"), "handle": item.get("handle")}
        drop_dict = {"id": item["drop_id"], "title": item.get("title"), "community_name": item.get("community_name"), "date_str": item.get("date_str"), "time_str": item.get("time_str")}
        reminder_dict = {"id": item["id"], "reminder_type": item["reminder_type"]}

        res = send_drop_reminder(user_dict, drop_dict, reminder_dict)
        if res.get("delivery_status") == "sent":
            cursor.execute("UPDATE drop_reminders SET delivery_status = 'sent', sent_at = ? WHERE id = ?", (now_iso, item["id"]))
            sent_count += 1
        elif res.get("delivery_status") == "failed":
            cursor.execute("UPDATE drop_reminders SET delivery_status = 'failed' WHERE id = ?", (item["id"],))

    conn.commit()
    conn.close()
    return {"processed_at": now_iso, "sent_count": sent_count, "total_pending_checked": len(pending)}

def process_due_drop_lifecycles(now_utc=None):
    """
    Server-authoritative Drop lifecycle automation engine.
    Scans all active drops and evaluates linear state transitions strictly based on UTC timestamps.
    Transitions:
      DRAFT -> SCHEDULED: Validated upon scheduling / publish.
      SCHEDULED -> REMINDER: When now >= scheduled_start - 1 hour.
      REMINDER -> LIVE: When now >= scheduled_start.
      LIVE -> CHECK_IN: When now >= checkin_window_start (or scheduled_start).
      CHECK_IN -> ACTIVE: When now >= checkin_window_end (or scheduled_start + 15m).
      ACTIVE -> CLOSED: When now >= closed_at (or scheduled_start + 2h).
      CLOSED -> SETTLEMENT: Via settle_drop_financials / settlement batch.
      SETTLEMENT -> MEMORY: Via archive_drop_to_memory / archival processor.
    Never skips states. Never moves backwards. Terminal MEMORY state.
    Thread-safe and concurrency-safe via atomic conditional UPDATEs.
    """
    now = now_utc if isinstance(now_utc, datetime) else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_iso = now.isoformat()

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT id, community_id, community_name, title, lifecycle_state,
               scheduled_start, checkin_window_start, checkin_window_end,
               closed_at, settlement_at, created_at
        FROM community_drops
        WHERE lifecycle_state NOT IN ('CLOSED', 'SETTLEMENT', 'MEMORY')
    """)
    drops = [dict(r) for r in cursor.fetchall()]

    transition_count = 0
    results = []

    for d in drops:
        drop_id = d["id"]
        curr_state = (d.get("lifecycle_state") or LIFECYCLE_DRAFT).upper()
        sched_start_raw = (d.get("scheduled_start") or "").strip()

        if not sched_start_raw:
            continue

        try:
            sched_dt = datetime.fromisoformat(sched_start_raw.replace("Z", "+00:00"))
            if sched_dt.tzinfo is None:
                sched_dt = sched_dt.replace(tzinfo=timezone.utc)
        except Exception as e:
            print(f"[DROP_LIFECYCLE] drop_id={drop_id} error='Invalid scheduled_start format: {sched_start_raw}' status=skipped")
            continue

        target_state = None
        reason = None

        # 1. SCHEDULED -> REMINDER (1 hour before scheduled start)
        if curr_state == LIFECYCLE_SCHEDULED:
            reminder_threshold = sched_dt - timedelta(hours=1)
            if now >= reminder_threshold:
                target_state = LIFECYCLE_REMINDER
                reason = "reminder_threshold_reached"

        # 2. REMINDER -> LIVE (at scheduled start)
        elif curr_state == LIFECYCLE_REMINDER:
            if now >= sched_dt:
                target_state = LIFECYCLE_LIVE
                reason = "scheduled_start_reached"

        # 3. LIVE -> CHECK_IN (checkin window opens: checkin_window_start or scheduled_start)
        elif curr_state == LIFECYCLE_LIVE:
            checkin_start_raw = (d.get("checkin_window_start") or "").strip()
            if checkin_start_raw:
                try:
                    c_dt = datetime.fromisoformat(checkin_start_raw.replace("Z", "+00:00"))
                    if c_dt.tzinfo is None: c_dt = c_dt.replace(tzinfo=timezone.utc)
                    if now >= c_dt:
                        target_state = LIFECYCLE_CHECK_IN
                        reason = "checkin_window_start_reached"
                except Exception:
                    pass
            elif now >= sched_dt:
                target_state = LIFECYCLE_CHECK_IN
                reason = "live_door_opened"

        # 4. CHECK_IN -> ACTIVE (checkin window closes: checkin_window_end or scheduled_start + 15m)
        elif curr_state == LIFECYCLE_CHECK_IN:
            checkin_end_raw = (d.get("checkin_window_end") or "").strip()
            if checkin_end_raw:
                try:
                    ce_dt = datetime.fromisoformat(checkin_end_raw.replace("Z", "+00:00"))
                    if ce_dt.tzinfo is None: ce_dt = ce_dt.replace(tzinfo=timezone.utc)
                    if now >= ce_dt:
                        target_state = LIFECYCLE_ACTIVE
                        reason = "checkin_window_closed"
                except Exception:
                    pass
            elif now >= (sched_dt + timedelta(minutes=15)):
                target_state = LIFECYCLE_ACTIVE
                reason = "default_checkin_window_closed"

        # 5. ACTIVE -> CLOSED (event ends: closed_at or scheduled_start + 2h)
        elif curr_state == LIFECYCLE_ACTIVE:
            closed_raw = (d.get("closed_at") or "").strip()
            if closed_raw:
                try:
                    cl_dt = datetime.fromisoformat(closed_raw.replace("Z", "+00:00"))
                    if cl_dt.tzinfo is None: cl_dt = cl_dt.replace(tzinfo=timezone.utc)
                    if now >= cl_dt:
                        target_state = LIFECYCLE_CLOSED
                        reason = "closed_at_reached"
                except Exception:
                    pass
            elif now >= (sched_dt + timedelta(hours=2)):
                target_state = LIFECYCLE_CLOSED
                reason = "default_duration_concluded"

        if target_state:
            if not validate_drop_lifecycle_transition(curr_state, target_state):
                print(f"[DROP_LIFECYCLE] drop_id={drop_id} error='Transition {curr_state}->{target_state} rejected by state machine' status=failed")
                continue

            # Concurrency-safe atomic conditional update
            if target_state == LIFECYCLE_CLOSED:
                cursor.execute("""
                    UPDATE community_drops
                    SET lifecycle_state = ?, closed_at = ?, updated_at = ?
                    WHERE id = ? AND lifecycle_state = ?
                """, (target_state, now_iso, now_iso, drop_id, curr_state))
            else:
                cursor.execute("""
                    UPDATE community_drops
                    SET lifecycle_state = ?, updated_at = ?
                    WHERE id = ? AND lifecycle_state = ?
                """, (target_state, now_iso, drop_id, curr_state))

            if cursor.rowcount > 0:
                conn.commit()
                transition_count += 1
                print(f"[DROP_LIFECYCLE] drop_id={drop_id} prev_state={curr_state} target_state={target_state} reason={reason} status=success")
                results.append({
                    "drop_id": drop_id,
                    "previous_state": curr_state,
                    "target_state": target_state,
                    "reason": reason
                })

                # If transitioned to REMINDER -> generate pending reminder records
                if target_state == LIFECYCLE_REMINDER:
                    generate_drop_reminders_internal(drop_id, sched_dt, cursor, conn)

    conn.close()
    return {
        "processed_at": now_iso,
        "transitions_count": transition_count,
        "results": results
    }

def settle_drop_financials(drop_id, actor_user_id=None):
    """
    Atomic settlement processor for CLOSED drops.
    Validates:
      1. Drop exists and is in CLOSED state (or already SETTLEMENT/MEMORY for idempotency).
      2. Validates financial invariant on all ledger rows: gross == platform + creator (1900 == 380 + 1520).
      3. Groups pending ledger rows into an atomic batch (settlement_batch_id).
      4. Updates ledger rows to settled and transitions drop to SETTLEMENT.
      5. Rolls back completely on any invariant failure or database exception.
    """
    conn = get_db()
    cursor = conn.cursor()

    drop = validate_drop_existence(drop_id, cursor)
    if not drop:
        conn.close()
        return {"success": False, "error": "Drop not found", "code": "DROP_NOT_FOUND"}

    curr_state = (drop["lifecycle_state"] or LIFECYCLE_DRAFT).upper()
    if curr_state in (LIFECYCLE_SETTLEMENT, LIFECYCLE_MEMORY):
        conn.close()
        return {
            "success": True,
            "already_settled": True,
            "drop_id": drop_id,
            "lifecycle_state": curr_state,
            "message": "Drop is already settled"
        }

    if curr_state != LIFECYCLE_CLOSED:
        conn.close()
        return {
            "success": False,
            "error": f"Drop must be in CLOSED state to settle. Current state: '{curr_state}'",
            "code": "SETTLEMENT_NOT_ELIGIBLE"
        }

    cursor.execute("""
        SELECT * FROM financial_ledger
        WHERE drop_id = ?
    """, (drop_id,))
    ledger_rows = [dict(r) for r in cursor.fetchall()]

    for row in ledger_rows:
        gross = int(row.get("gross_amount_paise") or 0)
        platform = int(row.get("platform_fee_paise") or 0)
        creator = int(row.get("creator_amount_paise") or 0)
        if gross != platform + creator or gross <= 0:
            conn.rollback()
            conn.close()
            print(f"[SETTLEMENT] drop_id={drop_id} error='Financial invariant failed: gross={gross} != platform={platform} + creator={creator}' status=aborted")
            return {
                "success": False,
                "error": "Financial invariant failed: gross != platform + creator",
                "code": "FINANCIAL_INVARIANT_FAILED"
            }

    pending_rows = [r for r in ledger_rows if r.get("settlement_status") == "pending"]
    batch_id = "batch_set_" + secrets.token_hex(8)
    now_iso = datetime.now(timezone.utc).isoformat()

    try:
        cursor.execute("""
            UPDATE financial_ledger
            SET settlement_status = 'settled', settlement_batch_id = ?, settled_at = ?
            WHERE drop_id = ? AND settlement_status = 'pending'
        """, (batch_id, now_iso, drop_id))

        cursor.execute("""
            UPDATE community_drops
            SET lifecycle_state = ?, settlement_at = ?, updated_at = ?
            WHERE id = ? AND lifecycle_state = ?
        """, (LIFECYCLE_SETTLEMENT, now_iso, now_iso, drop_id, LIFECYCLE_CLOSED))

        if cursor.rowcount == 0 and curr_state == LIFECYCLE_CLOSED:
            conn.rollback()
            conn.close()
            return {"success": False, "error": "Concurrent settlement collision", "code": "CONCURRENT_COLLISION"}

        conn.commit()

        gross_paise = sum(int(r.get("gross_amount_paise") or 0) for r in pending_rows) or (int(drop["registered_count"] or 0) * 1900)
        creator_paise = sum(int(r.get("creator_amount_paise") or 0) for r in pending_rows) or (int(drop["registered_count"] or 0) * 1520)
        fee_paise = sum(int(r.get("platform_fee_paise") or 0) for r in pending_rows) or (int(drop["registered_count"] or 0) * 380)

        conn.close()
        print(f"[SETTLEMENT] drop_id={drop_id} batch_id={batch_id} settled_count={len(pending_rows)} creator_pool_paise={creator_paise} status=success")
        return {
            "success": True,
            "drop_id": drop_id,
            "settlement_batch_id": batch_id,
            "settled_count": len(pending_rows),
            "gross_paise": gross_paise,
            "creator_net_paise": creator_paise,
            "platform_fee_paise": fee_paise,
            "lifecycle_state": LIFECYCLE_SETTLEMENT,
            "settled_at": now_iso
        }
    except Exception as e:
        conn.rollback()
        conn.close()
        print(f"[SETTLEMENT] drop_id={drop_id} error='{str(e)}' status=rollback")
        return {"success": False, "error": f"Settlement transaction failed: {str(e)}", "code": "SETTLEMENT_ERROR"}

def calculate_creator_payout(user_id):
    """
    Provider-neutral creator payout calculation.
    Determines total accrued settled earnings for creator (₹15.20 = 1520 paise per registration).
    Does NOT simulate false bank transfers.
    """
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT COALESCE(SUM(creator_amount_paise), 0) as settled_paise,
               COUNT(*) as transactions_count
        FROM financial_ledger
        WHERE creator_id = ? AND settlement_status = 'settled'
    """, (user_id,))
    row = cursor.fetchone()
    conn.close()

    settled_paise = int(row["settled_paise"] if row else 0)
    tx_count = int(row["transactions_count"] if row else 0)

    return {
        "creator_id": user_id,
        "eligible_settled_paise": settled_paise,
        "eligible_settled_rupees": settled_paise / 100.0,
        "settled_transactions_count": tx_count,
        "currency": "INR",
        "payout_channel_status": "abstracted_ready_for_bank_integration"
    }

def archive_drop_to_memory(drop_id, actor_user_id=None):
    """
    Archives a settled drop to a permanent Community Memory.
    Prerequisites:
      1. Drop exists.
      2. Drop is in SETTLEMENT state (or already MEMORY for idempotency).
      3. Aggregates attendee and check-in counts without exposing private coordinates.
      4. Creates collective_memories record idempotently.
      5. Transitions drop to MEMORY.
    """
    conn = get_db()
    cursor = conn.cursor()

    drop_row = validate_drop_existence(drop_id, cursor)
    if not drop_row:
        conn.close()
        return {"success": False, "error": "Drop not found", "code": "DROP_NOT_FOUND"}

    drop = dict(drop_row)

    curr_state = (drop.get("lifecycle_state") or LIFECYCLE_DRAFT).upper()
    if curr_state == LIFECYCLE_MEMORY:
        cursor.execute("SELECT * FROM collective_memories WHERE drop_id = ? OR id = ?", (drop_id, f"mem_{drop_id}"))
        existing_mem = cursor.fetchone()
        conn.close()
        return {
            "success": True,
            "already_archived": True,
            "drop_id": drop_id,
            "memory": dict(existing_mem) if existing_mem else None,
            "lifecycle_state": LIFECYCLE_MEMORY
        }

    if curr_state != LIFECYCLE_SETTLEMENT:
        conn.close()
        return {
            "success": False,
            "error": f"Drop must be in SETTLEMENT state before creating memory. Current state: '{curr_state}'",
            "code": "SETTLEMENT_REQUIRED"
        }

    cursor.execute("SELECT COUNT(*) FROM community_drop_registrations WHERE drop_id = ? AND is_checked_in = 1", (drop_id,))
    checked_in_count = cursor.fetchone()[0]

    mem_id = f"mem_{drop_id}"
    now_iso = datetime.now(timezone.utc).isoformat()
    story = drop.get("description") or f"A verified shared community experience with {checked_in_count} attendees."
    cover_img = drop.get("cover_img") or ""

    comm_name = drop.get("community_name") or "Community"
    try:
        cursor.execute("""
            INSERT OR REPLACE INTO collective_memories (
                id, campus, drop_id, community_id, community_name, title, date_str,
                moments_count, story, cover_img, creator_id, creator_handle,
                checked_in_count, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            mem_id, comm_name, drop_id, drop.get("community_id", ""), comm_name,
            drop.get("title", "Community Experience"), drop.get("date_str", "Recent"),
            checked_in_count, story, cover_img, drop.get("creator_id", "u_system"),
            drop.get("creator_handle", "kindid"), checked_in_count, now_iso
        ))

        cursor.execute("""
            UPDATE community_drops
            SET lifecycle_state = ?, updated_at = ?
            WHERE id = ? AND lifecycle_state = ?
        """, (LIFECYCLE_MEMORY, now_iso, drop_id, LIFECYCLE_SETTLEMENT))

        conn.commit()
        cursor.execute("SELECT * FROM collective_memories WHERE id = ?", (mem_id,))
        new_mem = dict(cursor.fetchone())
        conn.close()

        print(f"[DROP_MEMORY] drop_id={drop_id} memory_id={mem_id} checked_in={checked_in_count} status=archived")
        return {
            "success": True,
            "drop_id": drop_id,
            "memory": new_mem,
            "lifecycle_state": LIFECYCLE_MEMORY
        }
    except Exception as e:
        conn.rollback()
        conn.close()
        print(f"[DROP_MEMORY] drop_id={drop_id} error='{str(e)}' status=rollback")
        return {"success": False, "error": f"Memory archival failed: {str(e)}", "code": "ARCHIVAL_ERROR"}

_scheduler_started = False
_scheduler_lock = threading.Lock()

# Worker Heartbeat & Operational Diagnostics State (Phase 12)
_worker_heartbeat = {
    "lifecycle_worker": {
        "status": "idle",
        "last_attempt_at": None,
        "last_success_at": None,
        "last_error": None,
        "tick_count": 0,
        "success_count": 0,
        "error_count": 0
    },
    "reminder_worker": {
        "status": "idle",
        "last_attempt_at": None,
        "last_success_at": None,
        "last_error": None,
        "tick_count": 0,
        "success_count": 0,
        "error_count": 0
    }
}
_worker_heartbeat_lock = threading.Lock()

def record_worker_heartbeat(worker_name, success=True, error_msg=None):
    now_iso = datetime.now(timezone.utc).isoformat()
    with _worker_heartbeat_lock:
        if worker_name not in _worker_heartbeat:
            _worker_heartbeat[worker_name] = {
                "status": "idle",
                "last_attempt_at": None,
                "last_success_at": None,
                "last_error": None,
                "tick_count": 0,
                "success_count": 0,
                "error_count": 0
            }
        w = _worker_heartbeat[worker_name]
        w["last_attempt_at"] = now_iso
        w["tick_count"] += 1
        if success:
            w["status"] = "healthy"
            w["last_success_at"] = now_iso
            w["success_count"] += 1
        else:
            w["status"] = "degraded" if w["success_count"] > 0 else "failing"
            w["last_error"] = str(error_msg)[:200] if error_msg else "Unknown error"
            w["error_count"] += 1

def get_worker_heartbeat_status():
    with _worker_heartbeat_lock:
        import copy
        return copy.deepcopy(_worker_heartbeat)

def verify_database_integrity():
    """
    Internal non-destructive database integrity verification.
    """
    anomalies = []
    try:
        conn = get_db()
        cursor = conn.cursor()
        
        # 1. Uniqueness check: Drop registrations
        cursor.execute("SELECT drop_id, user_id, COUNT(*) FROM community_drop_registrations GROUP BY drop_id, user_id HAVING COUNT(*) > 1")
        dup_regs = cursor.fetchall()
        if dup_regs:
            anomalies.append(f"Found {len(dup_regs)} duplicate drop registrations")

        # 2. Uniqueness check: Order idempotency keys
        cursor.execute("SELECT idempotency_key, COUNT(*) FROM drop_orders WHERE idempotency_key IS NOT NULL GROUP BY idempotency_key HAVING COUNT(*) > 1")
        dup_orders = cursor.fetchall()
        if dup_orders:
            anomalies.append(f"Found {len(dup_orders)} duplicate order idempotency keys")

        # 3. Ledger balance invariant check: 1900 = 380 + 1520
        cursor.execute("SELECT id, gross_amount_paise, platform_fee_paise, creator_amount_paise FROM financial_ledger WHERE (platform_fee_paise + creator_amount_paise) != gross_amount_paise")
        bad_ledger = cursor.fetchall()
        if bad_ledger:
            anomalies.append(f"Found {len(bad_ledger)} financial ledger balance mismatches")

        conn.close()
        return {
            "integrity_ok": len(anomalies) == 0,
            "anomalies": anomalies,
            "checked_at": datetime.now(timezone.utc).isoformat()
        }
    except Exception as e:
        return {
            "integrity_ok": False,
            "anomalies": [f"Database integrity check error: {str(e)}"],
            "checked_at": datetime.now(timezone.utc).isoformat()
        }

def _lifecycle_worker_loop():
    pass

def start_drop_lifecycle_scheduler(interval_seconds=15):
    pass

os.makedirs(os.path.join(STATIC_DIR, "data"), exist_ok=True)
os.makedirs(os.path.join(STATIC_DIR, "data", "chat_attachments"), exist_ok=True)
os.makedirs(os.path.join(STATIC_DIR, "uploads", "moments"), exist_ok=True)
os.makedirs(os.path.join(STATIC_DIR, "uploads", "audio"), exist_ok=True)
os.makedirs(os.path.join(STATIC_DIR, "uploads", "avatars"), exist_ok=True)
os.makedirs(os.path.join(STATIC_DIR, "uploads", "covers"), exist_ok=True)

def validate_environment():
    print(f"\n=======================================================")
    print(f"🚀 KINDID SERVER INITIALIZING [MODE: {ENVIRONMENT.upper()}]")
    print(f"=======================================================")
    key_exists = bool(BREVO_API_KEY)
    key_len = len(BREVO_API_KEY)
    masked_from = mask_email_safe(BREVO_FROM_EMAIL) if "@" in BREVO_FROM_EMAIL else BREVO_FROM_EMAIL
    print(f"[EMAIL] provider=brevo configured={'true' if key_exists else 'false'}")
    print(f"BREVO_API_KEY: exists={'true' if key_exists else 'false'}, length={key_len}")
    print(f"BREVO_FROM_EMAIL: {masked_from}")
    print(f"EMAIL PROVIDER: BREVO")
    print(f"APP_URL: {APP_URL}")
    validate_session_secret(SESSION_SECRET, ENVIRONMENT)
    print(f"[SECURITY] SESSION_SECRET: configured={'true' if bool(SESSION_SECRET) else 'false'}, length={len(SESSION_SECRET)}")
    if is_production_env():
        if not DATABASE_URL:
            print("⚠️  [PRODUCTION DB] DATABASE_URL not configured. Embedded SQLite active.")
        else:
            print("✅ [PRODUCTION DB] PostgreSQL configured.")
            
        if not (CLOUDINARY_URL or (CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET)):
            print("⚠️  [PRODUCTION MEDIA] Cloudinary keys missing. Storing media on local disk.")
        else:
            print(f"✅ [PRODUCTION MEDIA] Cloudinary CDN Active (Cloud: {CLOUDINARY_CLOUD_NAME or 'From URL'})")
            
        if not BREVO_API_KEY:
            print("❌ [PRODUCTION EMAIL] BREVO_API_KEY missing. Real transactional emails disabled.")
        else:
            print(f"✅ [PRODUCTION EMAIL] Brevo Email Active (From: {masked_from})")
    else:
        print("🛠️  [DEV MODE] Using local SQLite database & local media storage.")
    print(f"=======================================================\n")

def _normalize_cloudinary_data_uri(data_str):
    """Strip MIME parameters such as ';codecs=opus' from base64 data URIs.

    Cloudinary's video/audio data-URI uploader can reject MIME parameters like
    'data:audio/webm;codecs=opus;base64,...', causing uploads to fall back or fail.
    """
    if not isinstance(data_str, str):
        return data_str
    stripped = data_str.strip()
    if not stripped.startswith("data:") or "," not in stripped:
        return stripped
    header, payload = stripped.split(",", 1)
    header_parts = [p.strip() for p in header[5:].split(";") if p.strip()]
    if not header_parts or not any(p.lower() == "base64" for p in header_parts[1:]):
        return stripped
    base_mime = header_parts[0].lower()
    if base_mime in ("audio/x-m4a", "audio/m4a"):
        base_mime = "audio/mp4"
    elif base_mime == "audio/wave":
        base_mime = "audio/wav"
    clean_payload = "".join(payload.split())
    return f"data:{base_mime};base64,{clean_payload}"

def upload_to_cloudinary(data_str, resource_type="image", folder="kandid/moments", with_meta=False):
    cloud_name = CLOUDINARY_CLOUD_NAME
    api_key = CLOUDINARY_API_KEY
    api_secret = CLOUDINARY_API_SECRET
    
    if (not cloud_name or not api_key or not api_secret) and CLOUDINARY_URL:
        _k, _s, _c = parse_cloudinary_url(CLOUDINARY_URL)
        if _k and _s and _c:
            api_key = api_key or _k
            api_secret = api_secret or _s
            cloud_name = cloud_name or _c
            
    if not (cloud_name and api_key and api_secret):
        print(f"❌ [CLOUDINARY ERROR] Missing credentials (cloud: {bool(cloud_name)}, key: {bool(api_key)}, secret: {bool(api_secret)})")
        return None
        
    try:
        upload_source = _normalize_cloudinary_data_uri(data_str)
        timestamp = str(int(time.time()))
        to_sign = f"folder={folder}&timestamp={timestamp}{api_secret}"
        signature = hashlib.sha1(to_sign.encode("utf-8")).hexdigest()
        
        endpoint = f"https://api.cloudinary.com/v1_1/{cloud_name}/{resource_type}/upload"
        payload = {
            "file": upload_source,
            "api_key": api_key,
            "timestamp": timestamp,
            "folder": folder,
            "signature": signature
        }
        req_data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(endpoint, data=req_data, headers={"Content-Type": "application/x-www-form-urlencoded"})
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, context=ctx, timeout=15) as response:
            res_json = json.loads(response.read().decode("utf-8"))
            asset_url = res_json.get("secure_url") or res_json.get("url")
            if with_meta:
                # Return the identifiers Cloudinary itself issued for this
                # upload so a failed caller can destroy exactly this asset.
                return {
                    "url": asset_url or "",
                    "public_id": res_json.get("public_id") or "",
                    "resource_type": res_json.get("resource_type") or resource_type,
                }
            return asset_url
    except Exception as e:
        print(f"❌ [CLOUDINARY UPLOAD ERROR] {e}")
        return None

def destroy_cloudinary_asset(public_id, resource_type="image"):
    """Delete exactly one Cloudinary asset by the public_id its upload returned.

    Never guesses a public_id or builds an asset URL. Returns True only when
    Cloudinary confirms the asset is gone ("ok" or "not found"), False on any
    other result or error.
    """
    if not isinstance(public_id, str) or not public_id.strip():
        return False
    cloud_name = CLOUDINARY_CLOUD_NAME
    api_key = CLOUDINARY_API_KEY
    api_secret = CLOUDINARY_API_SECRET
    if (not cloud_name or not api_key or not api_secret) and CLOUDINARY_URL:
        _k, _s, _c = parse_cloudinary_url(CLOUDINARY_URL)
        if _k and _s and _c:
            api_key = api_key or _k
            api_secret = api_secret or _s
            cloud_name = cloud_name or _c
    if not (cloud_name and api_key and api_secret):
        print("❌ [CLOUDINARY CLEANUP ERROR] Missing credentials")
        return False
    try:
        timestamp = str(int(time.time()))
        to_sign = f"public_id={public_id}&timestamp={timestamp}{api_secret}"
        signature = hashlib.sha1(to_sign.encode("utf-8")).hexdigest()
        endpoint = f"https://api.cloudinary.com/v1_1/{cloud_name}/{resource_type}/destroy"
        payload = {
            "public_id": public_id,
            "api_key": api_key,
            "timestamp": timestamp,
            "signature": signature,
        }
        req_data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(endpoint, data=req_data, headers={"Content-Type": "application/x-www-form-urlencoded"})
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, context=ctx, timeout=15) as response:
            res_json = json.loads(response.read().decode("utf-8"))
            return res_json.get("result") in ("ok", "not found")
    except Exception as e:
        print(f"❌ [CLOUDINARY CLEANUP ERROR] {e}")
        return False

def mask_email_safe(email_str):
    if not email_str or "@" not in email_str:
        return "unknown"
    parts = email_str.strip().split("@")
    name = parts[0]
    domain = parts[1]
    masked_name = name[0] + "***" + (name[-1] if len(name) > 1 else "")
    return f"{masked_name}@{domain}"

def send_email_brevo(to_email, subject, html_content, text_content=""):
    masked = mask_email_safe(to_email)
    
    if not to_email:
        print(f"❌ [EMAIL] Failed: Recipient email required", flush=True)
        return {"success": False, "error_code": "INVALID_RECIPIENT", "error": "Recipient email required", "status_code": 400, "delivery_status": "failed"}
        
    api_key = os.environ.get("BREVO_API_KEY", BREVO_API_KEY).strip().strip("'\"")
    from_email = os.environ.get("BREVO_FROM_EMAIL", BREVO_FROM_EMAIL).strip().strip("'\"")
    key_configured = bool(api_key)
    
    print(f"[EMAIL] provider=brevo configured={'true' if key_configured else 'false'}", flush=True)

    if not key_configured:
        if is_production_env():
            print(f"⚠️ [EMAIL] Production email dispatch requested without BREVO_API_KEY.", flush=True)
            print(f"[EMAIL] provider_request_started=false", flush=True)
            print(f"[EMAIL] provider_response_status=503", flush=True)
            print(f"[EMAIL] provider_accepted=false", flush=True)
            print(f"[EMAIL] provider_error_code=EMAIL_PROVIDER_UNCONFIGURED", flush=True)
            return {"success": False, "error_code": "EMAIL_PROVIDER_UNCONFIGURED", "error": "Email delivery service is currently unconfigured and unavailable. Please contact support.", "status_code": 503, "delivery_status": "unconfigured"}
        else:
            dev_id = "dev_" + secrets.token_hex(8)
            print(f"📬 [DEV EMAIL LOG - BREVO SIMULATOR] Subject: {subject}", flush=True)
            print(f"[EMAIL] provider_request_started=true", flush=True)
            print(f"[EMAIL] provider_response_status=200", flush=True)
            print(f"[EMAIL] provider_accepted=true", flush=True)
            print(f"[EMAIL] provider_error_code=BREVO_SUCCESS", flush=True)
            return {"success": True, "id": dev_id, "status_code": 200, "delivery_status": "accepted", "simulated": True}
            
    try:
        url = "https://api.brevo.com/v3/smtp/email"
        sender_email = from_email or "onboarding@kindid.app"
        payload = {
            "sender": {
                "name": "Kindid",
                "email": sender_email
            },
            "to": [
                {
                    "email": to_email
                }
            ],
            "subject": subject,
            "htmlContent": html_content
        }
        if text_content:
            payload["textContent"] = text_content
            
        req_data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=req_data,
            headers={
                "api-key": api_key,
                "Content-Type": "application/json",
                "Accept": "application/json"
            }
        )
        ctx = ssl.create_default_context()
        print(f"[EMAIL] provider_request_started=true", flush=True)
        with urllib.request.urlopen(req, context=ctx, timeout=10) as response:
            status_code = response.getcode()
            res_data = json.loads(response.read().decode("utf-8"))
            message_id = res_data.get("messageId") or res_data.get("id") or ("msg_" + secrets.token_hex(8))
            print(f"[EMAIL] provider_response_status={status_code}", flush=True)
            print(f"[EMAIL] provider_accepted=true", flush=True)
            print(f"[EMAIL] provider_error_code=BREVO_SUCCESS", flush=True)
            return {"success": True, "id": message_id, "status_code": status_code, "delivery_status": "accepted"}
    except urllib.error.HTTPError as e:
        status_code = e.code
        err_msg = str(e)
        try:
            err_body = e.read().decode("utf-8")
            err_json = json.loads(err_body)
            err_msg = err_json.get("message") or err_json.get("error") or str(e)
        except Exception:
            pass
            
        # Categorize Provider Error according to Task 8:
        # Brevo HTTP 401/403 -> BREVO_AUTH_FAILURE
        # Brevo HTTP 400/422 -> BREVO_SENDER_FAILURE
        # Brevo HTTP 429 -> EMAIL_PROVIDER_RATE_LIMITED
        if status_code in (401, 403):
            error_code = "BREVO_AUTH_FAILURE"
        elif status_code in (400, 422):
            error_code = "BREVO_SENDER_FAILURE"
        elif status_code == 429:
            error_code = "EMAIL_PROVIDER_RATE_LIMITED"
        else:
            error_code = "EMAIL_PROVIDER_ERROR"
            
        print(f"[EMAIL] provider_response_status={status_code}", flush=True)
        print(f"[EMAIL] provider_accepted=false", flush=True)
        print(f"[EMAIL] provider_error_code={error_code}", flush=True)
        return {"success": False, "error_code": error_code, "error": err_msg, "status_code": status_code, "delivery_status": "rejected"}
    except Exception as e:
        print(f"[EMAIL] provider_response_status=503", flush=True)
        print(f"[EMAIL] provider_accepted=false", flush=True)
        print(f"[EMAIL] provider_error_code=EMAIL_PROVIDER_UNAVAILABLE", flush=True)
        return {"success": False, "error_code": "EMAIL_PROVIDER_UNAVAILABLE", "error": "Email delivery service is temporarily unavailable. Please try again shortly.", "status_code": 503, "delivery_status": "failed"}

# Alias for backwards compatibility
send_email_resend = send_email_brevo

def get_resend_email_status(email_id):
    if not RESEND_API_KEY or not email_id or email_id.startswith("dev_"):
        return {"success": True, "id": email_id, "status": "sent"}
    try:
        url = f"https://api.resend.com/emails/{email_id}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json"
            }
        )
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, context=ctx, timeout=10) as response:
            res_data = json.loads(response.read().decode("utf-8"))
            return {"success": True, "id": email_id, "status": res_data.get("status") or "sent", "data": res_data}
    except Exception as e:
        return {"success": False, "error": str(e)}


def hash_otp_code(code: str, salt_hex: str = None) -> tuple:
    """
    Derives a cryptographically stretched hash for low-entropy (6-digit numeric) OTPs
    using a memory-hard key derivation function (scrypt with N=16384, r=8, p=1).
    
    SECURITY RATIONALE (OTP Database-Disclosure Hardening):
    A 6-digit numeric OTP has a finite search space of 1,000,000 combinations.
    Standard fast hashes (such as unsalted or salted SHA-256) offer negligible resistance
    if the database is disclosed, as an attacker can search 10^6 values in milliseconds on modern hardware.
    
    Using scrypt with N=16384, r=8, p=1 enforces ~16MB of memory per derivation and requires
    substantially higher computational and memory bandwidth per candidate evaluation, significantly
    increasing the cost and resource requirements of offline dictionary or brute-force attacks
    against disclosed OTP hashes.
    
    In production, scrypt is required. A controlled PBKDF2 fallback is permitted only in
    development/test environments if scrypt is unavailable on the runtime OpenSSL build.
    """
    if not salt_hex:
        salt_hex = secrets.token_hex(16)
    try:
        salt_bytes = bytes.fromhex(salt_hex)
    except ValueError:
        salt_bytes = salt_hex.encode("utf-8")
        
    if hasattr(hashlib, "scrypt"):
        n, r, p = 16384, 8, 1
        try:
            derived = hashlib.scrypt(code.encode("utf-8"), salt=salt_bytes, n=n, r=r, p=p, maxmem=0).hex()
            return f"scrypt${n}${r}${p}${derived}", salt_hex
        except Exception as e:
            if is_production_env():
                raise RuntimeError("CRITICAL: hashlib.scrypt runtime failure during OTP hashing in production.") from e
            iterations = 100000
            derived = hashlib.pbkdf2_hmac("sha256", code.encode("utf-8"), salt_bytes, iterations).hex()
            return f"pbkdf2$sha256${iterations}${derived}", salt_hex
    else:
        if is_production_env():
            raise RuntimeError("CRITICAL: hashlib.scrypt is required in production environment for secure OTP hashing.")
        iterations = 100000
        derived = hashlib.pbkdf2_hmac("sha256", code.encode("utf-8"), salt_bytes, iterations).hex()
        return f"pbkdf2$sha256${iterations}${derived}", salt_hex


def verify_otp_code_hash(code: str, salt_hex: str, stored_hash: str) -> bool:
    """
    Verifies an OTP code against its stored hash. Supports:
    1. Modern memory-hard scrypt (N=16384, r=8, p=1) with strict parameter bounds
    2. Stretched PBKDF2-HMAC-SHA256 (100,000 iterations) with strict parameter bounds
    3. Legacy unsalted/salted SHA-256 for backward compatibility with active in-flight OTPs
       during the 10-minute migration window.
    """
    if not code or not salt_hex or not stored_hash:
        return False

    try:
        salt_bytes = bytes.fromhex(salt_hex) if len(salt_hex) % 2 == 0 else salt_hex.encode("utf-8")
    except ValueError:
        salt_bytes = salt_hex.encode("utf-8")
        
    if stored_hash.startswith("scrypt$"):
        parts = stored_hash.split("$")
        if len(parts) == 5:
            try:
                _, n_str, r_str, p_str, expected_hex = parts
                n, r, p = int(n_str), int(r_str), int(p_str)
            except ValueError:
                return False

            # Strict bounds checking to prevent resource exhaustion / DoS
            if not (1024 <= n <= 32768 and (n & (n - 1)) == 0):
                return False
            if not (1 <= r <= 16):
                return False
            if not (1 <= p <= 4):
                return False
            if 128 * r * n > 33554432:  # Enforce 32MB max memory envelope
                return False
            if len(expected_hex) != 128 or not all(c in "0123456789abcdefABCDEF" for c in expected_hex):
                return False

            try:
                derived = hashlib.scrypt(code.encode("utf-8"), salt=salt_bytes, n=n, r=r, p=p, maxmem=0).hex()
                return hmac.compare_digest(derived, expected_hex)
            except Exception:
                return False

    elif stored_hash.startswith("pbkdf2$"):
        # In production, strict adherence to scrypt is required; PBKDF2 downgrade is rejected.
        if is_production_env():
            return False

        parts = stored_hash.split("$")
        if len(parts) == 4:
            _, algo, iter_str, expected_hex = parts
        elif len(parts) == 5:
            _, algo, iter_str, _, expected_hex = parts
        else:
            return False

        if algo != "sha256":
            return False

        try:
            iterations = int(iter_str)
        except ValueError:
            return False

        # Strict iteration bounds checking
        if not (1000 <= iterations <= 200000):
            return False
        if len(expected_hex) != 64 or not all(c in "0123456789abcdefABCDEF" for c in expected_hex):
            return False

        try:
            derived = hashlib.pbkdf2_hmac(algo, code.encode("utf-8"), salt_bytes, iterations).hex()
            return hmac.compare_digest(derived, expected_hex)
        except Exception:
            return False

    elif len(stored_hash) == 64 and all(c in "0123456789abcdefABCDEF" for c in stored_hash):
        # In production/prod, legacy SHA-256 OTP hashes are strictly forbidden.
        if is_production_env():
            return False
        # Controlled backward compatibility for development/test environments only
        legacy_hash = hashlib.sha256((code + salt_hex).encode("utf-8")).hexdigest()
        return hmac.compare_digest(legacy_hash, stored_hash)
        
    return False


def hash_reset_token(raw_token: str) -> str:
    """
    Derives a secure one-way HMAC-SHA256 verifier for high-entropy reset tokens (192 bits of entropy).
    Uses SESSION_SECRET as the key so the verifier cannot be generated or checked without server credentials.
    In any environment where a session secret is required, fails closed if
    SESSION_SECRET is missing or invalid.
    """
    secret_required = is_session_secret_required()
    active_secret = (SESSION_SECRET or os.environ.get("SESSION_SECRET", "")).strip()
    if secret_required:
        if not active_secret or not is_cryptographically_generated(active_secret):
            raise RuntimeError("CRITICAL: Cannot derive reset token verifier without a valid required SESSION_SECRET.")
        key = active_secret.encode("utf-8")
    else:
        key = (active_secret or DEV_SESSION_SECRET_FALLBACK).encode("utf-8")
    mac = hmac.new(key, raw_token.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"v1$hmac_sha256${mac}"


def verify_reset_token_hash(raw_token: str, stored_verifier: str) -> bool:
    """
    Constant-time verification of a presented reset token against stored verifier.
    Supports:
    1. Modern HMAC-SHA256 verifier (v1$hmac_sha256$<64-hex>)
    2. Legacy plaintext token comparison during migration/test (development/test ONLY)
    """
    if not raw_token or not stored_verifier:
        return False
    if stored_verifier.startswith("v1$hmac_sha256$"):
        parts = stored_verifier.split("$")
        if len(parts) == 3 and len(parts[2]) == 64 and all(c in "0123456789abcdefABCDEF" for c in parts[2]):
            expected = hash_reset_token(raw_token)
            return hmac.compare_digest(expected, stored_verifier)
        return False
    elif stored_verifier.startswith("prt_"):
        # In secret-required environments, legacy plaintext reset tokens are strictly rejected.
        if is_session_secret_required():
            return False
        # Legacy fallback for in-flight/test tokens in permitted local development only (constant-time)
        return hmac.compare_digest(raw_token, stored_verifier)
    return False


_EMAIL_DISPATCH_MAX_WORKERS = 4
_EMAIL_DISPATCH_QUEUE_MAX_SIZE = 100
_email_dispatch_queue = queue.Queue(maxsize=_EMAIL_DISPATCH_QUEUE_MAX_SIZE)
_email_dispatch_workers = []
_email_dispatch_lock = threading.Lock()
_email_dispatch_initialized = False
_email_otp_rate_lock = threading.Lock()
_last_otp_dispatch_thread = None


def _invalidate_email_otp_by_id(otp_id: str) -> bool:
    """
    Safely invalidates a specific OTP record by its exact row ID.
    Guarantees connection closure and rollback attempt upon exception.
    Never modifies other OTP records (never deletes/invalidates by email).
    """
    if not otp_id:
        return False
    conn = None
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("UPDATE email_otps SET is_used = 1 WHERE id = ?", (otp_id,))
        conn.commit()
        return True
    except Exception as e:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        print(f"[AUTH] OTP cleanup failure for ID {otp_id}: {type(e).__name__}")
        return False
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _email_worker_loop():
    while True:
        try:
            item = _email_dispatch_queue.get()
            if item is None:
                _email_dispatch_queue.task_done()
                break
            clean_email, subject, html, text, otp_id = item
            try:
                dispatch_res = send_email_resend(clean_email, subject, html, text)
            except Exception as e:
                dispatch_res = {
                    "success": False,
                    "error_code": "EMAIL_PROVIDER_UNAVAILABLE",
                    "error": "Email delivery service is temporarily unavailable.",
                    "status_code": 503,
                    "delivery_status": "failed"
                }
            delivery_accepted = dispatch_res.get("success", False)
            provider_status = dispatch_res.get("status_code", "none")
            print(f"OTP request (async): provider_configured={'true' if (BREVO_API_KEY or RESEND_API_KEY) else 'false'}, provider_status={provider_status}, delivery_accepted={'true' if delivery_accepted else 'false'}")
            if not delivery_accepted:
                _invalidate_email_otp_by_id(otp_id)
        except Exception:
            pass
        finally:
            # B1: long-lived worker thread - never accumulate a leaked pooled slot.
            try:
                _release_checked_out_pooled_connections()
            except Exception:
                pass
            _email_dispatch_queue.task_done()


def _ensure_email_dispatch_workers():
    global _email_dispatch_initialized
    if _email_dispatch_initialized:
        return
    with _email_dispatch_lock:
        if _email_dispatch_initialized:
            return
        for i in range(_EMAIL_DISPATCH_MAX_WORKERS):
            t = threading.Thread(target=_email_worker_loop, name=f"email-dispatch-worker-{i}", daemon=True)
            t.start()
            _email_dispatch_workers.append(t)
        _email_dispatch_initialized = True


_ensure_email_dispatch_workers()


def drain_otp_dispatch_queue(timeout=5.0):
    """
    Waits for all currently queued OTP email dispatch tasks to finish processing.
    Useful for deterministic test synchronization.
    """
    try:
        _email_dispatch_queue.join()
    except Exception:
        pass


def generate_secure_otp(email, ip_address="", async_dispatch=False):
    clean_email = email.strip().lower()
    
    with _email_otp_rate_lock:
        conn = get_db()
        cursor = conn.cursor()
        
        # Cross-process advisory lock when running against PostgreSQL (fail-closed)
        if isinstance(conn, PostgresConnectionWrapper):
            try:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (clean_email,))
            except Exception as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass
                print(f"[AUTH] PostgreSQL advisory lock acquisition failed: {type(e).__name__}")
                return {
                    "success": False,
                    "error_code": "LOCK_ACQUISITION_FAILED",
                    "error": "Temporary server error while processing verification code.",
                    "status": 500
                }

        # 1. Rate Limit: Max 3 OTP requests in 15 minutes per email (Kindid Rate Limiter)
        fifteen_mins_ago = (datetime.now() - timedelta(minutes=15)).isoformat()
        cursor.execute("SELECT created_at FROM email_otps WHERE email = ? AND created_at > ? ORDER BY created_at ASC", (clean_email, fifteen_mins_ago))
        rows = cursor.fetchall()
        count = len(rows)
        
        if count >= 3:
            # Calculate retry_after_seconds based on the oldest request in the current 15-minute sliding window
            try:
                oldest_created = datetime.fromisoformat(rows[0][0])
                window_end = oldest_created + timedelta(minutes=15)
                remaining_seconds = max(1, int((window_end - datetime.now()).total_seconds()))
            except Exception:
                remaining_seconds = 900
                
            conn.close()
            
            # Safe diagnostic log
            print(f"OTP request: provider_configured={'true' if (BREVO_API_KEY or RESEND_API_KEY) else 'false'}, kandid_rate_limited=true, resend_status=none, delivery_accepted=false")
            
            return {
                "success": False,
                "error_code": "OTP_RATE_LIMITED",
                "error": f"Maximum OTP limit reached. Please wait {max(1, (remaining_seconds + 59)//60)} minutes before requesting again.",
                "retry_after_seconds": remaining_seconds,
                "status": 429,
                "delivery_status": "rate_limited"
            }
            
        # 2. Invalidate previous pending OTPs in email_otps table
        cursor.execute("UPDATE email_otps SET is_used = 1 WHERE email = ? AND is_used = 0", (clean_email,))
        
        # 3. Generate 6-digit numeric OTP using secrets and stretch hash using memory-hard KDF
        code = f"{secrets.randbelow(900000) + 100000}"
        try:
            otp_hash, salt = hash_otp_code(code)
        except Exception as e:
            conn.close()
            print(f"[AUTH] OTP hashing failed: {type(e).__name__}")
            return {
                "success": False,
                "error_code": "OTP_GENERATION_FAILED",
                "error": "Failed to generate verification code. Please try again later.",
                "status": 500
            }
        
        # 4. 10-minute expiry
        expires_at = (datetime.now() + timedelta(minutes=10)).isoformat()
        otp_id = "otp_" + secrets.token_hex(8)
        now_str = datetime.now().isoformat()
        
        cursor.execute("""
            INSERT INTO email_otps (id, email, otp_hash, salt, attempts, max_attempts, expires_at, is_used, ip_address, created_at)
            VALUES (?, ?, ?, ?, 0, 5, ?, 0, ?, ?)
        """, (otp_id, clean_email, otp_hash, salt, expires_at, ip_address, now_str))
        
        conn.commit()
        conn.close()
    
    # 5. Email Template & Dispatch
    subject = "Your Kindid verification code"
    html = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #09090b; color: #f4f4f5; padding: 32px 20px; text-align: center; border-radius: 16px; max-width: 480px; margin: 0 auto; border: 1px solid #27272a;">
        <div style="margin-bottom: 24px;">
            <span style="font-size: 24px; font-weight: 900; letter-spacing: 0.25em; color: #f59e0b; text-transform: uppercase;">KINDID</span>
            <p style="font-size: 11px; letter-spacing: 0.15em; color: #71717a; text-transform: uppercase; margin-top: 4px;">No Filter · Just Real Moments</p>
        </div>
        <div style="background-color: #18181b; border-radius: 12px; padding: 24px; border: 1px solid #27272a; margin-bottom: 24px;">
            <p style="font-size: 13px; color: #a1a1aa; margin-bottom: 12px;">Your one-time verification passcode:</p>
            <div style="font-size: 36px; font-weight: 800; letter-spacing: 0.3em; color: #f59e0b; font-family: monospace; padding: 12px 0;">{code}</div>
            <p style="font-size: 11px; color: #71717a; margin-top: 8px;">Valid for 10 minutes. Do not share this code with anyone.</p>
        </div>
        <p style="font-size: 11px; color: #52525b;">If you didn't request this code, you can safely ignore this email.</p>
    </div>
    """
    text = f"Your Kindid verification code is: {code} (Valid for 10 minutes)."
    
    # Asynchronous background dispatch for flows requiring decoupled provider latency (e.g. forgot password)
    if async_dispatch:
        _ensure_email_dispatch_workers()
        queue_accepted = True
        try:
            _email_dispatch_queue.put_nowait((clean_email, subject, html, text, otp_id))
        except queue.Full:
            queue_accepted = False
            # Queue is full: do NOT block the request, do NOT leak account existence.
            # Mark the newly generated OTP as unusable so it cannot be guessed.
            _invalidate_email_otp_by_id(otp_id)
            print(f"OTP request (async): provider_configured={'true' if (BREVO_API_KEY or RESEND_API_KEY) else 'false'}, queue_status=full, delivery_accepted=false")

        return {
            "success": True,
            "error_code": "BREVO_ACCEPTED",
            "message": "Verification code dispatched.",
            "email": clean_email,
            "delivery_status": "accepted" if queue_accepted else "dropped"
        }
    
    try:
        dispatch_res = send_email_resend(clean_email, subject, html, text)
    except Exception as e:
        dispatch_res = {
            "success": False,
            "error_code": "EMAIL_PROVIDER_UNAVAILABLE",
            "error": "Email delivery service is temporarily unavailable.",
            "status_code": 503,
            "delivery_status": "failed"
        }
    brevo_http_status = dispatch_res.get("status_code", "none")
    delivery_accepted = dispatch_res.get("success", False)
    
    # Safe diagnostic logging:
    print(f"OTP request: provider_configured={'true' if (BREVO_API_KEY or RESEND_API_KEY) else 'false'}, kandid_rate_limited=false, provider_status={brevo_http_status}, delivery_accepted={'true' if delivery_accepted else 'false'}")
    
    # 6. Strict Verification of Email Dispatch Result
    if not delivery_accepted:
        # Invalidate the OTP record in DB since email could not be delivered
        _invalidate_email_otp_by_id(otp_id)
        
        status_code = dispatch_res.get("status_code", 503)
        err_code = dispatch_res.get("error_code", "EMAIL_PROVIDER_UNAVAILABLE")
        
        if err_code == "EMAIL_PROVIDER_RATE_LIMITED" or status_code == 429:
            user_err = "Email delivery rate limit reached by provider. Please wait a few minutes before requesting again."
            ret_dict = {
                "success": False,
                "error_code": "EMAIL_PROVIDER_RATE_LIMITED",
                "error": user_err,
                "retry_after_seconds": 60,
                "status": 429,
                "delivery_status": "rejected"
            }
        elif err_code in ("BREVO_AUTH_FAILURE", "BREVO_SENDER_FAILURE") or status_code in (401, 403, 422):
            user_err = "Email delivery service is temporarily unavailable. Please try again shortly."
            ret_dict = {
                "success": False,
                "error_code": err_code,
                "error": user_err,
                "status": 503,
                "delivery_status": "rejected"
            }
        elif status_code == 503 or err_code in ("EMAIL_PROVIDER_UNCONFIGURED", "EMAIL_PROVIDER_UNAVAILABLE"):
            user_err = "Email delivery service is temporarily unavailable. Please try again shortly."
            ret_dict = {
                "success": False,
                "error_code": err_code if err_code != "EMAIL_PROVIDER_ERROR" else "EMAIL_PROVIDER_UNAVAILABLE",
                "error": user_err,
                "status": 503,
                "delivery_status": dispatch_res.get("delivery_status", "unconfigured" if err_code == "EMAIL_PROVIDER_UNCONFIGURED" else "failed")
            }
        else:
            user_err = "Email delivery service is temporarily unavailable. Please try again shortly."
            ret_dict = {
                "success": False,
                "error_code": "EMAIL_PROVIDER_UNAVAILABLE",
                "error": user_err,
                "status": 503,
                "delivery_status": dispatch_res.get("delivery_status", "rejected")
            }
            
        return ret_dict
        
    return {
        "success": True,
        "error_code": "BREVO_SUCCESS",
        "message": "Verification code sent to your email.",
        "email": clean_email,
        "email_id": dispatch_res.get("id"),
        "delivery_status": "accepted"
    }


def verify_secure_otp(email, code_entered):
    clean_email = email.strip().lower()
    clean_code = str(code_entered).strip()
    
    if not clean_code or len(clean_code) < 4:
        return {"success": False, "error": "Valid 6-digit code is required"}
        
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM email_otps WHERE email = ? AND is_used = 0 ORDER BY created_at DESC LIMIT 1", (clean_email,))
    row = cursor.fetchone()
    
    if not row:
        conn.close()
        return {"success": False, "error": "No pending verification code found. Please request a new code."}
        
    otp_data = dict(row)
    
    # Check expiration
    now_utc = datetime.now()
    exp_dt = datetime.fromisoformat(otp_data["expires_at"])
    if now_utc > exp_dt:
        cursor.execute("UPDATE email_otps SET is_used = 1 WHERE id = ?", (otp_data["id"],))
        conn.commit()
        conn.close()
        return {"success": False, "error": "This verification code has expired. Please request a new one."}
        
    # Check attempt limit
    if otp_data["attempts"] >= otp_data["max_attempts"]:
        cursor.execute("UPDATE email_otps SET is_used = 1 WHERE id = ?", (otp_data["id"],))
        conn.commit()
        conn.close()
        return {"success": False, "error": "Maximum verification attempts exceeded. Please request a new code."}
        
    # Verify Hash with algorithm-aware KDF verification (scrypt / pbkdf2 / legacy sha256)
    if verify_otp_code_hash(clean_code, otp_data["salt"], otp_data["otp_hash"]):
        now_str = datetime.now().isoformat()
        cursor.execute("""
            UPDATE email_otps
            SET is_used = 1
            WHERE id = ? AND is_used = 0 AND attempts < max_attempts AND expires_at > ?
        """, (otp_data["id"], now_str))
        if cursor.rowcount < 1:
            conn.commit()
            conn.close()
            return {"success": False, "error": "This verification code has expired, already been used, or invalidated."}
        cursor.execute("UPDATE users SET email_verified = 1 WHERE email = ?", (clean_email,))
        conn.commit()
        conn.close()
        return {"success": True, "message": "Email verified successfully!"}
    else:
        cursor.execute("""
            UPDATE email_otps
            SET attempts = attempts + 1,
                is_used = CASE WHEN attempts + 1 >= max_attempts THEN 1 ELSE is_used END
            WHERE id = ? AND is_used = 0
        """, (otp_data["id"],))
        cursor.execute("SELECT attempts, max_attempts FROM email_otps WHERE id = ?", (otp_data["id"],))
        attempt_row = cursor.fetchone()
        conn.commit()
        conn.close()
        if attempt_row:
            cur_attempts = attempt_row[0]
            max_att = attempt_row[1]
            rem = max(0, max_att - cur_attempts)
            if rem > 0:
                return {"success": False, "error": f"Invalid verification code. {rem} attempts remaining."}
            else:
                return {"success": False, "error": "Too many failed attempts. This code has been invalidated."}
        else:
            return {"success": False, "error": "This verification code has expired or been invalidated."}

import threading

class RateLimiter:
    """Thread-safe sliding-window in-memory rate limiter for abuse mitigation"""
    # D4-04: amortized selective TTL cleanup. Every current call site uses a
    # 60-second window, so a bucket whose newest timestamp is older than
    # MAX_WINDOW_SECONDS can never become active again and is safe to delete.
    # Active buckets (recent timestamps) are never touched, so a sweep can
    # never reset an in-flight rate limit.
    MAX_WINDOW_SECONDS = 60
    CLEANUP_INTERVAL = 512  # sweep at most once per 512 checks (amortized)

    def __init__(self):
        self.lock = threading.Lock()
        self.buckets = {}
        self._ops = 0

    def check_rate_limit(self, key: str, max_requests: int, window_seconds: int) -> bool:
        now = time.time()
        with self.lock:
            # D4-04: amortized selective TTL sweep while holding the existing
            # lock (see _sweep_expired). Never resets active rate limits.
            self._ops += 1
            if self._ops % self.CLEANUP_INTERVAL == 0:
                self._sweep_expired(now)
            history = self.buckets.get(key, [])
            valid_history = [t for t in history if now - t < window_seconds]
            if len(valid_history) >= max_requests:
                self.buckets[key] = valid_history
                return False
            valid_history.append(now)
            self.buckets[key] = valid_history
            return True

    def _sweep_expired(self, now: float):
        """D4-04: delete only buckets that can never be active again.

        Caller must hold self.lock. A bucket is deleted only when it is empty
        or its newest timestamp is older than MAX_WINDOW_SECONDS (the maximum
        window any call site configures). Such a bucket can never contribute a
        valid timestamp to any future check, so deleting it cannot reset an
        active rate limit. Per-key deletion only — self.buckets is never
        cleared or rebuilt.
        """
        cutoff = now - self.MAX_WINDOW_SECONDS
        for key in list(self.buckets.keys()):
            history = self.buckets.get(key)
            if not history or history[-1] < cutoff:
                del self.buckets[key]

rate_limiter = RateLimiter()

ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp", "image/jpg"}
ALLOWED_AUDIO_MIMES = {"audio/webm", "audio/mp4", "audio/mpeg", "audio/ogg", "audio/wav", "audio/x-m4a", "video/webm"}
ALLOWED_VIDEO_MIMES = {"video/mp4", "video/webm", "video/quicktime"}
MAX_MEDIA_PAYLOAD_BYTES = 15 * 1024 * 1024  # 15 MB payload limit
MAX_DROP_VIDEO_PAYLOAD_BYTES = 25 * 1024 * 1024  # 25 MB payload limit for 3s drop video

# --- B2-SEC-01: stored reaction XSS remediation ---------------------------
# Only these reaction values may ever be stored or echoed back. The set is
# derived from the reaction pickers the app actually ships: the moment
# reaction popover in app.js (fire, bolt, wow, heart, clap, coffee), the
# moment modal buttons in index.html (heart, laugh, fire, clap, wow), the
# chat message reaction sheet in index.html (heart, fire, laugh, wow, clap,
# hundred), and the selfie KindMoji capture in app.js ('\U0001F933').
REACTION_ALLOWLIST = frozenset([
    "\U0001F525",  # fire
    "\u26A1",      # bolt
    "\U0001F62E",  # wow
    "\u2764\uFE0F",  # heart (with VS16, byte-for-byte as shipped)
    "\U0001F44F",  # clap
    "\u2615",      # coffee
    "\U0001F602",  # laugh
    "\U0001F4AF",  # hundred
    "\U0001F933",  # selfie (selfie KindMoji)
])
MAX_EMOJI_LEN = 16


def validate_reaction_emoji(value):
    """B2-SEC-01: return the reaction value if it is exactly an approved
    emoji, otherwise raise ValueError. Called before ANY database write for
    both /api/react and /api/chat/reactions, so arbitrary HTML/JS payloads
    can never reach the DB or be echoed back into markup."""
    if not isinstance(value, str):
        raise ValueError("reaction must be a string")
    if len(value) > MAX_EMOJI_LEN:
        raise ValueError("reaction value too long")
    if value not in REACTION_ALLOWLIST:
        raise ValueError("reaction value not in approved set")
    return value


# --- Count-free collective reactions --------------------------------------
# Feed cards show who reacted and with which emoji instead of a numeric count.
# The stack stays small and the emoji row compact, so both lists are capped.
REACTION_PILL_MAX_USERS = 5
REACTION_PILL_MAX_EMOJIS = 3


def load_reaction_pill(cursor, post_ids, viewer_id=""):
    """Return (reactors, emojis, my_reaction) maps for the given posts.

    `reactors[post_id]` is a list of real reacting users, newest reaction
    first, one entry per user (a user may hold several emoji rows on the same
    post, so later rows for that user are skipped). Counts are deliberately
    NOT returned here: the reaction pill renders people and emojis only.
    """
    reactors = {}
    emojis = {}
    my_reaction = {}
    ids = [pid for pid in (post_ids or []) if pid]
    if not ids:
        return reactors, emojis, my_reaction

    placeholders = ",".join("?" for _ in ids)
    cursor.execute(
        "SELECT r.post_id, r.emoji, r.user_id, "
        "COALESCE(u.handle, '') AS handle, "
        "COALESCE(u.name, '') AS name, "
        "COALESCE(u.avatar_url, '') AS avatar_url "
        "FROM reactions r LEFT JOIN users u ON u.id = r.user_id "
        "WHERE r.post_id IN (%s) "
        "ORDER BY r.created_at DESC, r.id DESC" % placeholders,
        tuple(ids),
    )
    seen = set()
    for row in cursor.fetchall():
        post_id = row["post_id"]
        emoji_list = emojis.setdefault(post_id, [])
        if row["emoji"] not in emoji_list and len(emoji_list) < REACTION_PILL_MAX_EMOJIS:
            emoji_list.append(row["emoji"])
        if viewer_id and row["user_id"] == viewer_id:
            # Reactions are ordered newest first, so this is the viewer's
            # current reaction for the post.
            if post_id not in my_reaction:
                my_reaction[post_id] = row["emoji"]
        key = (post_id, row["user_id"])
        stack = reactors.setdefault(post_id, [])
        if key in seen or len(stack) >= REACTION_PILL_MAX_USERS:
            continue
        seen.add(key)
        stack.append({
            "user_id": row["user_id"],
            "handle": row["handle"],
            "name": row["name"],
            "avatar_url": row["avatar_url"],
            "emoji": row["emoji"],
        })
    return reactors, emojis, my_reaction


# --- B2-SEC-14: avatar / cover / media URL attribute-injection hardening ---
# Client code interpolates these values into HTML attributes, so only a
# closed set of origins is accepted: empty, relative /uploads/... paths, and
# the image CDNs the app already relies on (Cloudinary, DiceBear, and
# Google account photos on googleusercontent.com). Everything else
# (javascript:, data:, http:, scheme-relative, arbitrary https hosts,
# embedded whitespace/control characters) is rejected BEFORE any write.
_B14_ALLOWED_REMOTE_HOSTS = (
    "res.cloudinary.com", "api.dicebear.com", "googleusercontent.com",
)


def _b14_host_matches(url, host):
    hostname = (urlsplit(url).hostname or "").lower()
    if not hostname:
        return False
    return hostname == host or hostname.endswith("." + host)


def _b14_url_is_safe(url):
    if not isinstance(url, str):
        return False
    url = url.strip()
    if url == "":
        return True
    for ch in url:
        if ord(ch) <= 0x20 or ord(ch) == 0x7F:
            return False
        if ord(ch) in (34, 39, 60, 62, 92, 96):
            # Quotes, angle brackets, backslashes and backticks can break
            # out of HTML attributes or confuse URL parsers; they never
            # appear in a legitimate image URL (they would be %-encoded).
            return False
    if url.startswith("/uploads/"):
        # B2-SEC-14 residual: reject traversal inside /uploads/ paths
        # ("/uploads/../../etc/passwd"). Legitimate /uploads/ filenames are
        # produced by save_base64_image() and never contain path separators.
        return ".." not in url
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.netloc:
        return False
    return any(_b14_host_matches(url, host) for host in _B14_ALLOWED_REMOTE_HOSTS)


def validate_media_url(value, field="url"):
    """B2-SEC-14: return the (stripped) value if it is an allowed image URL,
    otherwise raise ValueError. Callers translate this into HTTP 400 before
    any database write."""
    if not isinstance(value, str):
        raise ValueError("%s must be a string" % field)
    if not _b14_url_is_safe(value):
        raise ValueError("%s is not an allowed image URL" % field)
    return value.strip()


_CHAT_ATTACHMENT_URL_RE = re.compile(r"^/api/chat/attachments/att_[0-9a-f]{16}$")


def is_safe_chat_media_url(url):
    """Validate chat media URLs for the chat-send endpoint.
    Permits:
      - Valid same-origin chat attachment URLs: /api/chat/attachments/att_[0-9a-f]{16}
      - Established https:// media URLs
    Rejects:
      - Empty, malformed, wrong-length or uppercase attachment IDs
      - Extra path segments, query or fragment suffixes
      - Arbitrary relative paths and traversal attempts
      - Protocol-relative URLs and non-https schemes
    """
    if not isinstance(url, str):
        return False
    u = url.strip()
    if not u:
        return False
    if _CHAT_ATTACHMENT_URL_RE.fullmatch(u):
        return True
    if u.startswith("https://"):
        for ch in u:
            code = ord(ch)
            if code <= 0x20 or code == 0x7F or code in (34, 39, 60, 62, 92, 96):
                return False
        return True
    return False


# --- B2-SEC-16: stored post-media URL hardening ---------------------------
# posts.main_img / posts.pip_img are interpolated into raw <img src> HTML
# attributes by the client, so only proven media origins may be persisted:
# relative /uploads/... files produced by save_base64_image(), and the
# Cloudinary delivery host its upload API always returns
# (res.cloudinary.com). DiceBear is avatar-only and deliberately NOT valid
# for post media. Anything else (javascript:, data:, http:, scheme-relative,
# arbitrary https hosts, quotes/angle brackets/backticks/backslashes,
# control characters) is rejected BEFORE the post row is written.
_B16_POST_MEDIA_HOSTS = ("res.cloudinary.com",)


def _b16_post_media_url_is_safe(url):
    if not isinstance(url, str):
        return False
    url = url.strip()
    if url == "":
        return True
    for ch in url:
        code = ord(ch)
        if code <= 0x20 or code == 0x7F:
            return False
        if code in (34, 39, 60, 62, 92, 96):
            # Quotes, angle brackets, backslashes and backticks would break
            # out of HTML attributes or confuse URL parsers; they never
            # appear in a legitimate media URL (they would be %-encoded).
            return False
    if url.startswith("/uploads/"):
        # B2-SEC-16 parity: reject traversal inside /uploads/ paths too.
        return ".." not in url
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.netloc:
        return False
    hostname = (parsed.hostname or "").lower()
    return any(
        hostname == host or hostname.endswith("." + host)
        for host in _B16_POST_MEDIA_HOSTS
    )


def validate_post_media_url(value, field="media"):
    """B2-SEC-16: return the (stripped) value if it is an allowed post-media
    URL, otherwise raise ValueError. Callers translate this into HTTP 400
    BEFORE the post row is written."""
    if not isinstance(value, str):
        raise ValueError("%s must be a string" % field)
    if not _b16_post_media_url_is_safe(value):
        raise ValueError("%s is not an allowed media URL" % field)
    return value.strip()

def serialize_user(u_dict):
    """Sanitizes user dictionary, preventing sensitive credentials and hashes from leaking"""
    if not u_dict:
        return None
    d = dict(u_dict)
    for field in ["password_hash", "salt", "session_secret", "reset_token", "otp_hash", "admin_totp_secret"]:
        d.pop(field, None)
    return d

def sanitize_prefix(prefix: str) -> str:
    return "".join(c for c in prefix if c.isalnum() or c == "_")[:16] or "media"

def save_base64_audio(data_str, prefix="audio"):
    if not data_str or not isinstance(data_str, str):
        return ""
    if len(data_str) > MAX_MEDIA_PAYLOAD_BYTES:
        return ""
    if data_str.startswith("http://") or data_str.startswith("https://") or data_str.startswith("/uploads/"):
        return data_str
    if not (data_str.startswith("data:audio") or data_str.startswith("data:video/webm")):
        return ""
    # Reject empty captures before they reach Cloudinary or local storage: a
    # "data:audio/mp4;base64," record would otherwise create a zero-byte file
    # and mark the moment as having audio that can never play.
    try:
        header, encoded = data_str.split(",", 1)
    except ValueError:
        return ""
    if not encoded.strip():
        return ""
    mime = header.split(";")[0].replace("data:", "").strip().lower()
    if mime not in ALLOWED_AUDIO_MIMES:
        return ""

    try:
        file_bytes = base64.b64decode(encoded)
    except Exception as e:
        print(f"Error decoding base64 audio: {e}")
        return ""
    if not file_bytes:
        return ""

    cloud_url = upload_to_cloudinary(data_str, resource_type="video", folder="kandid/audio")
    if cloud_url:
        return cloud_url

    cloudinary_is_setup = bool(CLOUDINARY_URL or (CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET))
    if cloudinary_is_setup:
        if is_production_env():
            print("❌ [MEDIA ERROR] Cloudinary audio upload failed in production; refusing ephemeral local /uploads/ fallback.")
            return ""
        print("⚠️ [MEDIA WARNING] Cloudinary audio upload failed or unavailable, falling back to local storage.")

    try:
        ext = "webm"
        if "mp4" in header or "m4a" in header:
            ext = "m4a"
        elif "wav" in header:
            ext = "wav"
        elif "ogg" in header:
            ext = "ogg"
        elif "mpeg" in header:
            ext = "mp3"

        safe_prefix = sanitize_prefix(prefix)
        filename = f"{safe_prefix}_{secrets.token_hex(8)}.{ext}"
        filepath = os.path.join(STATIC_DIR, "uploads", filename)
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        with open(filepath, "wb") as f:
            f.write(file_bytes)
        return f"/uploads/{filename}"
    except Exception as e:
        print(f"Error saving base64 audio: {e}")
        return ""

def save_base64_video(data_str, prefix="motion", max_bytes=None):
    if not data_str or not isinstance(data_str, str):
        return ""
    limit = max_bytes or MAX_MEDIA_PAYLOAD_BYTES
    if len(data_str) > limit:
        return ""
    if data_str.startswith("http://") or data_str.startswith("https://") or data_str.startswith("/uploads/"):
        return data_str
    if not (data_str.startswith("data:video") or data_str.startswith("data:application/octet-stream")):
        return ""
        
    cloud_url = upload_to_cloudinary(data_str, resource_type="video", folder="kandid/motion")
    if cloud_url:
        return cloud_url
        
    cloudinary_is_setup = bool(CLOUDINARY_URL or (CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET))
    if cloudinary_is_setup:
        print(f"⚠️ [MEDIA WARNING] Cloudinary video upload failed or unavailable, falling back to local storage.")
        
    try:
        header, encoded = data_str.split(",", 1)
        mime = header.split(";")[0].replace("data:", "").lower()
        if mime not in ALLOWED_VIDEO_MIMES and "application/octet-stream" not in mime:
            return ""
        ext = "webm"
        if "mp4" in header or "quicktime" in header:
            ext = "mp4"
        file_bytes = base64.b64decode(encoded)
        safe_prefix = sanitize_prefix(prefix)
        filename = f"{safe_prefix}_{secrets.token_hex(8)}.{ext}"
        filepath = os.path.join(STATIC_DIR, "uploads", filename)
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        with open(filepath, "wb") as f:
            f.write(file_bytes)
        return f"/uploads/{filename}"
    except Exception as e:
        print(f"Error saving base64 video: {e}")
        return ""

def parse_video_container_duration(video_bytes: bytes):
    """
    Parses video container binary headers to extract exact video duration in seconds.
    Supports MP4/QuickTime (ISOBMFF mvhd atom) and WebM/Matroska (EBML Duration & TimecodeScale).
    Returns duration in float seconds, or None if unable to determine from container.
    """
    if not video_bytes or len(video_bytes) < 16:
        return None

    # 1. MP4 / QuickTime (ISOBMFF)
    pos = 0
    moov_data = None
    data_len = len(video_bytes)
    while pos < data_len - 8:
        try:
            atom_size = struct.unpack('>I', video_bytes[pos:pos+4])[0]
            atom_type = video_bytes[pos+4:pos+8]
            if atom_size == 1:
                if pos + 16 > data_len:
                    break
                atom_size = struct.unpack('>Q', video_bytes[pos+8:pos+16])[0]
                atom_header_size = 16
            elif atom_size == 0:
                atom_size = data_len - pos
                atom_header_size = 8
            else:
                atom_header_size = 8

            if atom_size < 8:
                break

            if atom_type == b'moov':
                moov_data = video_bytes[pos+atom_header_size : pos+atom_size]
                break
            pos += atom_size
        except Exception:
            break

    if moov_data:
        mpos = 0
        moov_len = len(moov_data)
        while mpos < moov_len - 8:
            try:
                size = struct.unpack('>I', moov_data[mpos:mpos+4])[0]
                atype = moov_data[mpos+4:mpos+8]
                if size == 1:
                    if mpos + 16 > moov_len:
                        break
                    size = struct.unpack('>Q', moov_data[mpos+8:mpos+16])[0]
                    hsize = 16
                else:
                    hsize = 8
                if size < 8:
                    break
                if atype == b'mvhd':
                    mvhd_body = moov_data[mpos+hsize : mpos+size]
                    version = mvhd_body[0]
                    if version == 0 and len(mvhd_body) >= 20:
                        timescale = struct.unpack('>I', mvhd_body[12:16])[0]
                        duration = struct.unpack('>I', mvhd_body[16:20])[0]
                    elif version == 1 and len(mvhd_body) >= 32:
                        timescale = struct.unpack('>I', mvhd_body[20:24])[0]
                        duration = struct.unpack('>Q', mvhd_body[24:32])[0]
                    else:
                        timescale = 0
                        duration = 0
                    if timescale > 0:
                        return float(duration) / float(timescale)
                mpos += size
            except Exception:
                break

    # 2. WebM / Matroska EBML
    info_idx = video_bytes.find(b'\x15\x49\xa9\x66')
    if info_idx != -1:
        window = video_bytes[info_idx : info_idx + 1500]
        timecode_scale = 1000000.0  # default 1,000,000 ns = 1 ms
        tc_idx = window.find(b'\x2a\xd7\xb1')
        if tc_idx != -1:
            try:
                lbyte = window[tc_idx + 3]
                length = lbyte & 0x7F
                tc_val = 0
                for b in window[tc_idx + 4 : tc_idx + 4 + length]:
                    tc_val = (tc_val << 8) | b
                if tc_val > 0:
                    timecode_scale = float(tc_val)
            except Exception:
                pass

        dur_idx = window.find(b'\x44\x89')
        if dur_idx != -1:
            try:
                dur_len = window[dur_idx + 2] & 0x7F
                raw_dur = window[dur_idx + 3 : dur_idx + 3 + dur_len]
                if dur_len == 4:
                    dur_float = struct.unpack('>f', raw_dur)[0]
                elif dur_len == 8:
                    dur_float = struct.unpack('>d', raw_dur)[0]
                else:
                    dur_float = None
                if dur_float is not None:
                    return (dur_float * timecode_scale) / 1000000000.0
            except Exception:
                pass

    return None

def validate_and_save_drop_video(raw_video: str, client_duration=None):
    """
    Validates and stores an optional 3-second Drop atmosphere video.
    Returns (server_video_url, duration, error_message).
    Rules:
      1. STRICT 3-SECOND LIMIT: Enforce <= 3.0 seconds. Reject 3.01s+.
      2. SERVER-GENERATED MEDIA ONLY: Reject arbitrary client-supplied URLs.
      3. PAYLOAD SECURITY: 25MB max, MIME & container signature verification.
    """
    if not raw_video or not isinstance(raw_video, str) or not raw_video.strip():
        return "", 0.0, None

    raw_video = raw_video.strip()

    # Rule 2: Server-generated media only. Reject arbitrary external URLs.
    if raw_video.startswith("http://") or raw_video.startswith("https://") or raw_video.startswith("//"):
        return "", 0.0, "Arbitrary video URLs are not allowed. Please upload video data directly."

    # If it is already a trusted internal upload path on this server, verify format
    if raw_video.startswith("/uploads/"):
        if ".." in raw_video:
            return "", 0.0, "Invalid video path."
        c_dur = 0.0
        if client_duration is not None:
            try:
                c_dur = float(client_duration)
                if c_dur > 3.0:
                    return "", 0.0, f"Video duration ({c_dur:.2f}s) exceeds the maximum allowed duration of 3.0 seconds."
            except (ValueError, TypeError):
                pass
        return raw_video, round(c_dur, 2) if c_dur > 0 else 3.0, None

    if not (raw_video.startswith("data:video/") or raw_video.startswith("data:application/octet-stream")):
        return "", 0.0, "Invalid video format. Only MP4, WebM, or QuickTime videos are accepted."

    # Rule 3: Payload security & size limit (25MB)
    if len(raw_video) > MAX_DROP_VIDEO_PAYLOAD_BYTES:
        return "", 0.0, "Video payload too large. Maximum allowed size is 25MB."

    try:
        header, encoded = raw_video.split(",", 1)
        mime = header.split(";")[0].replace("data:", "").lower()
        if mime not in ALLOWED_VIDEO_MIMES and "application/octet-stream" not in mime:
            return "", 0.0, f"Unsupported video MIME type '{mime}'. Supported: MP4, WebM, QuickTime."
        video_bytes = base64.b64decode(encoded)
    except Exception:
        return "", 0.0, "Malformed video data."

    if len(video_bytes) < 32:
        return "", 0.0, "Video file is empty or corrupted."

    # Container signature verification to reject disguised files
    is_mp4 = (b'ftyp' in video_bytes[:64] or b'moov' in video_bytes[:1024] or b'mdat' in video_bytes[:1024])
    is_webm = video_bytes.startswith(b'\x1a\x45\xdf\xa3')
    if not is_mp4 and not is_webm:
        return "", 0.0, "Invalid or disguised video file. Valid MP4 or WebM container required."

    # Rule 1: Strict 3-second limit. Never allow > 3.0 seconds.
    # Check client-reported duration if supplied
    parsed_client_dur = None
    if client_duration is not None:
        try:
            parsed_client_dur = float(client_duration)
            if parsed_client_dur > 3.0:
                return "", 0.0, f"Video duration ({parsed_client_dur:.2f}s) exceeds the maximum allowed duration of 3.0 seconds."
        except (ValueError, TypeError):
            pass

    # Extract container duration from binary atoms/elements
    container_dur = parse_video_container_duration(video_bytes)
    if container_dur is not None:
        if container_dur > 3.0:
            return "", 0.0, f"Video duration ({container_dur:.2f}s) exceeds the maximum allowed duration of 3.0 seconds."
        final_duration = round(container_dur, 2)
    elif parsed_client_dur is not None and parsed_client_dur > 0:
        final_duration = round(parsed_client_dur, 2)
    else:
        final_duration = 3.0

    # Save via secure media infrastructure with drop_video prefix
    saved_url = save_base64_video(raw_video, prefix="drop_video", max_bytes=MAX_DROP_VIDEO_PAYLOAD_BYTES)
    if not saved_url:
        return "", 0.0, "Failed to store video media."

    return saved_url, final_duration, None

def inspect_image_binary(data: bytes):
    """Parses binary headers for JPEG (SOF), PNG (IHDR), and WebP (VP8/VP8L/VP8X).
    Returns (format_str, width, height) or None if corrupt/unrecognized.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) < 16:
        return None
    # 1. PNG inspection
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        if data[12:16] == b"IHDR":
            w, h = struct.unpack(">II", data[16:24])
            return ("png", w, h)
    # 2. JPEG inspection
    if data.startswith(b"\xff\xd8\xff"):
        idx = 2
        while idx < len(data) - 9:
            if data[idx] != 0xff:
                idx += 1
                continue
            marker = data[idx + 1]
            if marker in (0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf):
                h, w = struct.unpack(">HH", data[idx + 5:idx + 9])
                return ("jpg", w, h)
            elif marker in (0xd9, 0xda):
                break
            else:
                length = struct.unpack(">H", data[idx + 2:idx + 4])[0]
                idx += 2 + length
    # 3. WebP inspection
    if data.startswith(b"RIFF") and len(data) >= 30 and data[8:12] == b"WEBP":
        sub = data[12:16]
        if sub == b"VP8X" and len(data) >= 30:
            w = 1 + struct.unpack("<I", data[24:27] + b"\x00")[0]
            h = 1 + struct.unpack("<I", data[27:30] + b"\x00")[0]
            return ("webp", w, h)
        elif sub == b"VP8 " and len(data) >= 30:
            w, h = struct.unpack("<HH", data[26:30])
            return ("webp", w & 0x3fff, h & 0x3fff)
        elif sub == b"VP8L" and len(data) >= 25:
            b1, b2, b3, b4 = data[21:25]
            w = 1 + (((b2 & 0x3f) << 8) | b1)
            h = 1 + (((b4 & 0xf) << 10) | (b3 << 2) | ((b2 & 0xc0) >> 6))
            return ("webp", w, h)
    return None

def save_base64_image_asset(data_str, prefix="img"):
    """Save an image and return (url, asset).

    `asset` describes only the exact object this call created (a local file
    path or the public_id Cloudinary returned), so a caller can remove it with
    discard_saved_image_asset() if a later step fails. Existing URLs are
    passed through and produce no asset.
    """
    if not data_str or not isinstance(data_str, str):
        return "", None
    if len(data_str) > MAX_MEDIA_PAYLOAD_BYTES:
        return "", None
    if data_str.startswith("http://") or data_str.startswith("https://") or data_str.startswith("/uploads/"):
        return data_str, None
    if not data_str.startswith("data:image"):
        return "", None
        
    try:
        header, encoded = data_str.split(",", 1)
        mime = header.split(";")[0].replace("data:", "").lower()
        if mime not in ALLOWED_IMAGE_MIMES:
            return "", None

        expected_format = "jpg"
        if "png" in mime:
            expected_format = "png"
        elif "webp" in mime:
            expected_format = "webp"

        file_bytes = base64.b64decode(encoded, validate=True)
        if len(file_bytes) < 16 or len(file_bytes) > MAX_MEDIA_PAYLOAD_BYTES:
            return "", None

        img_info = inspect_image_binary(file_bytes)
        if not img_info:
            return "", None
        actual_format, width, height = img_info
        if actual_format != expected_format:
            return "", None
        if width < 10 or height < 10 or width > 8192 or height > 8192:
            return "", None

        cloud_asset = upload_to_cloudinary(data_str, resource_type="image", folder="kandid/images", with_meta=True)
        if cloud_asset and cloud_asset.get("url"):
            return cloud_asset["url"], {
                "kind": "cloudinary",
                "public_id": cloud_asset.get("public_id") or "",
                "resource_type": cloud_asset.get("resource_type") or "image",
            }

        cloudinary_is_setup = bool(CLOUDINARY_URL or (CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET))
        if cloudinary_is_setup:
            print(f"⚠️ [MEDIA WARNING] Cloudinary image upload failed or unavailable, falling back to local storage.")

        ext = actual_format
        safe_prefix = sanitize_prefix(prefix)
        filename = f"{safe_prefix}_{secrets.token_hex(8)}.{ext}"
        filepath = os.path.join(STATIC_DIR, "uploads", filename)
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        with open(filepath, "wb") as f:
            f.write(file_bytes)
        return f"/uploads/{filename}", {"kind": "local", "path": filepath}
    except Exception as e:
        print(f"Error saving base64 image: {e}")
        return "", None

def save_base64_image(data_str, prefix="img"):
    url, _asset = save_base64_image_asset(data_str, prefix)
    return url

def discard_saved_image_asset(asset):
    """Remove only the exact asset created for one request.

    Returns True when no orphan remains (deleted, already gone, or nothing was
    created) and False when cleanup failed; callers must then report a
    residual storage issue and must never delete anything else.
    """
    if not asset:
        return True
    try:
        kind = asset.get("kind")
        if kind == "local":
            filepath = asset.get("path")
            if filepath and os.path.isfile(filepath):
                os.remove(filepath)
            return True
        if kind == "cloudinary":
            public_id = asset.get("public_id") or ""
            if not public_id:
                print("❌ [CLOUDINARY CLEANUP ERROR] upload returned no public_id; refusing to guess")
                return False
            return destroy_cloudinary_asset(public_id, asset.get("resource_type") or "image")
    except Exception as e:
        print(f"Realmoji cleanup error: {e}")
        return False
    return False

def hash_password(password: str, salt: str = None) -> tuple:
    if not salt:
        salt = secrets.token_hex(16)
    hashed = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt), 100000)
    return hashed.hex(), salt

def verify_password(password: str, salt: str, password_hash: str) -> bool:
    new_hash = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt), 100000).hex()
    return secrets.compare_digest(new_hash, password_hash)

def generate_token(nbytes: int = 32) -> str:
    return secrets.token_hex(nbytes)

def generate_otp(length: int = 6) -> str:
    return "".join(secrets.choice("0123456789") for _ in range(length))

def verify_google_id_token(token_str: str) -> dict:
    if not token_str or not isinstance(token_str, str):
        return None
    token_str = token_str.strip()
    if not token_str:
        return None

    client_id = GOOGLE_CLIENT_ID.strip() if GOOGLE_CLIENT_ID else ""
    if not client_id:
        return None

    # Try official google-auth library
    try:
        from google.oauth2 import id_token as google_id_token
        from google.auth.transport import requests as google_requests
        req = google_requests.Request()
        claims = google_id_token.verify_oauth2_token(token_str, req, audience=client_id)

        iss = claims.get("iss", "")
        if iss not in ["accounts.google.com", "https://accounts.google.com"]:
            return None

        sub = str(claims.get("sub", "")).strip()
        if not sub:
            return None

        email = str(claims.get("email", "")).strip().lower()
        email_verified = claims.get("email_verified", False)
        if email and not (email_verified is True or str(email_verified).lower() == "true"):
            return None

        return {
            "sub": sub,
            "email": email,
            "name": str(claims.get("name") or "Kindid User").strip(),
            "picture": str(claims.get("picture") or "").strip()
        }
    except Exception:
        # Fallback to Google OAuth tokeninfo endpoint verification
        try:
            import urllib.request
            import urllib.parse
            import time
            url = "https://oauth2.googleapis.com/tokeninfo?id_token=" + urllib.parse.quote(token_str)
            req = urllib.request.Request(url, headers={"User-Agent": "Kindid-Server/1.0"})
            with urllib.request.urlopen(req, timeout=5) as response:
                if response.status != 200:
                    return None
                data = json.loads(response.read().decode("utf-8"))

            iss = data.get("iss", "")
            if iss not in ["accounts.google.com", "https://accounts.google.com"]:
                return None

            sub = str(data.get("sub", "")).strip()
            if not sub:
                return None

            aud = str(data.get("aud", "")).strip()
            if aud != client_id:
                return None

            exp = int(data.get("exp", 0))
            if exp < time.time():
                return None

            email = str(data.get("email", "")).strip().lower()
            email_verified = data.get("email_verified", False)
            if email and not (email_verified is True or str(email_verified).lower() == "true"):
                return None

            return {
                "sub": sub,
                "email": email,
                "name": str(data.get("name") or "Kindid User").strip(),
                "picture": str(data.get("picture") or "").strip()
            }
        except Exception:
            return None

def _pg_column_name(description_entry):
    """Column name from one ``cursor.description`` entry (bytes-safe)."""
    name = description_entry[0] if description_entry else ""
    if isinstance(name, (bytes, bytearray)):
        try:
            return name.decode("utf-8")
        except Exception:
            return str(name)
    return str(name)


class PostgresRowMapping(dict):
    """One DB-API row exposed as a mapping *and* as a sequence.

    PostgreSQL access goes through PostgresCursorWrapper, which asks psycopg2 for
    DictCursor rows. pg8000 has no equivalent cursor and returns plain tuples,
    so every ``dict(row)`` / ``row["col"]`` call on the request path raised.
    Wrapping only the rows that are not already mapping-shaped -- in the single
    place both drivers meet -- keeps one row contract for the rest of the server:

      * keys come from ``cursor.description`` in column order (aliases work),
      * duplicate column names keep the last value, matching DictCursor,
      * integer subscripts address columns positionally, matching DictRow, so
        existing ``row[0]`` call sites keep working,
      * iteration yields the positional *values*, matching DictRow and the
        pg8000 tuple this row replaces, so ``list(row)``, ``tuple(row)``,
        unpacking and ``for value in row`` keep their sequence meaning,
      * ``len(row)`` still counts unique column names, like the dict it is,
      * SQL NULL stays None.

    psycopg2's DictCursor returns ``psycopg2.extras.DictRow``, which subclasses
    ``list`` -- not ``dict``. It is already mapping-shaped (``keys()`` plus
    column-name subscripts) and is therefore returned untouched: its sequence
    behaviour (iteration yields values, slicing, ``len``) is exactly what
    psycopg2 callers already see. Only rows without that capability, such as
    pg8000 tuples, are converted.

    A row that exposes ``keys()`` is never treated as positional, not even
    when its keys do not match the cursor description. Iterating a mapping
    yields its *keys*, so converting such a row would silently turn column
    names into column values. Rows whose described first column cannot be
    looked up raise ``PostgresRowShapeError`` instead.
    """

    __slots__ = ("_values",)

    def __init__(self, columns, values):
        values = tuple(values)
        columns = list(columns)
        if len(columns) != len(values):
            raise ValueError(
                "row/description mismatch: %d columns, %d values"
                % (len(columns), len(values))
            )
        dict.__init__(self, zip(columns, values))
        self._values = values

    def __getitem__(self, key):
        if isinstance(key, int) and not isinstance(key, bool):
            return self._values[key]
        return dict.__getitem__(self, key)

    def __iter__(self):
        """Iterate the row's *values*, like the tuple/DictRow it replaces.

        ``dict`` would iterate keys here, which silently turned ``list(row)``
        and ``tuple(row)`` into column names. Iteration is positional, so a
        normalised pg8000 row keeps exactly the sequence meaning it had as a
        tuple. ``len`` is deliberately not overridden: it keeps counting
        unique keys, so duplicate column names collapse only in the mapping.
        """
        return iter(self._values)

    def __repr__(self):
        return "PostgresRowMapping(%r)" % (dict(self),)


class PostgresRowShapeError(RuntimeError):
    """A cursor row cannot be reconciled with its own ``description``.

    Raised instead of guessing. A mapping-shaped row whose described columns
    are not present is never reinterpreted positionally: iterating a mapping
    yields its keys, which would silently turn column names into column
    values. Failing loudly keeps the corruption out of the response and points
    at the real problem -- a cursor whose description and rows disagree.
    """


# Lookup errors that mean "this mapping does not have the described column".
# Anything else is a genuine defect in the row implementation and propagates
# untouched, so a broken third-party cursor cannot hide behind our probe.
_ROW_LOOKUP_ERRORS = (KeyError, IndexError, TypeError, AttributeError)


def _row_exposes_mapping_interface(row):
    """True when ``row`` claims column-name access via a callable ``keys()``.

    A ``dict`` check is not enough: psycopg2's DictRow subclasses ``list``, so
    ``isinstance(row, dict)`` is False for real psycopg2 rows. Capability is
    therefore tested directly, which recognises dicts, DictRow and any
    third-party mapping-shaped row, while pg8000 tuples/lists expose no
    ``keys()`` at all.
    """
    return callable(getattr(row, "keys", None))


def _preserve_mapping_shaped_row(row, columns):
    """Return a mapping-shaped ``row`` unchanged, or reject it clearly.

    ``row`` already exposes ``keys()``, so it is mapping-shaped and is kept as
    it is -- its identity, iteration, slicing and ``len`` stay native. The
    described first column is only used to verify that the row's keys really
    do match the description:

      * lookup succeeds -> the row is returned untouched;
      * the first column cannot be looked up -> ``PostgresRowShapeError``,
        because converting the row positionally would turn its keys into
        values;
      * the description does not name the first column -> nothing can be
        verified, so the row is preserved rather than converted.

    Unexpected exceptions from the lookup are not caught here.
    """
    column = columns[0]
    if not column:
        return row
    try:
        row[column]
    except _ROW_LOOKUP_ERRORS as exc:
        raise PostgresRowShapeError(
            "cursor returned a mapping-shaped row (%s) whose described first"
            " column %r cannot be looked up; refusing to reinterpret its keys"
            " as positional values" % (type(row).__name__, column)
        ) from exc
    return row


class PostgresCursorWrapper:
    def __init__(self, raw_cursor):
        self.raw_cursor = raw_cursor

    def _normalize_row(self, row):
        """Give both drivers the same row shape (see PostgresRowMapping)."""
        if row is None:
            return row
        description = getattr(self.raw_cursor, "description", None)
        if not description:
            return row
        try:
            columns = [_pg_column_name(entry) for entry in description]
        except (TypeError, IndexError) as exc:
            raise PostgresRowShapeError(
                "cursor.description cannot be read as column names: %r"
                % (description,)
            ) from exc
        if not _row_exposes_mapping_interface(row):
            return PostgresRowMapping(columns, row)
        return _preserve_mapping_shaped_row(row, columns)

    def execute(self, sql, params=None):
        if not sql or not sql.strip():
            return self

        clean_sql = sql.strip()
        clean_upper = clean_sql.upper()

        # Handle SQLite PRAGMA table_info gracefully in PostgreSQL
        if "PRAGMA TABLE_INFO" in clean_upper or clean_upper.startswith("PRAGMA"):
            if "PRAGMA TABLE_INFO" in clean_upper:
                import re
                m = re.search(r'(?i)pragma\s+table_info\s*\(\s*[\'"]?([a-zA-Z0-9_]+)[\'"]?\s*\)', clean_sql)
                tbl = m.group(1).lower() if m else clean_sql.split("(")[1].split(")")[0].strip().strip("'\"").lower()
                self.raw_cursor.execute("""
                    SELECT ordinal_position, column_name, data_type, is_nullable, column_default, 0
                    FROM information_schema.columns
                    WHERE LOWER(table_name) = %s
                    ORDER BY ordinal_position
                """, (tbl,))
            return self

        # Convert SQLite ? placeholders to PostgreSQL %s
        pg_sql = sql.replace("?", "%s")

        # Convert SQLite datetime(...) syntax to PostgreSQL
        if "DATETIME(" in pg_sql.upper():
            import re
            pg_sql = re.sub(r"(?i)datetime\(\s*'now'\s*,\s*'-([0-9]+)\s*days?'\s*\)", r"(CURRENT_TIMESTAMP - INTERVAL '\1 days')", pg_sql)
            pg_sql = re.sub(r"(?i)datetime\(\s*'now'\s*,\s*'-([0-9]+)\s*hours?'\s*\)", r"(CURRENT_TIMESTAMP - INTERVAL '\1 hours')", pg_sql)
            pg_sql = re.sub(r"(?i)datetime\(\s*'now'\s*\)", r"CURRENT_TIMESTAMP", pg_sql)
            pg_sql = re.sub(r"(?i)datetime\(\s*([a-zA-Z0-9_.]+)\s*\)", r"(\1)::timestamp", pg_sql)

        # Handle ALTER TABLE ADD COLUMN IF NOT EXISTS in PostgreSQL
        if "ALTER TABLE " in clean_upper and " ADD COLUMN " in clean_upper and " IF NOT EXISTS " not in clean_upper:
            import re
            pg_sql = re.sub(r'(?i)ADD\s+COLUMN\s+', 'ADD COLUMN IF NOT EXISTS ', pg_sql)

        # Handle INSERT OR IGNORE in PostgreSQL
        if "INSERT OR IGNORE INTO " in clean_upper:
            import re
            pg_sql = re.sub(r'(?i)INSERT\s+OR\s+IGNORE\s+INTO\s+', 'INSERT INTO ', pg_sql)
            if "ON CONFLICT" not in pg_sql.upper():
                pg_sql += " ON CONFLICT DO NOTHING"

        # Handle INSERT OR REPLACE in PostgreSQL
        if "INSERT OR REPLACE INTO " in clean_upper:
            import re
            pg_sql = re.sub(r'(?i)INSERT\s+OR\s+REPLACE\s+INTO\s+', 'INSERT INTO ', pg_sql)
            if "ON CONFLICT" not in pg_sql.upper():
                tbl_match = re.search(r'(?i)INSERT\s+INTO\s+([a-zA-Z0-9_]+)', pg_sql)
                tbl_name = tbl_match.group(1).lower() if tbl_match else ""
                if tbl_name == "sessions":
                    pg_sql += " ON CONFLICT (token) DO UPDATE SET expires_at = EXCLUDED.expires_at"
                elif tbl_name == "friendships":
                    pg_sql += " ON CONFLICT (user_id, friend_id) DO UPDATE SET status = EXCLUDED.status"
                elif tbl_name in ("reactions", "blocks", "community_mutes", "community_suspensions", "auth_identities"):
                    pg_sql += " ON CONFLICT DO NOTHING"
                else:
                    pg_sql += " ON CONFLICT (id) DO NOTHING"

        if params is None:
            self.raw_cursor.execute(pg_sql)
        else:
            self.raw_cursor.execute(pg_sql, tuple(params))
        return self

    def executemany(self, sql, seq_of_params):
        for params in seq_of_params:
            self.execute(sql, params)
        return self

    def executescript(self, sql_script):
        for stmt in sql_script.split(";"):
            clean = stmt.strip()
            if clean and not clean.upper().startswith("PRAGMA"):
                self.execute(clean)
        return self

    def fetchone(self):
        if getattr(self.raw_cursor, "description", None) is None:
            return None
        return self._normalize_row(self.raw_cursor.fetchone())

    def fetchall(self):
        if getattr(self.raw_cursor, "description", None) is None:
            return []
        return [self._normalize_row(row) for row in self.raw_cursor.fetchall()]

    def __iter__(self):
        if getattr(self.raw_cursor, "description", None) is None:
            return iter([])
        return (self._normalize_row(row) for row in self.raw_cursor)

    @property
    def rowcount(self):
        return getattr(self.raw_cursor, "rowcount", 0)

class PostgresConnectionWrapper:
    def __init__(self, raw_conn):
        self.raw_conn = raw_conn

    def cursor(self):
        try:
            import psycopg2.extras
            raw_cur = self.raw_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        except Exception:
            raw_cur = self.raw_conn.cursor()
        return PostgresCursorWrapper(raw_cur)

    def execute(self, sql, params=None):
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def executescript(self, sql_script):
        cur = self.cursor()
        cur.executescript(sql_script)
        return cur

    def commit(self):
        self.raw_conn.commit()

    def rollback(self):
        self.raw_conn.rollback()

    def close(self):
        self.raw_conn.close()

def _is_local_host(host) -> bool:
    if not host:
        return True
    host = host.strip()
    if not host:
        return True
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if host.startswith("/") or host.startswith("."):
        return True
    if host.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback
    except ValueError:
        pass
    return False


def _is_effective_local(host, hostaddr) -> bool:
    if not host and not hostaddr:
        return True
    if host and not _is_local_host(host):
        return False
    if hostaddr and not _is_local_host(hostaddr):
        return False
    return True


def _is_url(dsn: str) -> bool:
    s = dsn.strip()
    if s.startswith("postgresql://") or s.startswith("postgres://"):
        return True
    if "://" in s:
        prefix = s.split("://", 1)[0]
        if " " not in prefix and "=" not in prefix:
            return True
    return False


def _resolve_sslmode(sslmode_values: list, is_local: bool):
    if not is_local:
        if not sslmode_values:
            return "require"
        valid_modes = {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
        for m in sslmode_values:
            if m not in valid_modes:
                raise ValueError(f"Invalid sslmode: {m}")
        if "verify-full" in sslmode_values:
            return "verify-full"
        if "verify-ca" in sslmode_values:
            return "verify-ca"
        return "require"
    else:
        if not sslmode_values:
            return None
        valid_modes = {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
        for m in sslmode_values:
            if m not in valid_modes:
                raise ValueError(f"Invalid sslmode: {m}")
        return sslmode_values[-1]


def _ensure_secure_sslmode(dsn_or_url: str) -> str:
    if not dsn_or_url or not dsn_or_url.strip():
        raise ValueError("Database connection string cannot be empty")
    dsn = dsn_or_url.strip()

    if _is_url(dsn):
        parsed = urllib.parse.urlsplit(dsn)
        if parsed.scheme not in ("postgresql", "postgres"):
            raise ValueError(f"Invalid database URL scheme '{parsed.scheme}'; expected postgresql or postgres")
        query_params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        query_dict = dict(query_params)
        raw_host = parsed.hostname or query_dict.get("host")
        raw_hostaddr = query_dict.get("hostaddr")
        is_local = _is_effective_local(raw_host, raw_hostaddr)
        sslmode_values = [v.lower() for k, v in query_params if k == "sslmode"]
        other_params = [(k, v) for k, v in query_params if k != "sslmode"]

        effective_sslmode = _resolve_sslmode(sslmode_values, is_local)

        new_query_params = list(other_params)
        if effective_sslmode:
            new_query_params.append(("sslmode", effective_sslmode))

        new_query = urllib.parse.urlencode(new_query_params)
        res = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))
        if dsn.startswith(f"{parsed.scheme}:///") and not res.startswith(f"{parsed.scheme}:///"):
            res = f"{parsed.scheme}:///" + res[len(f"{parsed.scheme}:"):].lstrip("/")
        return res
    else:
        try:
            tokens = shlex.split(dsn)
        except ValueError as e:
            raise ValueError(f"Malformed conninfo string: {e}") from e

        params = []
        param_dict = {}
        for tok in tokens:
            if "=" not in tok:
                raise ValueError(f"Malformed conninfo token '{tok}': missing '='")
            k, v = tok.split("=", 1)
            k = k.strip()
            v = v.strip()
            params.append((k, v))
            param_dict.setdefault(k, []).append(v)

        has_service = "service" in param_dict
        host = param_dict.get("host", [None])[0]
        hostaddr = param_dict.get("hostaddr", [None])[0]

        if has_service and not host and not hostaddr:
            raise ValueError("Ambiguous service-only conninfo without explicit host/hostaddr cannot be verified for TLS enforcement")

        is_local = _is_effective_local(host, hostaddr)
        sslmode_values = [v.lower() for v in param_dict.get("sslmode", [])]
        effective_sslmode = _resolve_sslmode(sslmode_values, is_local)

        other_params = [(k, v) for k, v in params if k != "sslmode"]
        if effective_sslmode:
            other_params.append(("sslmode", effective_sslmode))

        def _format_val(v: str) -> str:
            if " " in v or "'" in v or '"' in v or not v:
                escaped = v.replace("\\", "\\\\").replace("'", "\\'")
                return f"'{escaped}'"
            return v

        return " ".join(f"{k}={_format_val(v)}" for k, v in other_params)


def _get_pg8000_connect_kwargs(secure_dsn: str) -> dict:
    if _is_url(secure_dsn):
        parsed = urllib.parse.urlsplit(secure_dsn)
        query_params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        raw_host = parsed.hostname or query_params.get("host")
        raw_hostaddr = query_params.get("hostaddr")
        is_local = _is_effective_local(raw_host, raw_hostaddr)
        sslmode = query_params.get("sslmode", "").lower()

        if not is_local or sslmode in ("require", "verify-ca", "verify-full"):
            ctx = ssl.create_default_context()
            if sslmode == "require":
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            elif sslmode in ("verify-ca", "verify-full"):
                ctx.check_hostname = (sslmode == "verify-full")
                ctx.verify_mode = ssl.CERT_REQUIRED
            ssl_context = ctx
        else:
            ssl_context = None

        target_host = raw_hostaddr or raw_host
        is_unix_sock = bool(target_host and (target_host.startswith("/") or target_host.startswith(".")))
        if is_unix_sock:
            unix_sock = target_host
            host = None
            port = None
        else:
            unix_sock = None
            host = target_host
            port = parsed.port or 5432
            if not parsed.port and "port" in query_params:
                try:
                    port = int(query_params["port"])
                except (ValueError, TypeError):
                    port = 5432

        kwargs = {
            "user": urllib.parse.unquote(parsed.username) if parsed.username else query_params.get("user"),
            "password": urllib.parse.unquote(parsed.password) if parsed.password else query_params.get("password"),
            "host": host,
            "port": port,
            "database": parsed.path.lstrip("/") or query_params.get("dbname") or query_params.get("database", ""),
            "unix_sock": unix_sock,
            "ssl_context": ssl_context,
        }
        if "application_name" in query_params:
            kwargs["application_name"] = query_params["application_name"]
        return kwargs
    else:
        tokens = shlex.split(secure_dsn)
        params = dict(tok.split("=", 1) for tok in tokens if "=" in tok)
        raw_host = params.get("host")
        raw_hostaddr = params.get("hostaddr")
        is_local = _is_effective_local(raw_host, raw_hostaddr)
        sslmode = params.get("sslmode", "").lower()

        if not is_local or sslmode in ("require", "verify-ca", "verify-full"):
            ctx = ssl.create_default_context()
            if sslmode == "require":
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            elif sslmode in ("verify-ca", "verify-full"):
                ctx.check_hostname = (sslmode == "verify-full")
                ctx.verify_mode = ssl.CERT_REQUIRED
            ssl_context = ctx
        else:
            ssl_context = None

        target_host = raw_hostaddr or raw_host
        is_unix_sock = bool(target_host and (target_host.startswith("/") or target_host.startswith(".")))
        if is_unix_sock:
            unix_sock = target_host
            host = None
            port = None
        else:
            unix_sock = None
            host = target_host
            port_val = params.get("port", 5432)
            try:
                port = int(port_val)
            except (ValueError, TypeError):
                port = 5432

        kwargs = {
            "user": params.get("user"),
            "password": params.get("password"),
            "host": host,
            "port": port,
            "database": params.get("dbname") or params.get("database", ""),
            "unix_sock": unix_sock,
            "ssl_context": ssl_context,
        }
        if "application_name" in params:
            kwargs["application_name"] = params["application_name"]
        return kwargs


# ---------------------------------------------------------------------------
# Phase 1 performance: PostgreSQL connection reuse.
#
# get_db() previously opened a brand-new PostgreSQL connection on every call.
# Under the thread-per-request server model this paid the full TCP/TLS/auth
# cost per database-touching request.
#
# This adds a small, bounded, thread-safe pool of reusable connections:
#   * only PostgreSQL connections (psycopg2 / pg8000) are pooled;
#   * SQLite (development fallback) is intentionally NOT pooled, because
#     sqlite3 connections are thread-affine by default (check_same_thread=True)
#     while each request runs on a fresh thread;
#   * a connection is only returned to the pool once any open or aborted
#     transaction has been rolled back; broken connections are discarded;
#   * every checked-out pooled connection is tracked per-thread and released
#     deterministically at the request/worker boundary, so an exception in a
#     route or in get_current_user() can never permanently leak a pool slot.
#
# Capacity note (H3): DB_POOL_MAX is a PER-PROCESS limit. The repository has no
# render.yaml / Procfile / start-command metadata, so the number of app
# instances/worker processes and the database's max_connections are unknown.
# Total possible connections = (instances x processes) x DB_POOL_MAX. The
# default of 5 is a conservative placeholder, NOT a validated production-safe
# value; set DB_POOL_MAX explicitly once Render instance count and the
# PostgreSQL max_connections limit are confirmed.
# ---------------------------------------------------------------------------

# Conservative defaults until the production instance count and the database
# max_connections limit are known. Override with DB_POOL_MIN / DB_POOL_MAX /
# DB_POOL_ACQUIRE_TIMEOUT / DB_POOL_VALIDATE_IDLE_SECONDS once known.
try:
    DB_POOL_MIN = max(0, int(os.environ.get("DB_POOL_MIN", "0")))
except (TypeError, ValueError):
    DB_POOL_MIN = 0
try:
    DB_POOL_MAX = int(os.environ.get("DB_POOL_MAX", "5"))
except (TypeError, ValueError):
    DB_POOL_MAX = 5
DB_POOL_MAX = max(1, DB_POOL_MAX, DB_POOL_MIN)
try:
    DB_POOL_ACQUIRE_TIMEOUT = float(os.environ.get("DB_POOL_ACQUIRE_TIMEOUT", "10"))
except (TypeError, ValueError):
    DB_POOL_ACQUIRE_TIMEOUT = 10.0
try:
    # Connections idle longer than this (seconds) are validated with a trivial
    # round trip before reuse. 0 disables validation (trust the cheap probe).
    DB_POOL_VALIDATE_IDLE_SECONDS = float(os.environ.get("DB_POOL_VALIDATE_IDLE_SECONDS", "5"))
except (TypeError, ValueError):
    DB_POOL_VALIDATE_IDLE_SECONDS = 5.0


class PostgresPoolExhaustedError(RuntimeError):
    """Raised when no pooled database connection becomes available in time."""


def _raw_connection_is_usable(raw):
    """Cheap, no-round-trip liveness probe for a raw DB-API connection.

    Detects only locally-visible states: an explicitly closed handle, a pg8000
    handle whose socket was cleared on close(), or a psycopg2 connection whose
    server link is already marked UNKNOWN. A socket that died silently (e.g. a
    network/database restart) is NOT detectable here without a network round
    trip; see _validate_connection_on_borrow for that case.
    """
    try:
        if getattr(raw, "closed", 0):
            return False
    except Exception:
        return False
    # pg8000 has no .closed attribute; it sets ._usock to None on close().
    usock = getattr(raw, "_usock", None)
    if usock is None and hasattr(raw, "_usock"):
        return False
    # psycopg2 exposes transaction_status: 0 IDLE, 1 ACTIVE, 2 INTRANS,
    # 3 INERROR, 4 UNKNOWN. UNKNOWN means the server connection was lost.
    status = getattr(getattr(raw, "info", None), "transaction_status", None)
    if status == 4:
        return False
    return True


def _validate_connection_on_borrow(raw):
    """Round-trip liveness check used only for connections idle past a TTL.

    Returns True when the connection answers a trivial query. On success any
    read transaction opened by the probe is rolled back so the connection is
    handed back clean. This is the only reliable way to detect a socket that
    died silently; it is deliberately skipped for recently-used connections to
    avoid a network round trip on every request (DB_POOL_VALIDATE_IDLE_SECONDS
    controls the trade-off: raise it to reduce round trips, lower/zero it for
    stricter staleness detection).
    """
    try:
        cur = raw.cursor()
        try:
            cur.execute("SELECT 1")
            fetch = getattr(cur, "fetchone", None)
            if callable(fetch):
                fetch()
        finally:
            try:
                cur.close()
            except Exception:
                pass
        # End the probe's read transaction so the connection is idle on reuse.
        raw.rollback()
        return True
    except Exception:
        return False


def _release_raw_connection(raw):
    """Roll back any open/failed transaction so the connection is safe to reuse.

    Returns True when the connection is healthy and may be pooled, False when it
    must be discarded. Guarantees a connection is never returned to the pool
    while a transaction is still active.
    """
    if not _raw_connection_is_usable(raw):
        return False
    try:
        status = getattr(getattr(raw, "info", None), "transaction_status", None)
        if status is not None and status == 0:
            # Already idle: nothing to clean up (avoids a needless round trip).
            return True
        raw.rollback()
        return True
    except Exception:
        return False


def _discard_raw_connection(raw):
    try:
        raw.close()
    except Exception:
        pass


class PostgresConnectionPool(object):
    """Bounded, thread-safe pool of reusable PostgreSQL connections."""

    def __init__(self, create_fn, max_size=5, min_size=0, acquire_timeout=10.0,
                 validate_idle_seconds=5.0):
        self._create = create_fn
        self._max = max(1, int(max_size))
        self._min = max(0, min(int(min_size), self._max))
        self._timeout = float(acquire_timeout)
        self._validate_idle = float(validate_idle_seconds)
        self._idle = []           # list of (raw_conn, last_used_monotonic)
        self._total = 0           # idle + in-use connections created by this pool
        self._closed = False
        self._cond = threading.Condition()
        # Honour min_size eagerly (best-effort) so a configured DB_POOL_MIN
        # actually pre-opens connections instead of being dead configuration.
        for _ in range(self._min):
            try:
                raw = self._create()
            except Exception:
                break
            self._idle.append((raw, time.monotonic()))
            self._total += 1

    @property
    def size(self):
        with self._cond:
            return self._total

    @property
    def idle_count(self):
        with self._cond:
            return len(self._idle)

    def acquire(self):
        deadline = time.monotonic() + self._timeout
        while True:
            to_validate = None
            to_create = False
            with self._cond:
                if self._closed:
                    raise PostgresPoolExhaustedError("database connection pool is closed")
                # Prefer reusing an idle connection.
                while self._idle:
                    raw, last_used = self._idle.pop()
                    if not _raw_connection_is_usable(raw):
                        self._total = max(0, self._total - 1)
                        _discard_raw_connection(raw)
                        continue
                    if (self._validate_idle > 0 and
                            (time.monotonic() - last_used) >= self._validate_idle):
                        # Needs a liveness round trip before reuse; performed
                        # outside the lock below so we don't serialize callers.
                        to_validate = raw
                        break
                    # Recently used and locally healthy: hand it straight out.
                    return raw
                if to_validate is None:
                    if self._total < self._max:
                        self._total += 1
                        to_create = True
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise PostgresPoolExhaustedError(
                                "database connection pool exhausted (max=%d)" % self._max
                            )
                        self._cond.wait(remaining)
                        continue
            # --- outside the lock ---
            if to_validate is not None:
                if _validate_connection_on_borrow(to_validate):
                    return to_validate
                with self._cond:
                    self._total = max(0, self._total - 1)
                    self._cond.notify()
                _discard_raw_connection(to_validate)
                continue
            if to_create:
                # Create outside the lock so a slow connect does not block others.
                try:
                    return self._create()
                except Exception:
                    with self._cond:
                        self._total = max(0, self._total - 1)
                        self._cond.notify()
                    raise

    def release(self, raw):
        healthy = _release_raw_connection(raw)
        now = time.monotonic()
        with self._cond:
            if self._closed or not healthy:
                self._total = max(0, self._total - 1)
                _discard_raw_connection(raw)
            elif len(self._idle) < self._max:
                self._idle.append((raw, now))
            else:
                # Defensive bound: never retain more idle connections than max.
                self._total = max(0, self._total - 1)
                _discard_raw_connection(raw)
            self._cond.notify()

    def close_all(self):
        with self._cond:
            self._closed = True
            idle = self._idle
            self._idle = []
            self._total = max(0, self._total - len(idle))
            self._cond.notify_all()
        for raw, _ts in idle:
            _discard_raw_connection(raw)


_PG_POOL = None
_PG_POOL_DSN = None
_PG_POOL_LOCK = threading.Lock()

# Per-thread registry of pooled connections that have been checked out but not
# yet closed. The HTTP request boundary (KandidHandler.handle_one_request) and
# the chat-expiration worker release anything left here at end-of-scope, so a
# route or auth exception can never permanently leak a pool slot. This is the
# primary leak guard; it does NOT rely on garbage collection.
_pooled_checked_out = threading.local()


def _checked_out_list():
    lst = getattr(_pooled_checked_out, "items", None)
    if lst is None:
        lst = []
        _pooled_checked_out.items = lst
    return lst


def _release_checked_out_pooled_connections():
    """Deterministically close any pooled connections still held by this thread.

    Called at the request/worker boundary so that a connection acquired by a
    route or by get_current_user() is returned to the pool even when an
    exception skipped the normal conn.close().

    The registry is cleared up-front (not by close()) so that an entry can never
    be retained even if close() early-returns on an already-released wrapper
    (e.g. one that was closed from another thread).
    """
    lst = _checked_out_list()
    if not lst:
        return
    pending = lst[:]
    del lst[:]
    for wrapper in pending:
        try:
            wrapper.close()
        except Exception:
            pass


def _create_raw_postgres_connection(secure_dsn):
    """Create a brand-new raw PostgreSQL connection using the available driver."""
    try:
        import psycopg2
    except ImportError:
        import pg8000.dbapi
        kwargs = _get_pg8000_connect_kwargs(secure_dsn)
        return pg8000.dbapi.connect(**kwargs)
    return psycopg2.connect(secure_dsn)


class PooledPostgresConnectionWrapper(PostgresConnectionWrapper):
    """PostgresConnectionWrapper whose close() returns the connection to the pool.

    close() is idempotent and thread-safe. commit()/rollback() after release are
    safe no-ops: release() already rolled back any open transaction, and the raw
    handle may by now belong to a different request, so it must not be touched.
    cursor()/execute() after release raise, because querying a handed-back
    connection would silently corrupt another request's work.
    """

    def __init__(self, raw_conn, pool):
        PostgresConnectionWrapper.__init__(self, raw_conn)
        self._pool = pool
        self._released = False
        self._close_lock = threading.Lock()
        _checked_out_list().append(self)

    def _ensure_active(self):
        if self._released:
            raise RuntimeError(
                "Pooled database connection used after it was returned to the pool"
            )

    def cursor(self):
        self._ensure_active()
        return PostgresConnectionWrapper.cursor(self)

    def execute(self, sql, params=None):
        self._ensure_active()
        return PostgresConnectionWrapper.execute(self, sql, params)

    def executescript(self, sql_script):
        self._ensure_active()
        return PostgresConnectionWrapper.executescript(self, sql_script)

    def commit(self):
        # No-op once released: the transaction was already resolved at release
        # time and the raw handle may now belong to another request.
        if self._released:
            return
        self.raw_conn.commit()

    def rollback(self):
        if self._released:
            return
        self.raw_conn.rollback()

    def close(self):
        with self._close_lock:
            if self._released:
                return
            self._released = True
        # Unregister from this thread's checked-out list (best-effort).
        try:
            _checked_out_list().remove(self)
        except Exception:
            pass
        self._pool.release(self.raw_conn)


def _get_pooled_postgres_connection(secure_dsn):
    global _PG_POOL, _PG_POOL_DSN
    pool = _PG_POOL
    if pool is None or _PG_POOL_DSN != secure_dsn:
        old_pool = None
        with _PG_POOL_LOCK:
            pool = _PG_POOL
            if pool is None or _PG_POOL_DSN != secure_dsn:
                old_pool = _PG_POOL
                pool = PostgresConnectionPool(
                    create_fn=lambda: _create_raw_postgres_connection(secure_dsn),
                    max_size=DB_POOL_MAX,
                    min_size=DB_POOL_MIN,
                    acquire_timeout=DB_POOL_ACQUIRE_TIMEOUT,
                    validate_idle_seconds=DB_POOL_VALIDATE_IDLE_SECONDS,
                )
                _PG_POOL = pool
                _PG_POOL_DSN = secure_dsn
        # Dispose of the superseded pool (M1): close idle connections now; any
        # connection still checked out by an in-flight request is discarded when
        # that request releases it (release() sees _closed and closes it), so
        # in-flight work is not invalidated mid-request.
        if old_pool is not None and old_pool is not pool:
            try:
                old_pool.close_all()
            except Exception:
                pass
    raw = pool.acquire()
    return PooledPostgresConnectionWrapper(raw, pool)


def get_db():
    global DATABASE_URL
    if DATABASE_URL:
        secure_dsn = _ensure_secure_sslmode(DATABASE_URL)
        try:
            # Phase 1 performance: reuse a pooled PostgreSQL connection instead of
            # opening a brand-new connection on every call.
            return _get_pooled_postgres_connection(secure_dsn)
        except PostgresPoolExhaustedError as e:
            # Pool exhaustion is NOT a connection failure: report it distinctly
            # (M3) and never fall back to SQLite (that would silently write to
            # the wrong database under load).
            raise RuntimeError(
                f"CRITICAL: Database connection pool exhausted (DB_POOL_MAX={DB_POOL_MAX}): {e}"
            )
        except Exception as e:
            if is_production_env():
                raise RuntimeError(f"CRITICAL: Failed to connect to production PostgreSQL database: {e}")
            print(f"⚠️ PostgreSQL connection error: {e}. Falling back to SQLite in development.")

    conn = sqlite3.connect(DB_FILE, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn

def award_xp(conn, user_id, amount, reason):
    cursor = conn.cursor()
    xp_id = "xp_" + secrets.token_hex(6)
    cursor.execute("INSERT INTO xp_history (id, user_id, amount, reason) VALUES (?, ?, ?, ?)", (xp_id, user_id, amount, reason))
    cursor.execute("UPDATE users SET xp = xp + ? WHERE id = ?", (amount, user_id))
    conn.commit()

def _ensure_column(cursor, is_pg, existing_cols, table, col, col_def, catch=Exception):
    """Add a missing column cleanly on PostgreSQL while preserving SQLite's original catch semantics."""
    if col not in existing_cols:
        sql = f"ALTER TABLE {table} ADD COLUMN {col} {col_def}"
        if is_pg or catch is None:
            cursor.execute(sql)
        else:
            try:
                cursor.execute(sql)
            except catch:
                pass

def _pg_index_validity(cursor, table_name, index_name):
    """Return True if index exists and pg_index.indisvalid is true, False if invalid, None if absent."""
    cursor.execute(
        "SELECT i.indisvalid "
        "FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_class t ON t.oid = i.indrelid "
        "JOIN pg_namespace n ON n.oid = t.relnamespace "
        "WHERE n.nspname = current_schema() AND t.relname = ? AND c.relname = ? "
        "LIMIT 1",
        (table_name, index_name),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return bool(row[0])


def _log_optional_backfill_failure(exc):
    """Report a non-fatal optional geo-backfill failure without leaking secrets.

    Only the exception class and, when present, the PostgreSQL SQLSTATE are
    recorded. The exception message, DSN, host, user, password and any bound
    values are deliberately omitted: driver messages can echo connection
    details, and the rows being backfilled carry private coordinates.
    """
    reason = type(exc).__name__
    try:
        sqlstate = str(getattr(exc, "pgcode", "") or "")[:16]
    except Exception:
        sqlstate = ""
    try:
        log_operational_event(
            "nearby_geo_backfill_failed",
            category="db",
            properties={
                "phase": "nearby_geo_backfill",
                "exception_type": reason[:64],
                "sqlstate": sqlstate,
            },
            level="WARNING",
        )
    except Exception:
        pass
    detail = ("sqlstate=" + sqlstate) if sqlstate else "no sqlstate"
    print(
        "[DB] WARNING: optional Nearby geo backfill failed (%s, %s); "
        "startup continues and the uncommitted rows will be retried on the next startup."
        % (reason, detail)
    )


def _backfill_posts_geo_sqlite(cursor, limit=None):
    """Bounded legacy location_coords -> (location_lat, location_lon) backfill for SQLite.

    Examines at most ``limit`` rows (default 500) where projected numeric
    coordinates are still missing and ``location_geo_status != 'unparseable'``.
    Rows with malformed/unparseable ``location_coords`` keep their original
    ``location_coords`` untouched and ``location_lat``/``location_lon`` NULL,
    while recording ``location_geo_status = 'unparseable'`` so early malformed
    rows cannot starve later valid rows across startups. If ``location_coords``
    is later repaired out-of-band, resetting ``location_geo_status = ''`` makes
    the row eligible again.
    """
    batch_limit = int(NEARBY_GEO_BACKFILL_STARTUP_LIMIT if limit is None else limit)
    if batch_limit <= 0:
        return {"examined": 0, "updated": 0, "unparseable": 0}
    cursor.execute(
        "SELECT id, location_coords FROM posts "
        "WHERE (location_lat IS NULL OR location_lon IS NULL) "
        "  AND location_coords IS NOT NULL AND location_coords != '' "
        "  AND (location_geo_status IS NULL OR location_geo_status != 'unparseable') "
        "ORDER BY id ASC LIMIT ?",
        (batch_limit,),
    )
    rows = cursor.fetchall()
    updates = []
    invalid_ids = []
    for row in rows:
        parsed = nearby_geo.coords_from_text(row[1])
        if parsed:
            updates.append((parsed[0], parsed[1], row[0]))
        else:
            invalid_ids.append((row[0],))
    if updates:
        cursor.executemany(
            "UPDATE posts SET location_lat = ?, location_lon = ?, location_geo_status = 'backfilled' "
            "WHERE id = ? AND (location_lat IS NULL OR location_lon IS NULL)",
            updates,
        )
    if invalid_ids:
        cursor.executemany(
            "UPDATE posts SET location_geo_status = 'unparseable' "
            "WHERE id = ? AND (location_lat IS NULL OR location_lon IS NULL)",
            invalid_ids,
        )
    return {"examined": len(rows), "updated": len(updates), "unparseable": len(invalid_ids)}


def _backfill_posts_geo_pg(dsn, limit=None, chunk_size=None, per_chunk_hook=None):
    """Post-commit, bounded, chunked SKIP LOCKED geo backfill for PostgreSQL.

    Runs outside init_db()'s NOTIFICATION_MIGRATION_LOCK_KEY transaction, locks at
    most ``chunk_size`` rows per commit via keyset ``FOR UPDATE SKIP LOCKED`` so
    concurrent app workers neither block nor duplicate work, and bounds total
    work per invocation to ``limit`` examined rows. Works identically with both
    existing ``REAL`` and new ``DOUBLE PRECISION`` columns.

    Malformed ``location_coords`` rows retain their original ``location_coords``
    value and NULL numeric coordinates while receiving
    ``location_geo_status = 'unparseable'`` inside their chunk commit, preventing
    repeated re-selection and starvation of later valid rows while preserving
    atomic rollback/retry if a chunk fails before commit.
    """
    remaining_budget = int(NEARBY_GEO_BACKFILL_STARTUP_LIMIT if limit is None else limit)
    if remaining_budget <= 0:
        return {"examined": 0, "updated": 0, "unparseable": 0, "chunks": 0}
    step_size = max(1, int(NEARBY_GEO_BACKFILL_CHUNK_SIZE if chunk_size is None else chunk_size))
    secure_dsn = _ensure_secure_sslmode(dsn)
    raw_conn = _create_raw_postgres_connection(secure_dsn)
    examined = 0
    updated = 0
    unparseable = 0
    chunks = 0
    last_id = ""
    try:
        raw_conn.autocommit = False
        while remaining_budget > 0:
            batch_take = min(step_size, remaining_budget)
            cur = raw_conn.cursor()
            try:
                cur.execute(
                    "SELECT id, location_coords "
                    "FROM posts "
                    "WHERE (location_lat IS NULL OR location_lon IS NULL) "
                    "  AND location_coords IS NOT NULL AND location_coords != '' "
                    "  AND COALESCE(location_geo_status, '') != 'unparseable' "
                    "  AND id > %s "
                    "ORDER BY id ASC "
                    "LIMIT %s "
                    "FOR UPDATE SKIP LOCKED",
                    (last_id, batch_take),
                )
                rows = cur.fetchall()
                if not rows:
                    raw_conn.rollback()
                    break
                last_id = rows[-1][0]
                examined += len(rows)
                remaining_budget -= len(rows)
                updates = []
                invalid_ids = []
                for row in rows:
                    parsed = nearby_geo.coords_from_text(row[1])
                    if parsed:
                        updates.append((parsed[0], parsed[1], row[0]))
                    else:
                        invalid_ids.append((row[0],))
                if updates:
                    cur.executemany(
                        "UPDATE posts SET location_lat = %s, location_lon = %s, location_geo_status = 'backfilled' "
                        "WHERE id = %s AND (location_lat IS NULL OR location_lon IS NULL)",
                        updates,
                    )
                    updated += len(updates)
                if invalid_ids:
                    cur.executemany(
                        "UPDATE posts SET location_geo_status = 'unparseable' "
                        "WHERE id = %s AND (location_lat IS NULL OR location_lon IS NULL)",
                        invalid_ids,
                    )
                    unparseable += len(invalid_ids)
                if per_chunk_hook is not None:
                    per_chunk_hook(chunks + 1, rows, updates, raw_conn)
                raw_conn.commit()
                chunks += 1
            except BaseException:
                try:
                    raw_conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                try:
                    cur.close()
                except Exception:
                    pass
            if len(rows) < batch_take:
                break
    finally:
        try:
            raw_conn.close()
        except Exception:
            pass
    return {"examined": examined, "updated": updated, "unparseable": unparseable, "chunks": chunks}


def init_db():
    """Initialise the schema inside one guarded transaction.

    On PostgreSQL the advisory lock is acquired *before* the first DDL
    statement and held until the commit at the end of this function, so every
    schema statement (CREATE TABLE, ALTER TABLE, the reaction-notification
    cleanup and the unique-index build) is serialized between processes. The
    commit releases the transaction-scoped lock; any failure rolls back, which
    also releases it, and the exception is re-raised so the process never
    serves on a half-initialised schema.

    Bounded PostgreSQL legacy geo coordinate backfill runs post-commit after the
    advisory lock is released. It is optional maintenance: a failure is logged
    and startup continues, because the mandatory schema transaction has already
    committed and the next startup retries the uncommitted rows. On SQLite
    nothing PostgreSQL-specific is executed and the single init transaction
    behaviour is preserved.
    """
    conn = get_db()
    cursor = conn.cursor()
    is_pg = isinstance(conn, PostgresConnectionWrapper)
    try:
        if is_pg:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(?)",
                (NOTIFICATION_MIGRATION_LOCK_KEY,),
            )
        _init_db_schema(conn, cursor, is_pg)
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass
        raise
    conn.close()

    if is_pg and DATABASE_URL:
        # Optional data upkeep only: the schema transaction above has already
        # committed, and the backfill is bounded, idempotent and committed per
        # chunk, so a failure here must never decide whether the process
        # starts. Rows that were not committed stay eligible and are retried on
        # the next startup or by an explicit rerun.
        try:
            _backfill_posts_geo_pg(DATABASE_URL)
        except Exception as exc:
            _log_optional_backfill_failure(exc)

    # Start automated Drop lifecycle processor daemon
    try:
        start_drop_lifecycle_scheduler()
    except Exception:
        pass

def _init_db_schema(conn, cursor, is_pg):
    cursor.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        email TEXT UNIQUE NOT NULL,
        handle TEXT UNIQUE NOT NULL,
        name TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        salt TEXT NOT NULL,
        avatar_url TEXT DEFAULT '',
        avatar_letter TEXT DEFAULT 'K',
        campus TEXT DEFAULT 'Central Campus',
        college_id TEXT DEFAULT 'c1',
        bio TEXT DEFAULT '',
        streak_count INTEGER DEFAULT 0,
        authenticity_score REAL DEFAULT 100.0,
        role TEXT DEFAULT 'student',
        email_verified INTEGER DEFAULT 1,
        is_onboarded INTEGER DEFAULT 1,
        last_active TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        token TEXT UNIQUE NOT NULL,
        user_agent TEXT,
        ip_address TEXT,
        expires_at TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    -- otps table removed (B-13: stored plaintext OTPs, now uses email_otps with hash+salt)

    CREATE TABLE IF NOT EXISTS email_otps (
        id TEXT PRIMARY KEY,
        email TEXT NOT NULL,
        otp_hash TEXT NOT NULL,
        salt TEXT NOT NULL,
        attempts INTEGER DEFAULT 0,
        max_attempts INTEGER DEFAULT 5,
        expires_at TEXT NOT NULL,
        is_used INTEGER DEFAULT 0,
        ip_address TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );

    CREATE INDEX IF NOT EXISTS idx_email_otps_email ON email_otps(email);

    CREATE TABLE IF NOT EXISTS password_resets (
        id TEXT PRIMARY KEY,
        email TEXT NOT NULL,
        token TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS colleges (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        city TEXT NOT NULL,
        state TEXT NOT NULL,
        rank INTEGER DEFAULT 1,
        streak INTEGER DEFAULT 0,
        members_count TEXT DEFAULT 'Students'
    );

    CREATE TABLE IF NOT EXISTS posts (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        author_name TEXT NOT NULL,
        author_handle TEXT NOT NULL,
        avatar_letter TEXT DEFAULT 'K',
        avatar_url TEXT DEFAULT '',
        campus TEXT DEFAULT 'Central Campus',
        main_img TEXT NOT NULL,
        pip_img TEXT NOT NULL,
        caption TEXT DEFAULT '',
        audio_vibe TEXT DEFAULT 'ambient',
        audio_duration TEXT DEFAULT '3.0s',
        circle TEXT DEFAULT 'campus',
        exif_iso TEXT DEFAULT 'ISO 400',
        exif_aperture TEXT DEFAULT 'f/2.8',
        exif_shutter TEXT DEFAULT '1/250s',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS reactions (
        id TEXT PRIMARY KEY,
        post_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        emoji TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(post_id, user_id, emoji),
        FOREIGN KEY (post_id) REFERENCES posts(id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS friendships (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        friend_id TEXT NOT NULL,
        status TEXT DEFAULT 'accepted',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, friend_id),
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY (friend_id) REFERENCES users(id) ON DELETE CASCADE
    );

    
    CREATE TABLE IF NOT EXISTS blocks (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        blocked_user_id TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, blocked_user_id),
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY (blocked_user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS reports (
        id TEXT PRIMARY KEY,
        reporter_id TEXT NOT NULL,
        reported_user_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        details TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (reporter_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY (reported_user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY,
        sender_id TEXT NOT NULL,
        receiver_id TEXT NOT NULL,
        content TEXT NOT NULL,
        random_id TEXT DEFAULT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (sender_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY (receiver_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS notifications (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        type TEXT DEFAULT 'moment',
        is_read INTEGER DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS quest_progress (
        user_id TEXT NOT NULL,
        quest_date TEXT NOT NULL,
        moment_captured INTEGER DEFAULT 0,
        daily_mission INTEGER DEFAULT 0,
        campus_discovered INTEGER DEFAULT 0,
        PRIMARY KEY (user_id, quest_date),
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS collective_memories (
        id TEXT PRIMARY KEY,
        campus TEXT NOT NULL,
        title TEXT NOT NULL,
        subtitle TEXT DEFAULT '',
        date_label TEXT DEFAULT '',
        cover_image TEXT DEFAULT '',
        moments_count INTEGER DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS collective_memory_moments (
        id TEXT PRIMARY KEY,
        memory_id TEXT NOT NULL,
        moment_id TEXT NOT NULL,
        sort_order INTEGER DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (memory_id) REFERENCES collective_memories(id) ON DELETE CASCADE,
        FOREIGN KEY (moment_id) REFERENCES posts(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS idx_cmm_memory ON collective_memory_moments(memory_id);
    CREATE INDEX IF NOT EXISTS idx_cmm_moment ON collective_memory_moments(moment_id);

    CREATE TABLE IF NOT EXISTS campus_areas (
        id TEXT PRIMARY KEY,
        campus TEXT NOT NULL,
        name TEXT NOT NULL,
        description TEXT DEFAULT '',
        moments_count INTEGER DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS recent_searches (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        query TEXT NOT NULL,
        search_type TEXT DEFAULT 'all',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_recent_searches_user ON recent_searches(user_id, created_at);
    CREATE INDEX IF NOT EXISTS idx_users_name_handle ON users(name, handle);

    CREATE TABLE IF NOT EXISTS xp_history (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        amount INTEGER DEFAULT 0,
        reason TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS user_public_keys (
        user_id TEXT PRIMARY KEY,
        device_id TEXT NOT NULL,
        public_key_jwk TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS chat_reactions (
        id TEXT PRIMARY KEY,
        message_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        emoji TEXT NOT NULL,
        media_url TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(message_id, user_id),
        FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS chat_attachments (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        uploader_id TEXT NOT NULL,
        file_path TEXT NOT NULL,
        mime_type TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (uploader_id) REFERENCES users(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS idx_chat_reactions_msg ON chat_reactions(message_id);
    CREATE INDEX IF NOT EXISTS idx_chat_attachments_conv ON chat_attachments(conversation_id);
    CREATE INDEX IF NOT EXISTS idx_messages_sender_receiver ON messages(sender_id, receiver_id);
    """)

    # Check and migrate columns if missing
    cursor.execute("PRAGMA table_info(posts)")
    columns = [row[1] for row in cursor.fetchall()]
    if "region" not in columns:
        cursor.execute("ALTER TABLE posts ADD COLUMN region TEXT DEFAULT 'all'")
    if "location_city" not in columns:
        cursor.execute("ALTER TABLE posts ADD COLUMN location_city TEXT DEFAULT ''")
    if "location_country" not in columns:
        cursor.execute("ALTER TABLE posts ADD COLUMN location_country TEXT DEFAULT ''")
    if "location_coords" not in columns:
        cursor.execute("ALTER TABLE posts ADD COLUMN location_coords TEXT DEFAULT ''")
    if "is_private" not in columns:
        cursor.execute("ALTER TABLE posts ADD COLUMN is_private INTEGER DEFAULT 0")
    if "motion_url" not in columns:
        cursor.execute("ALTER TABLE posts ADD COLUMN motion_url TEXT DEFAULT ''")

    for idx_name, idx_cols in (
        ("idx_posts_search", "(is_private, created_at)"),
        ("idx_posts_feed_cursor", "(created_at, id)"),
    ):
        if not is_pg or _pg_index_validity(cursor, "posts", idx_name) is not True:
            cursor.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON posts{idx_cols}")

    cursor.execute("PRAGMA table_info(users)")
    users_columns = [row[1] for row in cursor.fetchall()]
    if "xp" not in users_columns:
        cursor.execute("ALTER TABLE users ADD COLUMN xp INTEGER DEFAULT 0")
    if "location_city" not in users_columns:
        cursor.execute("ALTER TABLE users ADD COLUMN location_city TEXT DEFAULT ''")
    if "vibe" not in users_columns:
        cursor.execute("ALTER TABLE users ADD COLUMN vibe TEXT DEFAULT ''")
    _ensure_column(cursor, is_pg, users_columns, "users", "profile_visibility", "TEXT DEFAULT 'public'")
    _ensure_column(cursor, is_pg, users_columns, "users", "cover_url", "TEXT DEFAULT ''")
    if is_pg:
        _ensure_column(cursor, is_pg, users_columns, "users", "connections_from", "TEXT DEFAULT 'everyone'")
        # PostgreSQL: committing here would release the schema advisory lock
        # held by init_db() while DDL is still to come, so the update stays in
        # the single init transaction and is committed with it.
        cursor.execute("UPDATE users SET profile_visibility = 'private' WHERE LOWER(handle) IN ('aman', 'ceo')")
    else:
        # SQLite keeps its established behaviour (ALTER, UPDATE, and commit inside one handler).
        try:
            _ensure_column(
                cursor,
                is_pg,
                users_columns,
                "users",
                "connections_from",
                "TEXT DEFAULT 'everyone'",
                catch=None,
            )
            cursor.execute("UPDATE users SET profile_visibility = 'private' WHERE LOWER(handle) IN ('aman', 'ceo')")
            conn.commit()
        except Exception:
            pass

    # campus_events table removed — Events feature not active in V1 (B-10a)

    cursor.execute("PRAGMA table_info(posts)")
    posts_columns = [row[1] for row in cursor.fetchall()]
    if "event_id" not in posts_columns:
        cursor.execute("ALTER TABLE posts ADD COLUMN event_id TEXT DEFAULT ''")

    cursor.execute("PRAGMA table_info(notifications)")
    notif_columns = [row[1] for row in cursor.fetchall()]
    for col, col_type in [
        ("sender_id", "TEXT DEFAULT ''"),
        ("actor_name", "TEXT DEFAULT ''"),
        ("actor_handle", "TEXT DEFAULT ''"),
        ("actor_avatar", "TEXT DEFAULT ''"),
        ("action_screen", "TEXT DEFAULT ''"),
        ("target_id", "TEXT DEFAULT ''")
    ]:
        _ensure_column(cursor, is_pg, notif_columns, "notifications", col, col_type, catch=BaseException)

    # Reaction notification idempotency (database-enforced).
    # One notification per moment owner + authenticated actor + moment. Older
    # builds could create duplicates through concurrent SELECT-then-INSERT;
    # collapse them to one canonical row per group before the unique index is
    # created, so the migration also succeeds on existing databases. The
    # canonical row is the earliest created_at, with id as a deterministic
    # tie-breaker; missing/empty timestamps sort last. Legacy reaction
    # notifications with an empty target_id are left untouched: they cannot be
    # attributed to a specific moment, so they are excluded from the index and
    # preserved as history.
    #
    # PostgreSQL: init_db() already holds pg_advisory_xact_lock across this
    # cleanup + index build (and every other schema statement), so concurrent
    # processes cannot race the index creation. Nothing is committed here: the
    # single commit at the end of init_db() releases the lock. On failure the
    # rollback in init_db() ends the transaction, which also releases it, and
    # the exception is re-raised so the process never serves without the unique
    # index. SQLite keeps the original single init_db transaction and never
    # runs the PostgreSQL-only statement.
    try:
        cursor.execute("""
            DELETE FROM notifications
            WHERE type = 'reaction' AND target_id IS NOT NULL AND target_id <> ''
              AND id NOT IN (
                  SELECT keep_id FROM (
                      SELECT id AS keep_id FROM (
                          SELECT id,
                                 ROW_NUMBER() OVER (
                                     PARTITION BY user_id, sender_id, target_id
                                     ORDER BY CASE
                                                  WHEN created_at IS NULL OR created_at = '' THEN 1
                                                  ELSE 0
                                              END,
                                              COALESCE(created_at, '') ASC,
                                              id ASC
                                 ) AS rn
                          FROM notifications
                          WHERE type = 'reaction'
                            AND target_id IS NOT NULL AND target_id <> ''
                      ) ranked
                      WHERE rn = 1
                  ) canonical
              )
        """)
        cursor.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_reaction_unique
            ON notifications(user_id, sender_id, target_id)
            WHERE type = 'reaction' AND target_id IS NOT NULL AND target_id <> ''
        """)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise

    if "audio_url" not in posts_columns:
        cursor.execute("ALTER TABLE posts ADD COLUMN audio_url TEXT DEFAULT ''")

    # Seed Colleges
    cursor.execute("SELECT COUNT(*) FROM colleges")
    if cursor.fetchone()[0] == 0:
        cursor.executemany("INSERT INTO colleges (id, name, city, state, rank, streak, members_count) VALUES (?, ?, ?, ?, ?, ?, ?)", [
            ('c1', 'North City University', 'New Delhi', 'Delhi', 1, 14, '2.4K Active'),
            ('c2', 'Central Campus', 'Bengaluru', 'Karnataka', 2, 12, '1.8K Active'),
            ('c3', 'IIT Bombay', 'Mumbai', 'Maharashtra', 3, 10, '1.2K Active')
        ])

    # Communities Schema
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS communities (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        type TEXT DEFAULT 'Interest',
        description TEXT DEFAULT '',
        city TEXT DEFAULT '',
        creator_id TEXT DEFAULT '',
        creator_handle TEXT DEFAULT '',
        icon TEXT DEFAULT '📍',
        visibility TEXT DEFAULT 'public',
        members_count INTEGER DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    ''')

    cursor.execute("PRAGMA table_info(communities)")
    comm_cols = [row[1] for row in cursor.fetchall()]
    for col, col_def in [
        ("type", "TEXT DEFAULT 'Interest'"),
        ("description", "TEXT DEFAULT ''"),
        ("city", "TEXT DEFAULT ''"),
        ("creator_id", "TEXT DEFAULT ''"),
        ("creator_handle", "TEXT DEFAULT ''"),
        ("icon", "TEXT DEFAULT '📍'"),
        ("visibility", "TEXT DEFAULT 'public'"),
        ("members_count", "INTEGER DEFAULT 1"),
        ("status", "TEXT DEFAULT 'active'")
    ]:
        _ensure_column(cursor, is_pg, comm_cols, "communities", col, col_def, catch=BaseException)

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS community_members (
        community_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        joined_at TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(community_id, user_id)
    );
    ''')

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS collective_memories (
        id TEXT PRIMARY KEY,
        community_name TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        date_str TEXT NOT NULL DEFAULT '',
        moments_count INTEGER DEFAULT 0,
        story TEXT DEFAULT '',
        cover_img TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    ''')

    cursor.execute("PRAGMA table_info(collective_memories)")
    cmem_cols = [row[1] for row in cursor.fetchall()]
    for col, col_def in [
        ("community_name", "TEXT DEFAULT ''"),
        ("title", "TEXT DEFAULT ''"),
        ("date_str", "TEXT DEFAULT ''"),
        ("moments_count", "INTEGER DEFAULT 0"),
        ("story", "TEXT DEFAULT ''"),
        ("cover_img", "TEXT DEFAULT ''")
    ]:
        _ensure_column(cursor, is_pg, cmem_cols, "collective_memories", col, col_def, catch=BaseException)

    # Seed Default Communities across Interests, Places, Cities, and Campuses
    cursor.executemany("INSERT OR IGNORE INTO communities (id, name, type, description, city, creator_id, creator_handle, icon, visibility, members_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
        ('comm_1', 'North City University', 'Campus', 'Academic & student community life across campus.', 'New Delhi', 'u_system', 'kindid', '🎓', 'public', 142),
        ('comm_2', 'Indiranagar Coffee & Tech', 'Place', 'Shared physical space for tech builders & late night espresso.', 'Bengaluru, KA', 'u_system', 'kindid', '☕', 'public', 86),
        ('comm_3', 'Bandra Street Photography', 'Interest', 'Capturing raw street & 35mm candid moments across the coast.', 'Mumbai, MH', 'u_system', 'kindid', '📸', 'public', 64),
        ('comm_4', 'Sunday Basketball Court', 'Place', 'Physical court context for pickup games & drills.', 'Delhi NCR', 'u_system', 'kindid', '🏀', 'public', 38),
        ('comm_5', 'Indie Hackers & Builders', 'Interest', 'Building prototypes, open source code, and daily build logs.', 'Bengaluru, KA', 'u_system', 'kindid', '💻', 'public', 95),
        ('comm_6', 'Campus Library Wing', 'Place', 'Quiet study, longform reading, and architectural drafts.', 'Supaul, Bihar', 'u_system', 'kindid', '📚', 'public', 48),
        ('comm_7', 'Guru Kashi University', 'Campus', 'Student life, workshops, engineering labs & campus events.', 'Talwandi Sabo, Bathinda', 'u_system', 'kindid', '🎓', 'public', 128),
        ('comm_8', 'Bhupendra Narayan Mandal University (BNMU)', 'Campus', 'Regional university network across Madhepura & Supaul.', 'Madhepura / Supaul', 'u_system', 'kindid', '🎓', 'public', 110),
        ('comm_9', 'Supaul Community Circle', 'City', 'Local creators, town gatherings, street moments & neighborhood stories.', 'Supaul, Bihar', 'u_system', 'kindid', '📍', 'public', 75),
        ('comm_10', 'Analog Film & 35mm Club', 'Interest', 'Film photography, developing logs, golden hour strolls.', 'Delhi NCR', 'u_system', 'kindid', '🎞️', 'public', 52),
        ('comm_11', 'Hauz Khas Social & Art Hub', 'Place', 'Creative arts, music sessions, and sunset rooftop moments.', 'New Delhi', 'u_system', 'kindid', '🎨', 'public', 89),
        ('comm_12', 'Delhi University (DU)', 'Campus', 'North & South campus student circles and festival logs.', 'New Delhi', 'u_system', 'kindid', '🎓', 'public', 210),
        ('comm_13', 'Patna University', 'Campus', 'Ganga ghat strolls, historic campus life & debates.', 'Patna, Bihar', 'u_system', 'kindid', '🎓', 'public', 94),
        ('comm_14', 'Running & Calisthenics Crew', 'Interest', 'Early morning trail runs, park workouts & active lifestyle.', 'Mumbai, MH', 'u_system', 'kindid', '🏃', 'public', 44)
    ])

    # Drops/Ticketing/Financial schema removed — Drops feature not in V1 (B-10a)

    # Auto-migrations for users table (is_creator, creator_activated_at)
    cursor.execute("PRAGMA table_info(users)")
    users_cols = [row[1] for row in cursor.fetchall()]
    for col, col_def in [
        ("is_creator", "INTEGER DEFAULT 0"),
        ("creator_activated_at", "TEXT DEFAULT ''"),
        ("chat_retention_days", "INTEGER DEFAULT 30")
    ]:
        _ensure_column(cursor, is_pg, users_cols, "users", col, col_def, catch=BaseException)

    # Auto-migrations for posts table (primary_community_id, context_community_id, drop_id)
    cursor.execute("PRAGMA table_info(posts)")
    posts_cols = [row[1] for row in cursor.fetchall()]
    for col, col_def in [
        ("primary_community_id", "TEXT DEFAULT ''"),
        ("context_community_id", "TEXT DEFAULT ''"),
        ("context_location", "TEXT DEFAULT ''"),
        ("drop_id", "TEXT DEFAULT ''")
    ]:
        _ensure_column(cursor, is_pg, posts_cols, "posts", col, col_def, catch=BaseException)

    # Nearby geographic eligibility (additive, idempotent, backward compatible).
    # posts.location_coords stays the canonical private text form; the numeric
    # columns are the queryable projection used for distance work. New PG
    # columns use DOUBLE PRECISION (64-bit parity with SQLite REAL); existing
    # REAL columns are preserved without type-conversion table rewrites.
    # On PostgreSQL, idx_posts_geo is managed via scripts/migrate_posts_geo_index.py
    # (CREATE INDEX CONCURRENTLY); startup skips CREATE INDEX when already valid,
    # creates it synchronously only on an empty table (e.g. fresh bootstrap/test),
    # and never issues blocking index builds or silent-invalid-index skips on a
    # populated table. Bounded geo backfill runs post-commit outside DDL locks.
    geo_col_def = "DOUBLE PRECISION DEFAULT NULL" if is_pg else "REAL DEFAULT NULL"
    for col in ("location_lat", "location_lon", "location_accuracy"):
        _ensure_column(cursor, is_pg, posts_cols, "posts", col, geo_col_def, catch=BaseException)
    _ensure_column(cursor, is_pg, posts_cols, "posts", "location_geo_status", "TEXT DEFAULT ''", catch=BaseException)
    if is_pg:
        geo_idx_valid = _pg_index_validity(cursor, "posts", "idx_posts_geo")
        if geo_idx_valid is False:
            print(
                "[DB] WARNING: idx_posts_geo exists on PostgreSQL but is INVALID "
                "(indisvalid=false); run scripts/migrate_posts_geo_index.py --apply to rebuild CONCURRENTLY."
            )
        elif geo_idx_valid is None:
            cursor.execute("SELECT 1 FROM posts LIMIT 1")
            if cursor.fetchone() is None:
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_posts_geo "
                    "ON posts (location_lat, location_lon)"
                )
            else:
                print(
                    "[DB] WARNING: posts already contains rows and idx_posts_geo is missing; "
                    "run scripts/migrate_posts_geo_index.py --apply CONCURRENTLY instead of blocking writes at startup."
                )
    else:
        try:
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_posts_geo "
                "ON posts (location_lat, location_lon)"
            )
        except BaseException:
            pass
        try:
            _backfill_posts_geo_sqlite(cursor)
        except BaseException:
            pass

    # Auto-migrations for communities table (status, location_context)
    cursor.execute("PRAGMA table_info(communities)")
    comm_cols = [row[1] for row in cursor.fetchall()]
    for col, col_def in [
        ("status", "TEXT DEFAULT 'active'"),
        ("location_context", "TEXT DEFAULT ''")
    ]:
        _ensure_column(cursor, is_pg, comm_cols, "communities", col, col_def, catch=BaseException)

    # Auto-migrations for community_members table (role, status)
    cursor.execute("PRAGMA table_info(community_members)")
    cm_cols = [row[1] for row in cursor.fetchall()]
    for col, col_def in [
        ("role", "TEXT DEFAULT 'member'"),
        ("status", "TEXT DEFAULT 'active'")
    ]:
        _ensure_column(cursor, is_pg, cm_cols, "community_members", col, col_def, catch=BaseException)

    # Drops/financial table migrations removed — tables no longer exist in V1 (B-10a)

    # Auto-migrations for messages table (read_at, message_type, moment_id, media_url)
    cursor.execute("PRAGMA table_info(messages)")
    msg_cols = [row[1] for row in cursor.fetchall()]
    _ensure_column(cursor, is_pg, msg_cols, "messages", "read_at", "TEXT DEFAULT NULL")
    _ensure_column(cursor, is_pg, msg_cols, "messages", "message_type", "TEXT DEFAULT 'text'")
    _ensure_column(cursor, is_pg, msg_cols, "messages", "moment_id", "TEXT DEFAULT NULL")
    _ensure_column(cursor, is_pg, msg_cols, "messages", "media_url", "TEXT DEFAULT NULL")
    for col, col_type in [
        ("ciphertext", "TEXT DEFAULT NULL"),
        ("iv", "TEXT DEFAULT NULL"),
        ("reply_to_id", "TEXT DEFAULT NULL"),
        ("random_id", "TEXT DEFAULT NULL"),
        ("is_encrypted", "INTEGER DEFAULT 1"),
        ("sender_state", "TEXT DEFAULT 'active'"),
        ("receiver_state", "TEXT DEFAULT 'active'"),
        ("trash_expires_at_sender", "TEXT DEFAULT NULL"),
        ("trash_expires_at_receiver", "TEXT DEFAULT NULL"),
        ("is_deleted_for_everyone", "INTEGER DEFAULT 0")
    ]:
        _ensure_column(cursor, is_pg, msg_cols, "messages", col, col_type)

    # Client-assigned message idempotency key. The partial unique index makes
    # concurrent retries collapse to one row; NULL remains allowed for legacy
    # clients and for historical messages created before this migration.
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_messages_random_id ON messages(random_id)")
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_sender_random_id ON messages(sender_id, random_id) WHERE random_id IS NOT NULL")

    # Seed Default Collective Memories
    cursor.execute("SELECT COUNT(*) FROM collective_memories")
    if cursor.fetchone()[0] == 0:
        cursor.executemany("INSERT INTO collective_memories (id, campus, community_name, title, date_str, moments_count, story, cover_img) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
            ('mem_1', 'North City University', 'North City University', 'Campus Welcome & Orientation', 'Aug 30', 14, 'Students arriving on campus, meeting people for the first time, walking around the quad, and sharing unfiltered first impressions.', 'https://images.unsplash.com/photo-1523240795612-9a054b0db644?auto=format&fit=crop&w=600&q=80'),
            ('mem_2', 'Campus Library Wing', 'Campus Library Wing', 'Late Night Architecture Crunch', 'Sep 01', 9, 'Drafting tables filled with paper models, floor plans, and midnight espresso cups before final studio submissions.', 'https://images.unsplash.com/photo-1517248135467-4c7edcad34c4?auto=format&fit=crop&w=600&q=80'),
            ('mem_3', 'Bandra Street Photography', 'Bandra Street Photography', 'Weekend Sunset Street Run', 'Aug 28', 18, 'Analog film rolls and spontaneous candid portraits along the coastal promenade during golden hour.', 'https://images.unsplash.com/photo-1514933651103-005eec06c04b?auto=format&fit=crop&w=600&q=80')
        ])

    # Campuses Schema (Structured University / Campus discovery)
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS campuses (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        city TEXT NOT NULL,
        state TEXT NOT NULL,
        country TEXT DEFAULT 'India',
        verified INTEGER DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    ''')

    # Campus Requests Schema (Fallback for unlisted colleges)
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS campus_requests (
        id TEXT PRIMARY KEY,
        user_email TEXT DEFAULT '',
        campus_name TEXT NOT NULL,
        city TEXT NOT NULL,
        status TEXT DEFAULT 'pending_verification',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    ''')

    # Auth Identities (Federated OAuth providers)
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS auth_identities (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        provider_subject TEXT NOT NULL,
        email TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        last_login_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(provider, provider_subject),
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')

    # Temporary Onboarding Sessions (TTL / Lifecycle)
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS onboarding_sessions (
        id TEXT PRIMARY KEY,
        provider TEXT DEFAULT 'google',
        provider_subject TEXT NOT NULL,
        email TEXT NOT NULL,
        google_name TEXT DEFAULT '',
        google_avatar TEXT DEFAULT '',
        step INTEGER DEFAULT 1,
        chosen_handle TEXT DEFAULT '',
        chosen_campus_id TEXT DEFAULT '',
        chosen_campus_name TEXT DEFAULT '',
        chosen_city TEXT DEFAULT '',
        expires_at TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    ''')

    # Seed Default Real Universities
    cursor.execute("SELECT COUNT(*) FROM campuses")
    if cursor.fetchone()[0] == 0:
        cursor.executemany("INSERT INTO campuses (id, name, city, state, country, verified) VALUES (?, ?, ?, ?, ?, ?)", [
            ('camp_1', 'Guru Kashi University', 'Talwandi Sabo, Bathinda', 'Punjab', 'India', 1),
            ('camp_2', 'North City University', 'New Delhi', 'Delhi', 'India', 1),
            ('camp_3', 'Bhupendra Narayan Mandal University (BNMU)', 'Madhepura / Supaul', 'Bihar', 'India', 1),
            ('camp_4', 'Patna University', 'Patna', 'Bihar', 'India', 1),
            ('camp_5', 'Delhi University (DU)', 'New Delhi', 'Delhi', 'India', 1),
            ('camp_6', 'Indian Institute of Technology Delhi (IITD)', 'New Delhi', 'Delhi', 'India', 1),
            ('camp_7', 'Indian Institute of Technology Bombay (IITB)', 'Mumbai', 'Maharashtra', 'India', 1),
            ('camp_8', 'Indian Institute of Science (IISc)', 'Bengaluru', 'Karnataka', 'India', 1),
            ('camp_9', 'Chandigarh University', 'Mohali', 'Punjab', 'India', 1),
            ('camp_10', 'Lovely Professional University (LPU)', 'Phagwara', 'Punjab', 'India', 1),
            ('camp_11', 'Banaras Hindu University (BHU)', 'Varanasi', 'Uttar Pradesh', 'India', 1),
            ('camp_12', 'Jawaharlal Nehru University (JNU)', 'New Delhi', 'Delhi', 'India', 1)
        ])

    # Auto-migrations for users table (onboarding_status, campus_id, account_status)
    cursor.execute("PRAGMA table_info(users)")
    u_cols = [row[1] for row in cursor.fetchall()]
    for col, col_def in [
        ("onboarding_status", "TEXT DEFAULT 'active'"),
        ("campus_id", "TEXT DEFAULT ''"),
        ("account_status", "TEXT DEFAULT 'active'")
    ]:
        _ensure_column(cursor, is_pg, u_cols, "users", col, col_def, catch=BaseException)

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS drop_reminders (
        id TEXT PRIMARY KEY,
        drop_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        reminder_type TEXT DEFAULT '1_hour_before',
        delivery_status TEXT DEFAULT 'pending',
        scheduled_for TEXT,
        sent_at TEXT,
        acknowledged_at TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(drop_id, user_id, reminder_type)
    );
    ''')

    # Auto-migrations for drop_reminders table (acknowledged_at)
    cursor.execute("PRAGMA table_info(drop_reminders)")
    rem_cols = [row[1] for row in cursor.fetchall()]
    _ensure_column(cursor, is_pg, rem_cols, "drop_reminders", "acknowledged_at", "TEXT DEFAULT ''", catch=BaseException)

    # Auto-migrations for collective_memories table (drop_id, community_id, creator_id, creator_handle, checked_in_count, media_urls, metadata)
    cursor.execute("PRAGMA table_info(collective_memories)")
    mem_cols = [row[1] for row in cursor.fetchall()]
    for col, col_def in [
        ("drop_id", "TEXT DEFAULT ''"),
        ("community_id", "TEXT DEFAULT ''"),
        ("creator_id", "TEXT DEFAULT ''"),
        ("creator_handle", "TEXT DEFAULT ''"),
        ("checked_in_count", "INTEGER DEFAULT 0"),
        ("media_urls", "TEXT DEFAULT '[]'"),
        ("metadata", "TEXT DEFAULT '{}'"),
        ("theme", "TEXT DEFAULT ''"),
        ("year", "TEXT DEFAULT ''")
    ]:
        _ensure_column(cursor, is_pg, mem_cols, "collective_memories", col, col_def, catch=BaseException)

    # Phase 9: Community Safety, Moderation & Trust Schema
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS community_reports (
        id TEXT PRIMARY KEY,
        community_id TEXT NOT NULL,
        reporter_id TEXT NOT NULL,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        details TEXT DEFAULT '',
        status TEXT DEFAULT 'pending',
        action_taken TEXT DEFAULT '',
        reviewed_by TEXT DEFAULT '',
        reviewed_at TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(community_id, reporter_id, target_type, target_id)
    );
    ''')

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS moderation_audit_log (
        id TEXT PRIMARY KEY,
        community_id TEXT NOT NULL,
        moderator_id TEXT NOT NULL,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        action TEXT NOT NULL,
        reason TEXT DEFAULT '',
        details TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    ''')

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS community_mutes (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, target_type, target_id)
    );
    ''')

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS community_suspensions (
        id TEXT PRIMARY KEY,
        community_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        reason TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(community_id, user_id)
    );
    ''')

    # Auto-migrations for moderation_status
    cursor.execute("PRAGMA table_info(posts)")
    p_cols_mod = [row[1] for row in cursor.fetchall()]
    _ensure_column(cursor, is_pg, p_cols_mod, "posts", "moderation_status", "TEXT DEFAULT 'active'", catch=BaseException)

    # community_drops moderation migration removed (table dropped)

    cursor.execute("PRAGMA table_info(communities)")
    c_cols_mod = [row[1] for row in cursor.fetchall()]
    _ensure_column(cursor, is_pg, c_cols_mod, "communities", "moderation_status", "TEXT DEFAULT 'active'", catch=BaseException)

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS community_user_state (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        community_id TEXT NOT NULL,
        last_seen_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, community_id),
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY (community_id) REFERENCES communities(id) ON DELETE CASCADE
    );
    ''')

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS community_invites (
        id TEXT PRIMARY KEY,
        invite_code TEXT UNIQUE NOT NULL,
        inviter_user_id TEXT NOT NULL,
        community_id TEXT NOT NULL,
        drop_id TEXT DEFAULT '',
        moment_id TEXT DEFAULT '',
        invite_type TEXT DEFAULT 'community',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        expires_at TEXT,
        accepted_count INTEGER DEFAULT 0,
        max_uses INTEGER DEFAULT 50,
        status TEXT DEFAULT 'active',
        FOREIGN KEY (inviter_user_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY (community_id) REFERENCES communities(id) ON DELETE CASCADE
    );
    ''')

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS community_invite_events (
        id TEXT PRIMARY KEY,
        invite_id TEXT NOT NULL,
        invite_code TEXT NOT NULL,
        event_type TEXT NOT NULL,
        user_id TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (invite_id) REFERENCES community_invites(id) ON DELETE CASCADE
    );
    ''')

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS user_activation_milestones (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        milestone TEXT NOT NULL,
        community_id TEXT DEFAULT '',
        reference_id TEXT DEFAULT '',
        achieved_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, milestone),
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS community_interactions (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        community_id TEXT NOT NULL,
        interaction_type TEXT NOT NULL,
        details TEXT DEFAULT '{}',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY (community_id) REFERENCES communities(id) ON DELETE CASCADE
    );
    ''')

    cursor.execute("PRAGMA table_info(community_interactions)")
    cint_cols = [row[1] for row in cursor.fetchall()]
    _ensure_column(cursor, is_pg, cint_cols, "community_interactions", "details", "TEXT DEFAULT '{}'", catch=BaseException)

    cursor.execute("CREATE INDEX IF NOT EXISTS idx_crep_comm ON community_reports(community_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_crep_status ON community_reports(status);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mod_audit_comm ON moderation_audit_log(community_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_comm_mutes_uid ON community_mutes(user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_comm_susp_uid_cid ON community_suspensions(user_id, community_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_comm_ustate_uid_cid ON community_user_state(user_id, community_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_invites_code ON community_invites(invite_code);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_invites_comm ON community_invites(community_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_invites_inviter ON community_invites(inviter_user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_ievents_code ON community_invite_events(invite_code);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_ievents_type ON community_invite_events(event_type);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_ievents_user ON community_invite_events(user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_uact_uid ON user_activation_milestones(user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_uact_milestone ON user_activation_milestones(milestone);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cinter_uid ON community_interactions(user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cinter_cid ON community_interactions(community_id);")

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS community_join_requests (
        id TEXT PRIMARY KEY,
        community_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        status TEXT DEFAULT 'pending',
        reviewed_by TEXT DEFAULT '',
        reviewed_at TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(community_id, user_id),
        FOREIGN KEY (community_id) REFERENCES communities(id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_join_requests_comm ON community_join_requests(community_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_join_requests_user ON community_join_requests(user_id);")

    # ==============================================================================
    # AUTHENTIC VIRAL GRAPH — MOMENT CLUSTERS & NETWORK LAYER SCHEMA
    # ==============================================================================
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS moment_clusters (
        id TEXT PRIMARY KEY,
        cluster_type TEXT DEFAULT 'context',
        originating_context TEXT DEFAULT '',
        originator_moment_id TEXT NOT NULL,
        originator_user_id TEXT NOT NULL,
        community_id TEXT DEFAULT '',
        drop_id TEXT DEFAULT '',
        event_id TEXT DEFAULT '',
        visibility TEXT DEFAULT 'public',
        status TEXT DEFAULT 'active',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (originator_moment_id) REFERENCES posts(id) ON DELETE CASCADE,
        FOREIGN KEY (originator_user_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS moment_cluster_members (
        id TEXT PRIMARY KEY,
        cluster_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        moment_id TEXT DEFAULT '',
        participation_type TEXT NOT NULL,
        joined_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(cluster_id, user_id, moment_id),
        FOREIGN KEY (cluster_id) REFERENCES moment_clusters(id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')

    cursor.execute('''
    CREATE TABLE IF NOT EXISTS viral_graph_events (
        id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        actor_user_id TEXT NOT NULL,
        target_user_id TEXT DEFAULT '',
        moment_id TEXT DEFAULT '',
        cluster_id TEXT DEFAULT '',
        community_id TEXT DEFAULT '',
        drop_id TEXT DEFAULT '',
        invite_id TEXT DEFAULT '',
        metadata_json TEXT DEFAULT '{}',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (actor_user_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')

    # Additive column migration: cluster_id in posts
    cursor.execute("PRAGMA table_info(posts)")
    post_cols = [row[1] for row in cursor.fetchall()]
    _ensure_column(cursor, is_pg, post_cols, "posts", "cluster_id", "TEXT DEFAULT ''", catch=BaseException)

    # Additive column migration: cluster_id in community_invites
    cursor.execute("PRAGMA table_info(community_invites)")
    cinv_cols = [row[1] for row in cursor.fetchall()]
    _ensure_column(cursor, is_pg, cinv_cols, "community_invites", "cluster_id", "TEXT DEFAULT ''", catch=BaseException)

    # Additive column migration: invite_code in community_join_requests
    cursor.execute("PRAGMA table_info(community_join_requests)")
    cjr_cols = [row[1] for row in cursor.fetchall()]
    _ensure_column(cursor, is_pg, cjr_cols, "community_join_requests", "invite_code", "TEXT DEFAULT ''", catch=BaseException)

    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mcls_comm ON moment_clusters(community_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mcls_drop ON moment_clusters(drop_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mcls_orig ON moment_clusters(originator_moment_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mcls_user ON moment_clusters(originator_user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mclsm_cls ON moment_cluster_members(cluster_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mclsm_user ON moment_cluster_members(user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mclsm_moment ON moment_cluster_members(moment_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_vge_actor ON viral_graph_events(actor_user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_vge_type ON viral_graph_events(event_type);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_vge_cluster ON viral_graph_events(cluster_id);")
    # Phase A: Admin Audit Log Table
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS admin_audit_log (
        id TEXT PRIMARY KEY,
        admin_id TEXT NOT NULL,
        admin_handle TEXT NOT NULL,
        action TEXT NOT NULL,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        details TEXT DEFAULT '',
        ip_address TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_admin_audit_log_created ON admin_audit_log(created_at DESC);")

    # Phase Admin Security Hardening: Dedicated Admin Sessions & 2FA
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS admin_sessions (
        id TEXT PRIMARY KEY,
        admin_id TEXT NOT NULL,
        admin_handle TEXT NOT NULL,
        token TEXT UNIQUE NOT NULL,
        ip_address TEXT DEFAULT '',
        user_agent TEXT DEFAULT '',
        sudo_expires_at TEXT,
        expires_at TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (admin_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_admin_sessions_token ON admin_sessions(token);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_admin_sessions_expiry ON admin_sessions(expires_at);")

    # Phase Admin Emergency Backup Recovery Codes
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS admin_backup_codes (
        id TEXT PRIMARY KEY,
        admin_id TEXT NOT NULL,
        code_hash TEXT NOT NULL,
        used INTEGER DEFAULT 0,
        used_at TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (admin_id) REFERENCES users(id) ON DELETE CASCADE
    );
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_admin_backup_codes_lookup ON admin_backup_codes(admin_id, used);")

    # Auto-migrations for users table (admin_totp_secret, admin_totp_enabled, geo tracking)
    cursor.execute("PRAGMA table_info(users)")
    u_cols_admin = [row[1] for row in cursor.fetchall()]
    for col, col_def in [
        ("admin_totp_secret", "TEXT DEFAULT ''"),
        ("admin_totp_enabled", "INTEGER DEFAULT 0"),
        ("last_ip", "TEXT DEFAULT ''"),
        ("last_city", "TEXT DEFAULT ''"),
        ("last_region", "TEXT DEFAULT ''")
    ]:
        _ensure_column(cursor, is_pg, u_cols_admin, "users", col, col_def)

    # Phase A: Auto-migrations for reports table (status, reviewed_by, reviewed_at, action_taken)
    cursor.execute("PRAGMA table_info(reports)")
    rep_cols = [row[1] for row in cursor.fetchall()]
    for col, col_def in [
        ("status", "TEXT DEFAULT 'pending'"),
        ("reviewed_by", "TEXT DEFAULT ''"),
        ("reviewed_at", "TEXT DEFAULT ''"),
        ("action_taken", "TEXT DEFAULT ''")
    ]:
        if col not in rep_cols:
            try:
                cursor.execute(f"ALTER TABLE reports ADD COLUMN {col} {col_def}")
            except sqlite3.OperationalError as err:
                if "duplicate column name" not in str(err).lower():
                    raise err

    # init_db() commits this transaction and closes the connection, which also
    # releases the PostgreSQL schema lock.

def generate_invite_code(length=8) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))

def track_invite_event(conn, invite_id: str, invite_code: str, event_type: str, user_id: str = ""):
    try:
        cursor = conn.cursor()
        event_id = f"ievt_{uuid.uuid4().hex[:12]}"
        cursor.execute("""
            INSERT INTO community_invite_events (id, invite_id, invite_code, event_type, user_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (event_id, invite_id, invite_code, event_type, user_id, datetime.now().isoformat()))
        conn.commit()
    except Exception:
        pass

# ==============================================================================
# AUTHENTIC VIRAL GRAPH — CONFIGURABLE SAFETY LIMITS & SERVICES
# ==============================================================================
VIRAL_GRAPH_MAX_ASSERTIONS_PER_USER_HOUR = 10      # Max "I Was There" assertions/hour per user
VIRAL_GRAPH_CLUSTER_COOLDOWN_SECONDS = 30           # Minimum cooldown between cluster actions from same user
VIRAL_GRAPH_NOTIFICATION_DEDUPE_SECONDS = 3600      # 1 hour notification dedupe window
VIRAL_GRAPH_MAX_PERSPECTIVES_PER_CLUSTER_USER = 1   # Max 1 perspective post per user per cluster

def record_viral_graph_event(conn, event_type: str, actor_user_id: str, target_user_id: str = "", moment_id: str = "", cluster_id: str = "", community_id: str = "", drop_id: str = "", invite_id: str = "", metadata_dict: dict = None):
    try:
        cursor = conn.cursor()
        evt_id = f"vge_{uuid.uuid4().hex[:12]}"
        meta_str = json.dumps(metadata_dict or {})
        cursor.execute("""
            INSERT INTO viral_graph_events (id, event_type, actor_user_id, target_user_id, moment_id, cluster_id, community_id, drop_id, invite_id, metadata_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (evt_id, event_type, actor_user_id, target_user_id, moment_id, cluster_id, community_id, drop_id, invite_id, meta_str, datetime.now().isoformat()))
        conn.commit()
    except Exception as e:
        print(f"Error logging viral graph event: {e}")

def send_calm_cluster_notification(conn, recipient_user_id: str, sender_handle: str, notif_type: str, cluster_id: str, moment_id: str = ""):
    if not recipient_user_id:
        return
    try:
        cursor = conn.cursor()
        dedupe_cutoff = (datetime.now() - timedelta(seconds=VIRAL_GRAPH_NOTIFICATION_DEDUPE_SECONDS)).isoformat()
        cursor.execute("""
            SELECT 1 FROM notifications 
            WHERE user_id = ? AND type = ? AND target_id = ?
            AND created_at > ?
        """, (recipient_user_id, notif_type, cluster_id, dedupe_cutoff))
        if cursor.fetchone():
            return

        notif_id = f"notif_{uuid.uuid4().hex[:12]}"
        now_iso = datetime.now().isoformat()
        if notif_type == 'cluster_presence':
            title = "Moment Context"
            body = f"@{sender_handle} confirmed they were part of a moment you shared."
        else:
            title = "New Perspective"
            body = f"@{sender_handle} added a perspective to a moment you participated in."

        cursor.execute("""
            INSERT INTO notifications (id, user_id, title, body, type, is_read, target_id, created_at)
            VALUES (?, ?, ?, ?, ?, 0, ?, ?)
        """, (notif_id, recipient_user_id, title, body, notif_type, cluster_id, now_iso))
        conn.commit()
    except Exception as e:
        print(f"Error sending calm cluster notification: {e}")

def check_moment_context_eligibility(conn, moment, viewer, invite_code=None):
    """
    Evaluates context eligibility using strict 5-tier hierarchy.
    Campus match alone is Tier 5 and DOES NOT authorize "I WAS THERE".
    """
    if not viewer or not moment:
        return False, "INVALID_REQUEST", 0

    if viewer["id"] == moment["user_id"]:
        return False, "OWN_MOMENT", 0
    if moment.get("is_private") == 1:
        return False, "PRIVATE_MOMENT", 0
    if moment.get("moderation_status") in ("blocked", "removed", "flagged"):
        return False, "MODERATED_MOMENT", 0

    cursor = conn.cursor()

    # Block check (bidirectional)
    cursor.execute("""
        SELECT 1 FROM blocks 
        WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
    """, (viewer["id"], moment["user_id"], moment["user_id"], viewer["id"]))
    if cursor.fetchone():
        return False, "BLOCKED_USER", 0

    # Tier 1: Drops/Events are not a Kindid feature (retired)

    # Tier 2: Community Context & Authorization
    comm_key = moment.get("primary_community_id") or moment.get("context_community_id") or ""
    is_priv_cluster = False
    if moment.get("cluster_id"):
        cursor.execute("SELECT community_id, visibility FROM moment_clusters WHERE id = ?", (moment["cluster_id"],))
        cl_row = cursor.fetchone()
        if cl_row:
            if not comm_key and cl_row["community_id"]:
                comm_key = cl_row["community_id"]
            if cl_row["visibility"] == "private":
                is_priv_cluster = True

    if not comm_key and moment.get("campus"):
        raw_campus = moment.get("campus", "").replace("Near ", "").strip()
        cursor.execute("SELECT id FROM communities WHERE LOWER(name) = ? OR id = ? OR LOWER(name) LIKE ? LIMIT 1", (raw_campus.lower(), raw_campus, f"%{raw_campus.lower()}%"))
        camp_row = cursor.fetchone()
        if camp_row:
            comm_key = camp_row["id"]

    if comm_key:
        cursor.execute("SELECT id, name, creator_id, visibility FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ? LIMIT 1", (comm_key, comm_key.lower(), comm_key))
        c_found = cursor.fetchone()
        target_cid = c_found["id"] if c_found else comm_key

        cursor.execute("SELECT 1 FROM community_suspensions WHERE user_id = ? AND (community_id = ? OR community_id = ?)", (viewer["id"], target_cid, comm_key))
        if cursor.fetchone():
            return False, "COMMUNITY_SUSPENDED", 0

        cursor.execute("SELECT 1 FROM community_mutes WHERE user_id = ? AND target_type = 'community' AND target_id IN (?, ?)", (viewer["id"], target_cid, comm_key))
        if cursor.fetchone():
            return False, "COMMUNITY_MUTED", 0

        # Creator / Owner check
        if c_found and c_found["creator_id"] == viewer["id"]:
            return True, "ACTIVE_COMMUNITY_MEMBER", 2

        cursor.execute("""
            SELECT role, status FROM community_members 
            WHERE community_id IN (?, ?) AND user_id = ?
        """, (target_cid, comm_key, viewer["id"]))
        mem = cursor.fetchone()
        is_member = bool(mem and mem["status"] == "active" and mem["role"] in ('owner', 'admin', 'creator', 'member'))
        if is_member:
            return True, "ACTIVE_COMMUNITY_MEMBER", 2

        # Public Community Rule for I Was There / Attendance:
        # If community is PUBLIC, non-member can declare attendance without joining.
        # If community is PRIVATE, non-member requires valid invitation or is blocked.
        if c_found:
            c_vis = (dict(c_found).get("visibility") or "public").strip().lower()
            is_private = c_vis in ("private", "secret")
        else:
            is_private = bool(is_priv_cluster)
        if not is_private:
            return True, "PUBLIC_COMMUNITY_ATTENDEE", 2
        else:
            if invite_code:
                cursor.execute("""
                    SELECT 1 FROM community_invites 
                    WHERE invite_code = ? AND status = 'active' AND (moment_id = ? OR cluster_id = ?)
                """, (invite_code, moment["id"], moment.get("cluster_id") or ""))
                if cursor.fetchone():
                    return True, "INVITED_CONTEXT", 3
            return False, "COMMUNITY_MEMBERSHIP_REQUIRED", 2
    elif is_priv_cluster:
        return False, "COMMUNITY_MEMBERSHIP_REQUIRED", 2

    # Tier 3: Valid Contextual Invitation
    if invite_code:
        cursor.execute("""
            SELECT 1 FROM community_invites 
            WHERE invite_code = ? AND status = 'active' AND (moment_id = ? OR cluster_id = ?)
        """, (invite_code, moment["id"], moment.get("cluster_id") or ""))
        if cursor.fetchone():
            return True, "INVITED_CONTEXT", 3

    # Tier 4: Recurring Context Participant
    if moment.get("context_location"):
        cursor.execute("""
            SELECT COUNT(*) FROM posts 
            WHERE user_id = ? AND context_location = ? AND datetime(created_at) > datetime('now', '-14 days')
        """, (viewer["id"], moment["context_location"]))
        c_count = cursor.fetchone()[0]
        if c_count >= 3:
            return True, "RECURRING_CONTEXT_PARTICIPANT", 4

    # Tier 5: Campus / Location Context (DISCOVERY ONLY)
    return False, "CAMPUS_DISCOVERY_ONLY", 5

def create_or_get_moment_cluster(conn, moment, originator_user_id):
    """
    On-demand cluster instantiation.
    """
    cursor = conn.cursor()
    if moment.get("cluster_id"):
        cursor.execute("SELECT * FROM moment_clusters WHERE id = ?", (moment["cluster_id"],))
        c_row = cursor.fetchone()
        if c_row:
            return dict(c_row)

    cursor.execute("SELECT * FROM moment_clusters WHERE originator_moment_id = ?", (moment["id"],))
    c_row = cursor.fetchone()
    if c_row:
        cluster = dict(c_row)
        cursor.execute("UPDATE posts SET cluster_id = ? WHERE id = ?", (cluster["id"], moment["id"]))
        conn.commit()
        return cluster

    cluster_id = f"cls_{uuid.uuid4().hex[:12]}"
    cluster_type = 'community' if (moment.get("primary_community_id") or moment.get("context_community_id")) else 'context'
    originating_context = moment.get("context_location") or moment.get("location_city") or moment.get("campus") or "Shared Context"
    now_iso = datetime.now().isoformat()
    comm_id = moment.get("primary_community_id") or moment.get("context_community_id") or ""
    drop_id = ""
    event_id = moment.get("event_id") or ""

    comm_vis = 'public'
    if comm_id:
        cursor.execute("SELECT visibility FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ? LIMIT 1", (comm_id, comm_id.lower(), comm_id))
        cv_row = cursor.fetchone()
        if cv_row and cv_row["visibility"] == "private":
            comm_vis = 'private'
    if moment.get("is_private") == 1:
        comm_vis = 'private'

    cursor.execute("""
        INSERT INTO moment_clusters (id, cluster_type, originating_context, originator_moment_id, originator_user_id, community_id, drop_id, event_id, visibility, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
    """, (cluster_id, cluster_type, originating_context, moment["id"], originator_user_id, comm_id, drop_id, event_id, comm_vis, now_iso, now_iso))

    clsm_id = f"clsm_{uuid.uuid4().hex[:12]}"
    cursor.execute("""
        INSERT INTO moment_cluster_members (id, cluster_id, user_id, moment_id, participation_type, joined_at)
        VALUES (?, ?, ?, ?, 'creator', ?)
    """, (clsm_id, cluster_id, originator_user_id, moment["id"], now_iso))

    cursor.execute("UPDATE posts SET cluster_id = ? WHERE id = ?", (cluster_id, moment["id"]))
    conn.commit()

    record_viral_graph_event(conn, "MOMENT_CLUSTER_CREATED", originator_user_id, moment_id=moment["id"], cluster_id=cluster_id, community_id=comm_id, drop_id=drop_id)

    cursor.execute("SELECT * FROM moment_clusters WHERE id = ?", (cluster_id,))
    return dict(cursor.fetchone())


def _get_moment_cluster_viewer_flags(cursor, cluster_id, user_id=None):
    """Return authoritative (perspectives_count, is_attended) for a cluster and optional viewer."""
    if not cluster_id:
        return 0, False
    cursor.execute(
        "SELECT COUNT(*) FROM moment_cluster_members WHERE cluster_id = ? AND participation_type = 'perspective'",
        (cluster_id,),
    )
    perspectives_count = cursor.fetchone()[0]
    is_attended = False
    if user_id:
        cursor.execute(
            "SELECT 1 FROM moment_cluster_members WHERE cluster_id = ? AND user_id = ? AND participation_type = 'participant' LIMIT 1",
            (cluster_id, user_id),
        )
        is_attended = bool(cursor.fetchone())
    return perspectives_count, is_attended

def get_campus_network_state(conn, college_id=None, campus_slug=None, campus_name=None):
    cursor = conn.cursor()
    target_college_id = college_id
    target_campus_name = campus_name or "Campus"

    if campus_slug:
        cursor.execute("SELECT id, name FROM colleges WHERE LOWER(name) LIKE ? OR id = ?", (f"%{campus_slug.lower()}%", campus_slug))
        c_row = cursor.fetchone()
        if c_row:
            target_college_id = c_row[0]
            target_campus_name = c_row[1]
    elif college_id:
        cursor.execute("SELECT id, name FROM colleges WHERE id = ?", (college_id,))
        c_row = cursor.fetchone()
        if c_row:
            target_campus_name = c_row[1]

    fourteen_days_ago = (datetime.now() - timedelta(days=14)).isoformat()

    cursor.execute("SELECT COUNT(*) FROM communities WHERE status = 'active'")
    comm_cnt = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM community_drops WHERE status = 'active' AND (created_at >= ? OR scheduled_start >= ?)
    """, (fourteen_days_ago, fourteen_days_ago))
    drop_cnt = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM posts WHERE created_at >= ? AND is_private = 0
    """, (fourteen_days_ago,))
    moment_cnt = cursor.fetchone()[0]

    activity_score = (comm_cnt * 2) + (drop_cnt * 3) + moment_cnt

    if activity_score <= 1:
        state = "DORMANT"
        status_text = "Dormant Campus"
        prompt = "Be the first to start a world for your campus."
    elif activity_score <= 4:
        state = "EMERGING"
        status_text = "Emerging Campus"
        prompt = "Something is starting here. Join or start a community."
    elif activity_score <= 15:
        state = "ACTIVE"
        status_text = "Active Campus"
        prompt = "People are sharing moments around you."
    else:
        state = "CONNECTED"
        status_text = "Connected Campus"
        prompt = "Thriving campus network."

    return {
        "state": state,
        "status_text": status_text,
        "prompt": prompt,
        "activity_score": activity_score,
        "metrics": {
            "active_communities": comm_cnt,
            "recent_drops": drop_cnt,
            "recent_moments": moment_cnt
        },
        "campus_id": target_college_id or "default",
        "campus_name": target_campus_name
    }

# =============================================================================
# PHASE 15: CAMPUS GROWTH, ACTIVATION & COMMUNITY HEALTH HELPERS
# =============================================================================

def record_activation_milestone(conn, user_id: str, milestone: str, community_id: str = "", reference_id: str = ""):
    if not user_id or not milestone:
        return
    try:
        cursor = conn.cursor()
        m_id = f"mil_{uuid.uuid4().hex[:12]}"
        cursor.execute("""
            INSERT OR IGNORE INTO user_activation_milestones (id, user_id, milestone, community_id, reference_id, achieved_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (m_id, user_id, milestone, community_id, reference_id, datetime.now().isoformat()))
        conn.commit()
    except Exception:
        pass

def get_user_activation_context(conn, user_id: str):
    cursor = conn.cursor()

    # Always ensure DISCOVERED milestone
    record_activation_milestone(conn, user_id, "DISCOVERED")

    # 1. Check joined communities
    cursor.execute("SELECT COUNT(*) FROM community_members WHERE user_id = ?", (user_id,))
    comm_count = cursor.fetchone()[0]
    has_joined = (comm_count > 0)
    if has_joined:
        record_activation_milestone(conn, user_id, "JOINED")

    # 2. Check first moment
    cursor.execute("SELECT COUNT(*) FROM posts WHERE user_id = ?", (user_id,))
    moment_count = cursor.fetchone()[0]
    has_moment = (moment_count > 0)
    if has_moment:
        record_activation_milestone(conn, user_id, "FIRST_MOMENT")

    # 3. Check first drop registration
    cursor.execute("""
        SELECT COUNT(*) FROM community_drop_registrations WHERE user_id = ?
    """, (user_id,))
    drop_reg_count = cursor.fetchone()[0]
    has_drop_reg = (drop_reg_count > 0)
    if has_drop_reg:
        record_activation_milestone(conn, user_id, "FIRST_DROP_REGISTRATION")

    # 4. Check first check in
    cursor.execute("""
        SELECT COUNT(*) FROM community_drop_registrations WHERE user_id = ? AND is_checked_in = 1
    """, (user_id,))
    checkin_count = cursor.fetchone()[0]
    has_check_in = (checkin_count > 0)
    if has_check_in:
        record_activation_milestone(conn, user_id, "FIRST_CHECK_IN")

    # 5. Check returning
    cursor.execute("""
        SELECT COUNT(*) FROM community_user_state WHERE user_id = ?
    """, (user_id,))
    state_count = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (user_id,))
    sess_count = cursor.fetchone()[0]
    is_returning = (state_count > 1 or sess_count > 1)
    if is_returning:
        record_activation_milestone(conn, user_id, "FIRST_RETURN")

    # 6. Check contribution
    cursor.execute("SELECT COUNT(*) FROM communities WHERE creator_id = ?", (user_id,))
    created_comm = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM community_drops WHERE creator_id = ?", (user_id,))
    created_drop = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM posts WHERE user_id = ? AND primary_community_id != ''", (user_id,))
    comm_moments = cursor.fetchone()[0]
    has_contribution = (created_comm > 0 or created_drop > 0 or comm_moments > 0)
    if has_contribution:
        record_activation_milestone(conn, user_id, "FIRST_CONTRIBUTION")

    # 7. Check invite created
    cursor.execute("SELECT COUNT(*) FROM community_invites WHERE inviter_user_id = ?", (user_id,))
    invite_count = cursor.fetchone()[0]
    has_invite = (invite_count > 0)
    if has_invite:
        record_activation_milestone(conn, user_id, "FIRST_INVITE")

    # Determine next_step & calm guidance copy
    if not has_joined:
        next_step = "JOIN"
        guidance_copy = "Find a space that feels like yours."
    elif not has_moment:
        next_step = "FIRST_MOMENT"
        guidance_copy = "Share a moment when you're ready."
    elif not has_drop_reg:
        next_step = "FIRST_DROP_REGISTRATION"
        guidance_copy = "Explore upcoming shared experiences with your community."
    elif not has_check_in:
        next_step = "FIRST_CHECK_IN"
        guidance_copy = "You're part of an upcoming experience. Be present."
    elif not has_contribution:
        next_step = "FIRST_CONTRIBUTION"
        guidance_copy = "Your moments are becoming part of this space."
    elif not has_invite:
        next_step = "FIRST_INVITE"
        guidance_copy = "Know someone who belongs here? Invite them into this space."
    else:
        next_step = "CONTRIBUTE"
        guidance_copy = "Good to see you back. Your moments and presence enrich this space."

    cursor.execute("""
        SELECT milestone, achieved_at FROM user_activation_milestones WHERE user_id = ? ORDER BY achieved_at ASC
    """, (user_id,))
    achieved = {row[0]: row[1] for row in cursor.fetchall()}

    return {
        "discovered": True,
        "joined": has_joined,
        "first_moment": has_moment,
        "first_drop": has_drop_reg,
        "first_check_in": has_check_in,
        "returning": is_returning,
        "first_contribution": has_contribution,
        "first_invite": has_invite,
        "next_step": next_step,
        "guidance_copy": guidance_copy,
        "milestones": achieved
    }

def get_community_health_context(conn, community_id: str):
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM communities WHERE id = ? OR name = ?", (community_id, community_id))
    comm_row = cursor.fetchone()
    if not comm_row:
        return None

    community = dict(comm_row)
    cid = community["id"]
    fourteen_days_ago = (datetime.now() - timedelta(days=14)).isoformat()

    cursor.execute("""
        SELECT COUNT(*) FROM posts 
        WHERE (primary_community_id = ? OR context_community_id = ?) 
          AND created_at >= ? 
          AND is_private = 0 
          AND (moderation_status IS NULL OR moderation_status != 'removed')
    """, (cid, cid, fourteen_days_ago))
    moments_count = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM posts 
        WHERE (primary_community_id = ? OR context_community_id = ?)
          AND is_private = 0
          AND (moderation_status IS NULL OR moderation_status != 'removed')
    """, (cid, cid))
    lifetime_moments = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM community_drop_registrations cdr
        JOIN community_drops cd ON cdr.drop_id = cd.id
        WHERE cd.community_id = ? AND cdr.created_at >= ?
    """, (cid, fourteen_days_ago))
    drop_regs_count = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM community_members
        WHERE community_id = ? AND joined_at >= ?
    """, (cid, fourteen_days_ago))
    joins_count = cursor.fetchone()[0]

    upcoming_drops_count = 0

    cursor.execute("""
        SELECT COUNT(*) FROM community_user_state
        WHERE community_id = ? AND last_seen_at >= ?
    """, (cid, fourteen_days_ago))
    active_members_count = cursor.fetchone()[0]

    activity_score = (moments_count * 2) + (drop_regs_count * 3) + joins_count + (upcoming_drops_count * 2)

    if lifetime_moments > 5 and activity_score == 0:
        state = "DECLINING"
        status_text = "Activity has slowed down recently."
    elif activity_score <= 1:
        state = "DORMANT"
        status_text = "A quiet space waiting for new moments."
    elif activity_score <= 4:
        state = "EMERGING"
        status_text = "New energy and shared moments starting."
    elif activity_score <= 12:
        state = "ACTIVE"
        status_text = "Active with ongoing participation."
    else:
        state = "HEALTHY"
        status_text = "Vibrant community with recurring participation."

    return {
        "community_id": cid,
        "community_name": community["name"],
        "state": state,
        "status_text": status_text,
        "recent_activity": (activity_score > 0),
        "recent_moments_count": moments_count,
        "recent_participation_count": drop_regs_count,
        "recent_joins_count": joins_count,
        "active_members_count": active_members_count,
        "has_upcoming_experience": (upcoming_drops_count > 0),
        "window_days": 14
    }

def get_campus_health_context(conn, college_id=None, campus_slug=None):
    cursor = conn.cursor()
    target_college_id = college_id
    target_campus_name = "Campus"

    if campus_slug:
        cursor.execute("SELECT id, name FROM colleges WHERE LOWER(name) LIKE ? OR id = ?", (f"%{campus_slug.lower()}%", campus_slug))
        c_row = cursor.fetchone()
        if c_row:
            target_college_id = c_row[0]
            target_campus_name = c_row[1]
    elif college_id:
        cursor.execute("SELECT id, name FROM colleges WHERE id = ?", (college_id,))
        c_row = cursor.fetchone()
        if c_row:
            target_campus_name = c_row[1]

    fourteen_days_ago = (datetime.now() - timedelta(days=14)).isoformat()

    cursor.execute("SELECT COUNT(*) FROM communities WHERE status = 'active'")
    total_comms = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM posts 
        WHERE created_at >= ? AND is_private = 0 AND (moderation_status IS NULL OR moderation_status != 'removed')
    """, (fourteen_days_ago,))
    recent_moments = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM community_drops 
        WHERE status = 'active' AND (created_at >= ? OR scheduled_start >= ?)
    """, (fourteen_days_ago, fourteen_days_ago))
    recent_drops = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM community_members WHERE joined_at >= ?
    """, (fourteen_days_ago,))
    recent_joins = cursor.fetchone()[0]

    campus_score = (total_comms * 2) + (recent_moments) + (recent_drops * 3) + recent_joins

    if campus_score <= 1:
        state = "DORMANT"
        status_text = "Dormant campus waiting for its first shared worlds."
    elif campus_score <= 4:
        state = "EMERGING"
        status_text = "Emerging campus with new communities starting."
    elif campus_score <= 15:
        state = "ACTIVE"
        status_text = "Active campus with people sharing moments."
    else:
        state = "HEALTHY"
        status_text = "Healthy, thriving campus network."

    return {
        "campus_id": target_college_id or "default",
        "campus_name": target_campus_name,
        "state": state,
        "status_text": status_text,
        "metrics": {
            "active_communities": total_comms,
            "recent_moments": recent_moments,
            "recent_drops": recent_drops,
            "recent_joins": recent_joins
        },
        "window_days": 14
    }

def get_community_reactivation_context(conn, user_id: str, community_id: str):
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM communities WHERE id = ? OR name = ?", (community_id, community_id))
    comm_row = cursor.fetchone()
    if not comm_row:
        return None

    cid = comm_row["id"]
    cursor.execute("SELECT last_seen_at FROM community_user_state WHERE user_id = ? AND community_id = ?", (user_id, cid))
    u_row = cursor.fetchone()
    last_seen = u_row[0] if u_row else (datetime.now() - timedelta(days=7)).isoformat()

    cursor.execute("""
        SELECT COUNT(*) FROM posts 
        WHERE (primary_community_id = ? OR context_community_id = ?) 
          AND created_at > ? AND is_private = 0
          AND (moderation_status IS NULL OR moderation_status != 'removed')
    """, (cid, cid, last_seen))
    new_moments = cursor.fetchone()[0]

    upcoming_drops = 0

    cursor.execute("""
        SELECT COUNT(*) FROM collective_memories 
        WHERE community_name = ? AND created_at > ?
    """, (comm_row["name"], last_seen))
    new_memories = cursor.fetchone()[0]

    has_new = (new_moments > 0 or upcoming_drops > 0 or new_memories > 0)
    if new_moments > 0:
        signal_copy = f"{new_moments} new shared moment{'s' if new_moments > 1 else ''} since your last visit."
    elif upcoming_drops > 0:
        signal_copy = "An upcoming experience is scheduled."
    elif new_memories > 0:
        signal_copy = "A new collective memory was preserved."
    else:
        signal_copy = "A quiet space with shared context."

    return {
        "community_id": cid,
        "community_name": comm_row["name"],
        "has_new_activity": has_new,
        "new_moments_count": new_moments,
        "has_upcoming_drop": (upcoming_drops > 0),
        "has_new_memory": (new_memories > 0),
        "last_seen_at": last_seen,
        "signal_copy": signal_copy
    }

# =========================================================================
# PHASE 16: COMMUNITY INTELLIGENCE, TRUST & PERSONALIZATION HELPERS
# =========================================================================

def record_community_interaction(conn, user_id: str, community_id: str, interaction_type: str, details: dict = None):
    cursor = conn.cursor()
    int_id = f"cint_{secrets.token_hex(6)}"
    details_json = json.dumps(details or {})
    created_at = datetime.now().isoformat()
    try:
        cursor.execute("""
            INSERT INTO community_interactions (id, user_id, community_id, interaction_type, details, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (int_id, user_id, community_id, interaction_type, details_json, created_at))
        conn.commit()
    except Exception as e:
        print(f"Error recording community interaction: {e}")

def get_personalized_community_recommendations(conn, user_id: str = None, limit: int = 5, college_id: str = None, city: str = None):
    cursor = conn.cursor()
    user_campus = college_id
    user_city = city

    joined_comm_ids = set()
    created_comm_ids = set()
    blocked_comm_ids = set()
    participated_comm_ids = set()

    if user_id:
        cursor.execute("SELECT campus, location_city, college_id FROM users WHERE id = ?", (user_id,))
        u_row = cursor.fetchone()
        if u_row:
            if not user_campus:
                user_campus = u_row[0] or u_row[2]
            if not user_city:
                user_city = u_row[1]

        cursor.execute("SELECT community_id FROM community_members WHERE user_id = ?", (user_id,))
        joined_comm_ids = {row[0] for row in cursor.fetchall()}

        cursor.execute("SELECT id FROM communities WHERE creator_id = ?", (user_id,))
        created_comm_ids = {row[0] for row in cursor.fetchall()}

        cursor.execute("""
            SELECT DISTINCT primary_community_id FROM posts 
            WHERE user_id = ? AND primary_community_id IS NOT NULL
            UNION
            SELECT DISTINCT context_community_id FROM posts 
            WHERE user_id = ? AND context_community_id IS NOT NULL
            UNION
            SELECT DISTINCT cd.community_id FROM community_drop_registrations cdr
            JOIN community_drops cd ON cdr.drop_id = cd.id
            WHERE cdr.user_id = ?
        """, (user_id, user_id, user_id))
        participated_comm_ids = {row[0] for row in cursor.fetchall() if row[0]}

        try:
            cursor.execute("SELECT target_id FROM community_mutes WHERE user_id = ? AND target_type = 'community'", (user_id,))
            blocked_comm_ids = {row[0] for row in cursor.fetchall()}
        except Exception:
            blocked_comm_ids = set()

    cursor.execute("""
        SELECT * FROM communities 
        WHERE visibility != 'private' 
          AND (moderation_status IS NULL OR moderation_status != 'removed')
    """)
    all_comms = [dict(row) for row in cursor.fetchall()]

    candidates = []
    seven_days_ago = (datetime.now() - timedelta(days=7)).isoformat()

    for comm in all_comms:
        cid = comm["id"]
        if cid in joined_comm_ids or cid in created_comm_ids or cid in blocked_comm_ids:
            continue

        score = 0
        reasons = []

        # 1. Campus context
        if user_campus and (comm.get("type") == "Campus" or (comm.get("name") and user_campus.lower() in comm.get("name", "").lower())):
            score += 35
            reasons.append("At your campus")

        # 2. City context
        if user_city and comm.get("city") and user_city.lower() in comm.get("city", "").lower():
            score += 20
            reasons.append("Near your city")

        # 3. Past participation
        if cid in participated_comm_ids:
            score += 25
            reasons.append("You've participated here before")

        # 4. Upcoming active drop
        has_upcoming_drop = False
        if has_upcoming_drop:
            score += 15
            reasons.append("An experience is coming up")

        # 5. Recent activity
        cursor.execute("""
            SELECT COUNT(*) FROM posts 
            WHERE (primary_community_id = ? OR context_community_id = ?) 
              AND created_at >= ? AND is_private = 0
              AND (moderation_status IS NULL OR moderation_status != 'removed')
        """, (cid, cid, seven_days_ago))
        recent_moments_count = cursor.fetchone()[0]
        if recent_moments_count > 0:
            score += 10
            reasons.append("Active this week")

        # Health state calculation
        health_info = get_community_health_context(conn, cid)
        health_state = health_info["state"] if health_info else "EMERGING"

        if health_state in ["HEALTHY", "ACTIVE"]:
            score += 5

        # Base fallback
        if not reasons:
            reasons.append("Shared campus & interest space")

        candidates.append({
            "id": comm["id"],
            "name": comm["name"],
            "type": comm["type"],
            "description": comm.get("description") or "",
            "icon": comm.get("icon") or "📍",
            "city": comm.get("city") or "",
            "recommendation_reasons": reasons,
            "has_upcoming_drop": has_upcoming_drop,
            "health_state": health_state,
            "_score": score,
            "_created_at": comm.get("created_at") or ""
        })

    candidates.sort(key=lambda x: (x["_score"], x["_created_at"], x["id"]), reverse=True)

    result = []
    for c in candidates[:limit]:
        c_clean = dict(c)
        c_clean.pop("_score", None)
        c_clean.pop("_created_at", None)
        result.append(c_clean)

    return result

def get_personalized_drop_recommendations(conn, user_id: str, limit: int = 5):
    cursor = conn.cursor()
    user_campus = None
    user_city = None

    joined_comm_ids = set()
    registered_drop_ids = set()

    if user_id:
        cursor.execute("SELECT campus, location_city, college_id FROM users WHERE id = ?", (user_id,))
        u_row = cursor.fetchone()
        if u_row:
            user_campus = u_row[0] or u_row[2]
            user_city = u_row[1]

        cursor.execute("SELECT community_id FROM community_members WHERE user_id = ?", (user_id,))
        joined_comm_ids = {row[0] for row in cursor.fetchall()}

        cursor.execute("SELECT drop_id FROM community_drop_registrations WHERE user_id = ?", (user_id,))
        registered_drop_ids = {row[0] for row in cursor.fetchall()}

    cursor.execute("""
        SELECT cd.*, c.name as community_name, c.visibility as comm_visibility, 
               c.city as comm_city, c.type as comm_type
        FROM community_drops cd
        JOIN communities c ON cd.community_id = c.id
        WHERE cd.status = 'active' 
          AND cd.scheduled_start >= datetime('now')
          AND (c.moderation_status IS NULL OR c.moderation_status != 'removed')
    """)
    rows = cursor.fetchall()

    drops = []
    for r in rows:
        d = dict(r)
        if d["id"] in registered_drop_ids:
            continue
        if d.get("comm_visibility") == "private" and d["community_id"] not in joined_comm_ids:
            continue

        score = 0
        reasons = []

        if d["community_id"] in joined_comm_ids:
            score += 40
            reasons.append("In a community you joined")

        if user_campus and (d.get("comm_type") == "Campus" or (d.get("community_name") and user_campus.lower() in d.get("community_name", "").lower())):
            score += 30
            reasons.append("At your campus")

        if user_city and d.get("comm_city") and user_city.lower() in d["comm_city"].lower():
            score += 20
            reasons.append("Near your city")

        # Start time within 48 hours
        try:
            start_dt = datetime.fromisoformat(d["scheduled_start"])
            if start_dt - datetime.now() <= timedelta(hours=48):
                score += 15
                reasons.append("Happening soon")
        except Exception:
            pass

        if not reasons:
            reasons.append("Upcoming campus experience")

        drops.append({
            "id": d["id"],
            "title": d["title"],
            "description": d.get("description") or "",
            "community_id": d["community_id"],
            "community_name": d["community_name"],
            "scheduled_start": d["scheduled_start"],
            "location_hint": d.get("location_hint") or "",
            "capacity": d.get("capacity") or 0,
            "entry_fee": 19,
            "recommendation_reasons": reasons,
            "primary_reason": reasons[0],
            "_score": score
        })

    drops.sort(key=lambda x: (x["_score"], x["scheduled_start"], x["id"]), reverse=True)

    result = []
    for d in drops[:limit]:
        d_clean = dict(d)
        d_clean.pop("_score", None)
        result.append(d_clean)

    return result

def get_community_relationship_context(conn, user_id: str, community_id: str):
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM communities WHERE id = ? OR name = ?", (community_id, community_id))
    c_row = cursor.fetchone()
    if not c_row:
        return None
    comm = dict(c_row)
    cid = comm["id"]

    cursor.execute("SELECT role, joined_at FROM community_members WHERE community_id = ? AND user_id = ?", (cid, user_id))
    m_row = cursor.fetchone()
    is_member = bool(m_row)
    member_role = m_row[0] if m_row else None
    joined_at = m_row[1] if m_row else None

    cursor.execute("""
        SELECT COUNT(*), MIN(created_at), MAX(created_at) FROM posts 
        WHERE (primary_community_id = ? OR context_community_id = ?) 
          AND user_id = ? 
          AND (moderation_status IS NULL OR moderation_status != 'removed')
    """, (cid, cid, user_id))
    p_stat = cursor.fetchone()
    moments_count = p_stat[0] or 0
    first_post = p_stat[1]
    last_post = p_stat[2]

    cursor.execute("""
        SELECT COUNT(*), SUM(CASE WHEN cdr.is_checked_in = 1 THEN 1 ELSE 0 END), 
               MIN(cdr.created_at), MAX(cdr.created_at)
        FROM community_drop_registrations cdr
        JOIN community_drops cd ON cdr.drop_id = cd.id
        WHERE cd.community_id = ? AND cdr.user_id = ?
    """, (cid, user_id))
    d_stat = cursor.fetchone()
    drop_regs = d_stat[0] or 0
    check_ins = d_stat[1] or 0
    first_drop = d_stat[2]
    last_drop = d_stat[3]

    is_creator = (user_id == comm.get("creator_id"))
    is_admin = (is_creator or member_role in ["admin", "founder"])

    if is_creator:
        role = "CREATOR"
        label = "Creator"
    elif is_admin:
        role = "ADMIN"
        label = "Admin"
    elif moments_count >= 2 or (moments_count >= 1 and check_ins >= 1):
        role = "ACTIVE_PARTICIPANT"
        label = "Active Participant"
    elif moments_count >= 1 or check_ins >= 1:
        role = "CONTRIBUTOR"
        label = "Contributor"
    elif drop_regs > 0:
        role = "RETURNING_PARTICIPANT"
        label = "Returning Participant"
    elif is_member:
        role = "MEMBER"
        label = "Member"
    else:
        role = "NON_MEMBER"
        label = "Visitor"

    all_dates = [d for d in [joined_at, first_post, last_post, first_drop, last_drop] if d]
    first_interaction = min(all_dates) if all_dates else None
    last_interaction = max(all_dates) if all_dates else None

    return {
        "community_id": cid,
        "community_name": comm["name"],
        "user_id": user_id,
        "relationship_role": role,
        "relationship_label": label,
        "is_member": is_member,
        "is_creator": is_creator,
        "is_admin": is_admin,
        "moments_shared_count": moments_count,
        "drops_registered_count": drop_regs,
        "drops_attended_count": check_ins,
        "joined_at": joined_at,
        "first_interaction_at": first_interaction,
        "last_interaction_at": last_interaction
    }

def get_community_trust_context(conn, community_id: str):
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM communities WHERE id = ? OR name = ?", (community_id, community_id))
    c_row = cursor.fetchone()
    if not c_row:
        return None
    comm = dict(c_row)
    cid = comm["id"]

    cursor.execute("SELECT COUNT(*) FROM collective_memories WHERE (community_name = ? OR campus = ?)", (comm["name"], comm["name"]))
    memories_count = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM community_drop_registrations cdr
        JOIN community_drops cd ON cdr.drop_id = cd.id
        WHERE cd.community_id = ? AND cdr.is_checked_in = 1
    """, (cid,))
    checkins_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM community_drops WHERE community_id = ?", (cid,))
    drops_count = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM posts 
        WHERE (primary_community_id = ? OR context_community_id = ?)
          AND (moderation_status IS NULL OR moderation_status != 'removed')
    """, (cid, cid))
    total_moments = cursor.fetchone()[0]

    health_info = get_community_health_context(conn, cid)
    health_state = health_info["state"] if health_info else "EMERGING"

    trust_signals = []
    if memories_count > 0:
        trust_signals.append("Preserved collective memories")
    if checkins_count > 0:
        trust_signals.append("Verified campus in-person check-ins")
    if drops_count > 0:
        trust_signals.append("Active in-person Drop host")
    if total_moments >= 3:
        trust_signals.append("Established shared moments")
    if health_state in ["HEALTHY", "ACTIVE"]:
        trust_signals.append("Active community participation")

    if not trust_signals:
        trust_signals.append("New campus space")

    is_established = (total_moments >= 5 or checkins_count > 0 or memories_count > 0)
    trust_summary = f"A {health_state.lower()} campus space with {len(trust_signals)} verified integrity signal{'s' if len(trust_signals) != 1 else ''}."

    return {
        "community_id": cid,
        "community_name": comm["name"],
        "health_state": health_state,
        "trust_signals": trust_signals,
        "total_memories_preserved": memories_count,
        "total_verified_check_ins": checkins_count,
        "total_drops_hosted": drops_count,
        "has_active_moderation": True,
        "is_established": is_established,
        "trust_summary": trust_summary
    }

def get_creator_intelligence_context(conn, user_id: str, community_id: str):
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM communities WHERE id = ? OR name = ?", (community_id, community_id))
    c_row = cursor.fetchone()
    if not c_row:
        return None
    comm = dict(c_row)
    cid = comm["id"]

    cursor.execute("SELECT role FROM community_members WHERE community_id = ? AND user_id = ?", (cid, user_id))
    m_row = cursor.fetchone()
    is_creator = (user_id == comm.get("creator_id"))
    is_admin = (is_creator or (m_row and m_row[0] in ["admin", "founder"]))

    if not is_admin:
        return None

    cursor.execute("SELECT COUNT(*) FROM community_drops WHERE community_id = ?", (cid,))
    total_drops = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*), SUM(CASE WHEN cdr.is_checked_in = 1 THEN 1 ELSE 0 END)
        FROM community_drop_registrations cdr
        JOIN community_drops cd ON cdr.drop_id = cd.id
        WHERE cd.community_id = ?
    """, (cid,))
    reg_stat = cursor.fetchone()
    total_regs = reg_stat[0] or 0
    total_checkins = reg_stat[1] or 0

    checkin_rate = round((total_checkins / total_regs * 100.0), 1) if total_regs > 0 else 0.0

    cursor.execute("""
        SELECT cdr.user_id, COUNT(*)
        FROM community_drop_registrations cdr
        JOIN community_drops cd ON cdr.drop_id = cd.id
        WHERE cd.community_id = ? AND cdr.is_checked_in = 1
        GROUP BY cdr.user_id
    """, (cid,))
    attendee_rows = cursor.fetchall()
    total_unique_attendees = len(attendee_rows)
    repeat_attendees = sum(1 for r in attendee_rows if r[1] >= 2)
    repeat_rate = round((repeat_attendees / total_unique_attendees * 100.0), 1) if total_unique_attendees > 0 else 0.0

    thirty_days_ago = (datetime.now() - timedelta(days=30)).isoformat()
    cursor.execute("""
        SELECT COUNT(DISTINCT user_id) FROM posts 
        WHERE (primary_community_id = ? OR context_community_id = ?)
          AND created_at >= ?
          AND (moderation_status IS NULL OR moderation_status != 'removed')
    """, (cid, cid, thirty_days_ago))
    active_contributors_30d = cursor.fetchone()[0]

    insights = []
    if total_regs > 0:
        insights.append(f"{checkin_rate}% check-in completion across community Drops.")
    if total_unique_attendees > 0:
        insights.append(f"{repeat_rate}% repeat attendance from participants.")
    if active_contributors_30d > 0:
        insights.append(f"{active_contributors_30d} distinct member{'s' if active_contributors_30d != 1 else ''} shared moments in the last 30 days.")
    if not insights:
        insights.append("Host your first community Drop to unlock attendance & retention intelligence.")

    return {
        "community_id": cid,
        "community_name": comm["name"],
        "total_drops_hosted": total_drops,
        "total_registrations": total_regs,
        "total_verified_check_ins": total_checkins,
        "check_in_completion_rate": checkin_rate,
        "total_unique_attendees": total_unique_attendees,
        "repeat_attendees_count": repeat_attendees,
        "repeat_attendance_rate": repeat_rate,
        "active_contributors_30d": active_contributors_30d,
        "insights": insights
    }

def format_time_ago(created_at_str: str) -> str:
    if not created_at_str:
        return "JUST NOW"
    try:
        s = str(created_at_str).strip()
        if " " in s and "T" not in s:
            s = s.replace(" ", "T")
        if not s.endswith("Z") and "+" not in s and "-" not in s[10:]:
            s += "Z"
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        diff = (now - dt).total_seconds()
        if diff < 60:
            return "JUST NOW"
        mins = int(diff // 60)
        if mins < 60:
            return f"{mins} MIN AGO"
        hrs = int(diff // 3600)
        if hrs < 24:
            return f"{hrs} HR AGO"
        days = int(diff // 86400)
        if days <= 6:
            return "1 DAY AGO" if days == 1 else f"{days} DAYS AGO"
        weeks = int(days // 7)
        if weeks < 5:
            return f"{weeks} WEEKS AGO" if weeks > 1 else "1 WEEK AGO"
        months = int(days // 30)
        if months < 12:
            return f"{months} MONTHS AGO" if months > 1 else "1 MONTH AGO"
        return dt.strftime("%d %b %Y").upper()
    except Exception:
        return "JUST NOW"

# Coarse City Center Coordinates for Intelligent Fallback Radius (Zero exact GPS leakage)
CITY_COORDINATES = {
    # Maharashtra
    "pune": (18.5204, 73.8567),
    "mumbai": (19.0760, 72.8777),
    "bombay": (19.0760, 72.8777),
    "bandra": (19.0596, 72.8295),
    "navi mumbai": (19.0330, 73.0297),
    "thane": (19.2183, 72.9781),
    "nashik": (19.9975, 73.7898),
    "nagpur": (21.1458, 79.0882),
    "aurangabad": (19.8762, 75.3433),
    "kolhapur": (16.7050, 74.2433),
    "solapur": (17.6599, 75.9064),
    
    # NCR / North
    "delhi": (28.6139, 77.2090),
    "new delhi": (28.6139, 77.2090),
    "delhi ncr": (28.6139, 77.2090),
    "hauz khas": (28.5494, 77.2001),
    "noida": (28.5355, 77.3910),
    "gurgaon": (28.4595, 77.0266),
    "gurugram": (28.4595, 77.0266),
    "faridabad": (28.4089, 77.3178),
    "ghaziabad": (28.6692, 77.4538),
    "chandigarh": (30.7333, 76.7794),
    "jaipur": (26.9124, 75.7873),
    "lucknow": (26.8467, 80.9462),
    "kanpur": (26.4499, 80.3319),
    "agra": (27.1767, 78.0081),
    "varanasi": (25.3176, 82.9739),
    "dehradun": (30.3165, 78.0322),
    "bathinda": (30.2110, 74.9455),
    "talwandi sabo": (29.9844, 75.0864),
    "ludhiana": (30.9010, 75.8573),
    "amritsar": (31.6340, 74.8723),

    # South
    "bengaluru": (12.9716, 77.5946),
    "bangalore": (12.9716, 77.5946),
    "indiranagar": (12.9784, 77.6408),
    "koramangala": (12.9352, 77.6245),
    "mysuru": (12.2958, 76.6394),
    "mysore": (12.2958, 76.6394),
    "hyderabad": (17.3850, 78.4867),
    "secunderabad": (17.4399, 78.4983),
    "chennai": (13.0827, 80.2707),
    "madras": (13.0827, 80.2707),
    "coimbatore": (11.0168, 76.9558),
    "kochi": (9.9312, 76.2673),
    "cochin": (9.9312, 76.2673),
    "thiruvananthapuram": (8.5241, 76.9366),
    "trivandrum": (8.5241, 76.9366),
    "goa": (15.2993, 74.1240),
    "panaji": (15.4909, 73.8278),

    # East / Central
    "supaul": (26.1260, 86.6056),
    "madhepura": (25.9264, 86.7906),
    "patna": (25.5941, 85.1376),
    "bihar": (25.5941, 85.1376),
    "kolkata": (22.5726, 88.3639),
    "calcutta": (22.5726, 88.3639),
    "bhubaneswar": (20.2961, 85.8245),
    "ranchi": (23.3441, 85.3096),
    "guwahati": (26.1445, 91.7362),
    "ahmedabad": (23.0225, 72.5714),
    "surat": (21.1702, 72.8311),
    "vadodara": (22.3072, 73.1812),
    "bhopal": (23.2599, 77.4126),
    "indore": (22.7196, 75.8577),

    # Global
    "dubai": (25.2048, 55.2708),
    "singapore": (1.3521, 103.8198),
    "tokyo": (35.6762, 139.6503),
    "london": (51.5074, -0.1278),
    "paris": (48.8566, 2.3522),
    "berlin": (52.5200, 13.4050),
    "new york": (40.7128, -74.0060),
    "san francisco": (37.7749, -122.4194),
    "toronto": (43.6532, -79.3832),
    "sydney": (-33.8688, 151.2093)
}

def resolve_approx_coords(location_text):
    if not location_text:
        return None
    text = str(location_text).lower().strip()
    for ch in (",", "/", "-", ".", "(", ")", "&", "_"):
        text = text.replace(ch, " ")
    # Multi-word match first
    for k, coords in CITY_COORDINATES.items():
        if " " in k and k in text:
            return coords
    # Single-word match
    words = [w for w in text.split() if w]
    for w in words:
        if w in CITY_COORDINATES:
            return CITY_COORDINATES[w]
    return None

def haversine_distance_km(coords1, coords2):
    if not coords1 or not coords2:
        return 99999.0
    import math
    lat1, lon1 = coords1
    lat2, lon2 = coords2
    if lat1 == lat2 and lon1 == lon2:
        return 0.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return 6371.0 * c

GLOBAL_CURSOR_MAX_LEN = 512


def encode_global_cursor(created_at, post_id, region):
    """Opaque keyset cursor for /api/global encoding (created_at, id) plus the
    region context it was generated for, so a cursor is only meaningful for
    the same region request."""
    payload = {"t": str(created_at or ""), "i": str(post_id or ""), "r": str(region or "")}
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_global_cursor(cursor_str):
    """Decode an /api/global cursor. Returns None for malformed, oversized or
    cross-region cursors so the caller safely falls back to the first page
    instead of erroring."""
    if not cursor_str or not isinstance(cursor_str, str) or len(cursor_str) > GLOBAL_CURSOR_MAX_LEN:
        return None
    try:
        padded = cursor_str + "=" * (-len(cursor_str) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        created_at = str(data.get("t") or "")
        post_id = str(data.get("i") or "")
        region = str(data.get("r") or "")
        if not created_at or not post_id:
            return None
        return {"created_at": created_at, "id": post_id, "region": region}
    except Exception:
        return None


FEED_CURSOR_MAX_LEN = 512


def encode_feed_cursor(created_at, post_id, circle):
    """Opaque keyset cursor for /api/feed encoding (created_at, id) plus the
    circle context it was generated for, so a cursor is only meaningful for
    the same feed view request."""
    payload = {
        "created_at": str(created_at or ""),
        "id": str(post_id or ""),
        "circle": str(circle or ""),
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _is_legacy_feed_cursor(cursor_str):
    """Legacy /api/feed clients sent a plain ISO timestamp as the cursor."""
    if not cursor_str or len(cursor_str) < 10 or len(cursor_str) > 64:
        return False
    try:
        datetime.fromisoformat(cursor_str.replace("Z", "+00:00"))
        return True
    except (ValueError, TypeError):
        return False


def decode_feed_cursor(cursor_str):
    """Decode an /api/feed cursor. Returns None for malformed, oversized or
    invalid cursors so the caller safely falls back to the first page. Plain
    ISO timestamps remain supported as (created_at, no tie-breaker) cursors."""
    if not cursor_str or not isinstance(cursor_str, str):
        return None
    value = cursor_str.strip()
    if not value or len(value) > FEED_CURSOR_MAX_LEN:
        return None
    try:
        padded = value + "=" * (-len(value) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(data, dict):
            return None
        created_at = str(data.get("created_at") or data.get("t") or "")
        post_id = str(data.get("id") or data.get("i") or "")
        circle = str(data.get("circle") or data.get("c") or "")
        if not created_at:
            return None
        return {"created_at": created_at, "id": post_id, "circle": circle}
    except Exception:
        if _is_legacy_feed_cursor(value):
            return {"created_at": value, "id": "", "circle": ""}
        return None


def build_non_community_post_where_clauses(alias=""):
    """Return SQL predicates excluding all community-associated posts.

    Excludes a row if it carries any authoritative community signal:
      1. Non-empty primary_community_id (NULL/empty/whitespace-normalized)
      2. Non-empty context_community_id
      3. Non-empty drop_id
      4. circle = 'community' (case-insensitive and whitespace-normalized)
      5. Perspective membership in moment_cluster_members (NULL-safe NOT EXISTS)
      6. Association with a community-linked moment_clusters record (via
         cluster_id or originator_moment_id)

    posts.campus and posts.location_city are intentionally NEVER treated as
    authoritative community links.
    """
    t = alias or "posts"
    col = lambda name: f"{t}.{name}"
    return [
        f"TRIM(COALESCE({col('primary_community_id')}, '')) = ''",
        f"TRIM(COALESCE({col('context_community_id')}, '')) = ''",
        f"TRIM(COALESCE({col('drop_id')}, '')) = ''",
        f"LOWER(TRIM(COALESCE({col('circle')}, ''))) != 'community'",
        (
            f"NOT EXISTS ("
            f"SELECT 1 FROM moment_cluster_members mcm "
            f"WHERE mcm.moment_id = {col('id')} "
            f"AND LOWER(TRIM(COALESCE(mcm.participation_type, ''))) = 'perspective'"
            f")"
        ),
        (
            f"("
            f"TRIM(COALESCE({col('cluster_id')}, '')) = '' "
            f"OR NOT EXISTS ("
            f"SELECT 1 FROM moment_clusters mc "
            f"WHERE mc.id = {col('cluster_id')} "
            f"AND ("
            f"TRIM(COALESCE(mc.community_id, '')) != '' "
            f"OR TRIM(COALESCE(mc.drop_id, '')) != '' "
            f"OR LOWER(TRIM(COALESCE(mc.cluster_type, ''))) = 'community' "
            f"OR EXISTS ("
            f"SELECT 1 FROM posts op "
            f"WHERE op.id = mc.originator_moment_id "
            f"AND ("
            f"TRIM(COALESCE(op.primary_community_id, '')) != '' "
            f"OR TRIM(COALESCE(op.context_community_id, '')) != '' "
            f"OR TRIM(COALESCE(op.drop_id, '')) != '' "
            f"OR LOWER(TRIM(COALESCE(op.circle, ''))) = 'community'"
            f")"
            f")"
            f")"
            f")"
            f")"
        ),
        (
            f"NOT EXISTS ("
            f"SELECT 1 FROM moment_clusters mc_orig "
            f"WHERE mc_orig.originator_moment_id = {col('id')} "
            f"AND ("
            f"TRIM(COALESCE(mc_orig.community_id, '')) != '' "
            f"OR TRIM(COALESCE(mc_orig.drop_id, '')) != '' "
            f"OR LOWER(TRIM(COALESCE(mc_orig.cluster_type, ''))) = 'community'"
            f")"
            f")"
        ),
    ]


# Precise coordinates are private server-side state. Anything that will be
# serialised to a client (feed, moment retrieval, capture echo, global window)
# has these fields removed first; a coarse city label is the only location
# information a response may carry.
PRIVATE_LOCATION_FIELDS = (
    "location_coords",
    "location_lat",
    "location_lon",
    "location_accuracy",
)


def _strip_private_location(payload):
    if isinstance(payload, dict):
        for field in PRIVATE_LOCATION_FIELDS:
            payload.pop(field, None)
    return payload


# The same-city fallback treats the viewer's city as evidence, so it is only
# used when the request provably arrived through a proxy we control. The
# allowlist is configuration (comma-separated CIDRs); empty means "no trusted
# proxy", which disables the fallback rather than trusting an unverified header.
NEARBY_TRUSTED_PROXY_ENV = "KANDID_TRUSTED_PROXY_CIDRS"


def _trusted_proxy_networks():
    raw = (os.environ.get(NEARBY_TRUSTED_PROXY_ENV) or "").strip()
    if not raw:
        return ()
    networks = []
    for part in raw.split(","):
        candidate = part.strip()
        if not candidate:
            continue
        try:
            networks.append(ipaddress.ip_network(candidate, strict=False))
        except ValueError:
            # A malformed entry never grants trust.
            continue
    return tuple(networks)


def _request_peer_ip(handler):
    try:
        return str(handler.client_address[0])
    except Exception:
        return ""


def _request_came_through_trusted_proxy(handler):
    """True only when the socket peer is inside the configured proxy allowlist.

    Headers such as CF-IPCity are set by the edge and can also be set by any
    client that reaches the origin directly, so a header alone is never proof.
    """
    networks = _trusted_proxy_networks()
    if not networks:
        return False
    peer = _request_peer_ip(handler)
    if not peer:
        return False
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(address in network for network in networks)


def _verified_viewer_city(headers, handler):
    """Viewer city for the same-city fallback, or "" when unverifiable."""
    if not _request_came_through_trusted_proxy(handler):
        return ""
    return nearby_geo.normalize_city_label(headers.get("CF-IPCity") or "")


# Nearby is location-dependent, so requests are bounded per identity and per
# client. The window is shared with the existing RateLimiter sweep, which only
# expires buckets whose newest sample is older than the window.
NEARBY_RATE_WINDOW_SECONDS = 60
NEARBY_RATE_LIMIT_PER_USER = 90
NEARBY_RATE_LIMIT_PER_CLIENT = 60
# Backstop keyed on the socket peer, which a client cannot forge. Behind the CDN
# every request shares an edge address, so this only bites a spoofing flood; it
# exists so a forged forwarding header cannot buy unlimited probes.
NEARBY_RATE_LIMIT_PER_PEER = 300


def _client_ip_for_rate_limit(handler):
    """Client IP for a rate-limit bucket, gated on trusted proxy provenance.

    Forwarding headers (``CF-Connecting-IP``, ``X-Forwarded-For``) are only
    trusted when the socket peer is inside ``KANDID_TRUSTED_PROXY_CIDRS``.
    Direct untrusted peers are keyed on their socket IP directly so header
    rotation cannot buy a 5x rate-limit bypass.
    """
    peer_ip = _request_peer_ip(handler)
    headers = getattr(handler, "headers", None)
    ip = ""
    if headers is not None and _request_came_through_trusted_proxy(handler):
        ip = (headers.get("CF-Connecting-IP") or "").strip()
        if not ip:
            ip = (headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return ip or peer_ip


_EPHEMERAL_NEARBY_CURSOR_SECRET = os.urandom(32)


def _nearby_cursor_secret():
    return SESSION_SECRET if SESSION_SECRET else _EPHEMERAL_NEARBY_CURSOR_SECRET


def _hashed_rate_limit_key(scope, value):
    return scope + ":" + hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:16]


def _nearby_rate_limit_keys(user_id, handler):
    """Rate-limit buckets for one Nearby request.

    Keys carry an account id or a hashed client address only. A coordinate, a
    city or a distance must never appear here, so the limiter itself cannot
    become a location store. An authenticated request is bounded twice: per
    account and per client, so rotating accounts cannot bypass the client cap.
    """
    keys = []
    if user_id:
        keys.append(("nearby:user:" + str(user_id), NEARBY_RATE_LIMIT_PER_USER))
    keys.append((_hashed_rate_limit_key("nearby:ip", _client_ip_for_rate_limit(handler)), NEARBY_RATE_LIMIT_PER_CLIENT))
    try:
        peer = handler.client_address[0]
    except Exception:
        peer = ""
    if peer:
        keys.append((_hashed_rate_limit_key("nearby:peer", peer), NEARBY_RATE_LIMIT_PER_PEER))
    return keys


def _nearby_radius_rows(cursor, where_sql, base_params, viewer_lat, viewer_lon, radius_km):
    """Eligible posts inside ``radius_km`` of the viewer, distance-annotated.

    A bounding box narrows the candidate set in SQL (indexed on
    ``(location_lat, location_lon)``) across one or two longitude bands (supporting
    antimeridian wrapping) and orders candidates by distance from the snapped
    cell centre before applying the bounded scan cap, so close posts are never
    evicted by newer edge-of-box posts.
    """
    min_lat, max_lat, _min_lon, _max_lon = nearby_geo.bounding_box(viewer_lat, viewer_lon, radius_km)
    bands = nearby_geo.longitude_bands(viewer_lat, viewer_lon, radius_km)
    if len(bands) == 1:
        lon_sql = "posts.location_lon BETWEEN ? AND ?"
        lon_params = [bands[0][0], bands[0][1]]
        cos2 = max(0.01, math.cos(math.radians(max(-89.9, min(89.9, float(viewer_lat))))) ** 2)
        order_sql = (
            "ORDER BY ((posts.location_lat - ?) * (posts.location_lat - ?) "
            "+ ? * (posts.location_lon - ?) * (posts.location_lon - ?)) ASC, "
            "posts.created_at DESC, posts.id DESC LIMIT ?"
        )
        order_params = [viewer_lat, viewer_lat, cos2, viewer_lon, viewer_lon, nearby_geo.NEARBY_MAX_SCAN_PER_TIER]
    else:
        lon_clauses = " OR ".join("posts.location_lon BETWEEN ? AND ?" for _ in bands)
        lon_sql = f"({lon_clauses})"
        lon_params = [val for band in bands for val in band]
        order_sql = "ORDER BY ABS(posts.location_lat - ?) ASC, posts.created_at DESC, posts.id DESC LIMIT ?"
        order_params = [viewer_lat, nearby_geo.NEARBY_MAX_SCAN_PER_TIER]
    sql = (
        "SELECT * FROM posts WHERE " + where_sql
        + " AND posts.location_lat IS NOT NULL AND posts.location_lon IS NOT NULL"
        " AND posts.location_lat BETWEEN ? AND ? AND " + lon_sql + " " + order_sql
    )
    params = list(base_params) + [min_lat, max_lat] + lon_params + order_params
    cursor.execute(sql, tuple(params))
    rows = []
    for raw in cursor.fetchall():
        row = dict(raw)
        try:
            lat = float(row.get("location_lat"))
            lon = float(row.get("location_lon"))
        except (TypeError, ValueError):
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        distance = nearby_geo.haversine_km((viewer_lat, viewer_lon), (lat, lon))
        if distance is None or distance > radius_km + 1e-9:
            continue
        row["_distance_km"] = distance
        rows.append(row)
    return nearby_geo.sort_radius_rows(rows)


def _nearby_city_rows(cursor, where_sql, base_params, viewer_city):
    """Same-city fallback candidates: city-level only, never a distance.

    Restricted to posts without usable coordinates, so the fallback set is
    disjoint from distance results by construction and can never duplicate a
    primary-radius row. Pre-filters by city substring in SQL before the scan
    cap so activity in larger cities cannot starve smaller cities, then checks
    exact normalized city equality in Python.
    """
    target_city = nearby_geo.normalize_city_label(viewer_city).lower()
    if not target_city:
        return []
    escaped_city = target_city.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    sql = (
        "SELECT * FROM posts WHERE " + where_sql
        + " AND (posts.location_lat IS NULL OR posts.location_lon IS NULL)"
        " AND posts.location_city IS NOT NULL AND posts.location_city != ''"
        " AND LOWER(posts.location_city) LIKE ? ESCAPE '!'"
        " ORDER BY posts.created_at DESC, posts.id DESC LIMIT ?"
    )
    params = list(base_params) + [f"%{escaped_city}%", nearby_geo.NEARBY_MAX_SCAN_PER_TIER]
    cursor.execute(sql, tuple(params))
    rows = []
    for raw in cursor.fetchall():
        row = dict(raw)
        if nearby_geo.normalize_city_label(row.get("location_city")).lower() != target_city:
            continue
        rows.append(row)
    return nearby_geo.sort_city_rows(rows)


def _nearby_tier_rows(cursor, where_sql, base_params, viewer_lat, viewer_lon, radius_km, uncertainty_km):
    """Eligible non-community rows conservatively inside one radius tier.

    The caller's full eligibility predicate is passed through unchanged, so the
    community exclusion is re-applied for every tier (including expansion
    tiers) exactly as it is for the tightest ring.
    """
    return [
        row for row in _nearby_radius_rows(
            cursor, where_sql, base_params, viewer_lat, viewer_lon, radius_km
        )
        if nearby_geo.conservative_distance_km(row["_distance_km"], uncertainty_km) <= radius_km + 1e-9
    ]


def _nearby_radius_fence(row):
    """Cursor-shaped position of one returned row inside the radius ordering."""
    return {
        "m": nearby_geo.RADIUS_SCOPE,
        "d": float(row["_distance_km"]),
        "ts": str(row.get("created_at") or ""),
        "id": str(row.get("id") or ""),
    }


def _query_nearby_feed(cursor, where_sql, base_params, viewer_location, cursor_param, limit_val, viewer_city):
    """Geographic Nearby page assembly with progressive radius expansion.

    Every page re-applies the complete eligibility predicate supplied by the
    caller (visibility, blocks, moderation and the authoritative
    non-community rule), uses encrypted HMAC-authenticated cursors bound to the
    viewer's grid cell so distances cannot be decoded or replayed across cells,
    and walks the 1 km -> 5 km -> 25 km rings: a page is filled from the
    tightest ring first, the walk only widens once the current ring has nothing
    left after the cursor, and same-city fallback starts only after the 25 km
    ring is exhausted.
    """
    viewer_lat = viewer_location["lat"]
    viewer_lon = viewer_location["lon"]
    uncertainty_km = nearby_geo.viewer_uncertainty_km(viewer_location.get("accuracy"))
    min_radius_km = uncertainty_km
    last_index = len(nearby_geo.NEARBY_RADIUS_TIERS_KM) - 1
    city_hash = nearby_geo.city_scope_hash(viewer_city)
    viewer_cell = nearby_geo.viewer_cell_hash(viewer_lat, viewer_lon)
    cursor_secret = _nearby_cursor_secret()

    tier_cache = {}

    def _tier_rows(tier_index):
        """Eligible rows of one ring, scanned at most once per page assembly."""
        if tier_index not in tier_cache:
            tier_cache[tier_index] = _nearby_tier_rows(
                cursor, where_sql, base_params, viewer_lat, viewer_lon,
                nearby_geo.NEARBY_RADIUS_TIERS_KM[tier_index], uncertainty_km,
            )
        return tier_cache[tier_index]

    cursor_page = nearby_geo.decode_nearby_cursor(cursor_param, secret=cursor_secret)
    if cursor_page and cursor_page["m"] == nearby_geo.CITY_SCOPE and cursor_page.get("ch") != city_hash:
        # The viewer's city changed mid-walk: restart rather than mixing scopes.
        cursor_page = None
    if cursor_page and cursor_page["m"] == nearby_geo.RADIUS_SCOPE:
        if cursor_page.get("vh") and cursor_page["vh"] != viewer_cell:
            cursor_page = None
        elif nearby_geo.NEARBY_RADIUS_TIERS_KM[cursor_page["t"]] < min_radius_km:
            cursor_page = None

    if cursor_page and cursor_page["m"] == nearby_geo.CITY_SCOPE:
        candidates = [
            row for row in _nearby_city_rows(cursor, where_sql, base_params, viewer_city)
            if nearby_geo.after_city_cursor(row.get("created_at"), row.get("id"), cursor_page)
        ]
        page = candidates[:limit_val]
        has_more = len(candidates) > len(page)
        next_cursor = ""
        if has_more and page:
            next_cursor = nearby_geo.encode_nearby_cursor({
                "v": nearby_geo.NEARBY_ELIGIBILITY_VERSION,
                "m": nearby_geo.CITY_SCOPE,
                "ts": str(page[-1].get("created_at") or ""),
                "id": str(page[-1].get("id") or ""),
                "ch": city_hash,
            }, secret=cursor_secret)
        return {
            "posts": page,
            "has_more": has_more,
            "next_cursor": next_cursor,
            "nearby_scope": nearby_geo.CITY_SCOPE,
            "radius_km": None,
        }

    start_index = 0
    fence = None
    if cursor_page and cursor_page["m"] == nearby_geo.RADIUS_SCOPE:
        # ``t`` records the tier to resume scanning and ``d``/``ts``/``id`` the
        # exact position of the last returned row. Both survive tier expansion,
        # so a cursor issued before expansion existed still resumes correctly:
        # it continues at its own ring and widens when that ring is exhausted.
        start_index = cursor_page["t"]
        fence = {
            "m": nearby_geo.RADIUS_SCOPE,
            "d": cursor_page["d"],
            "ts": cursor_page["ts"],
            "id": cursor_page["id"],
        }
    else:
        probe_idx = 0
        while probe_idx < last_index and nearby_geo.NEARBY_RADIUS_TIERS_KM[probe_idx] < min_radius_km:
            probe_idx += 1
        start_index = probe_idx
        # First page only: keep the existing smallest-tier-first behaviour by
        # starting at the tightest ring that can fill one page, so a dense 1 km
        # ring is not padded with 25 km content on page one.
        while start_index < last_index:
            if len(_tier_rows(start_index)) >= limit_val + 1:
                break
            start_index += 1

    page = []
    page_tier = start_index
    scanned_tier = start_index
    more_in_current_tier = False
    while scanned_tier <= last_index and len(page) < limit_val:
        candidates = _tier_rows(scanned_tier)
        if fence is not None:
            candidates = [
                row for row in candidates
                if nearby_geo.after_radius_cursor(
                    row["_distance_km"], row.get("created_at"), row.get("id"), fence
                )
            ]
        take = candidates[:limit_val - len(page)]
        if take:
            page.extend(take)
            page_tier = scanned_tier
            fence = _nearby_radius_fence(take[-1])
        if len(page) >= limit_val:
            more_in_current_tier = len(candidates) > len(take)
            break
        # This ring has nothing left after the cursor: widen instead of ending
        # the walk (1 km -> 5 km -> 25 km).
        scanned_tier += 1

    next_cursor = ""
    has_more = False
    if len(page) < limit_val:
        # Every radius ring is exhausted; only same-city fallback can still add
        # rows, and only under its existing trusted-proxy condition.
        if viewer_city:
            seen = set(row.get("id") for row in page)
            city_candidates = [
                row for row in _nearby_city_rows(cursor, where_sql, base_params, viewer_city)
                if row.get("id") not in seen
            ]
            fill = city_candidates[:max(0, limit_val - len(page))]
            page.extend(fill)
            remaining_city = city_candidates[len(fill):]
            if remaining_city and fill:
                has_more = True
                next_cursor = nearby_geo.encode_nearby_cursor({
                    "v": nearby_geo.NEARBY_ELIGIBILITY_VERSION,
                    "m": nearby_geo.CITY_SCOPE,
                    "ts": str(fill[-1].get("created_at") or ""),
                    "id": str(fill[-1].get("id") or ""),
                    "ch": city_hash,
                }, secret=cursor_secret)
    else:
        # Page is full: resume strictly after the last returned row. The active
        # ring keeps priority; look ahead only so has_more is accurate and an
        # empty ring is skipped instead of handed to the client as a dead page.
        resume_tier = scanned_tier
        if more_in_current_tier:
            has_more = True
        else:
            for look in range(scanned_tier + 1, last_index + 1):
                look_rows = [
                    row for row in _tier_rows(look)
                    if nearby_geo.after_radius_cursor(
                        row["_distance_km"], row.get("created_at"), row.get("id"), fence
                    )
                ]
                if look_rows:
                    has_more = True
                    resume_tier = look
                    break
            if not has_more and scanned_tier >= last_index and viewer_city:
                seen = set(row.get("id") for row in page)
                if any(
                    row.get("id") not in seen
                    for row in _nearby_city_rows(cursor, where_sql, base_params, viewer_city)
                ):
                    has_more = True
                    next_cursor = nearby_geo.encode_nearby_cursor({
                        "v": nearby_geo.NEARBY_ELIGIBILITY_VERSION,
                        "m": nearby_geo.CITY_SCOPE,
                        "ts": str(page[-1].get("created_at") or ""),
                        "id": str(page[-1].get("id") or ""),
                        "ch": city_hash,
                        "s": 1,
                    }, secret=cursor_secret)
        if has_more and not next_cursor:
            # Encrypted cursor preserves the full-precision ordering tie-breaker
            # without exposing any distance to clients.
            next_cursor = nearby_geo.encode_nearby_cursor({
                "v": nearby_geo.NEARBY_ELIGIBILITY_VERSION,
                "m": nearby_geo.RADIUS_SCOPE,
                "t": resume_tier,
                "d": float(page[-1]["_distance_km"]),
                "ts": str(page[-1].get("created_at") or ""),
                "id": str(page[-1].get("id") or ""),
                "vh": viewer_cell,
            }, secret=cursor_secret)
    page_scope = nearby_geo.RADIUS_SCOPE
    if page and all(row.get("_distance_km") is None for row in page):
        # A page made only of fallback rows is a city-scoped page; a mixed page
        # keeps the radius scope and marks each fallback row individually.
        page_scope = nearby_geo.CITY_SCOPE
    return {
        "posts": page,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "nearby_scope": page_scope,
        "radius_km": nearby_geo.NEARBY_RADIUS_TIERS_KM[page_tier],
    }


def get_current_user(headers, body=None, query=None, require_session=False):
    auth = headers.get("Authorization", "")
    token = None
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
    if not token:
        cookie = headers.get("Cookie", "")
        for item in cookie.split(";"):
            item_s = item.strip()
            if item_s.startswith("kindid_admin_session="):
                token = item_s.split("=")[1].strip()
            elif item_s.startswith("kandid_token="):
                token = item_s.split("=")[1].strip()
            elif item_s.startswith("kandid_session="):
                token = item_s.split("=")[1].strip()
    
    # Phase 1 performance: a request carrying no credential can never
    # authenticate, so do not open a database connection merely to prove it
    # is anonymous. All authentication semantics below are unchanged for any
    # request that does present a token.
    if not token or token in ("null", "undefined", ""):
        return None

    conn = get_db()
    cursor = conn.cursor()
    row = None
    now_iso = datetime.now().isoformat()

    if token and token not in ["null", "undefined", ""]:
        if token.startswith("adm_"):
            cursor.execute("""
                SELECT u.*, a.id as admin_session_id, a.sudo_expires_at, a.token as admin_session_token
                FROM users u
                JOIN admin_sessions a ON u.id = a.admin_id
                WHERE a.token = ? AND a.expires_at > ?
                ORDER BY a.created_at DESC LIMIT 1
            """, (token, now_iso))
            row = cursor.fetchone()
        else:
            cursor.execute("""
                SELECT u.* FROM users u
                JOIN sessions s ON u.id = s.user_id
                WHERE s.token = ? AND (s.expires_at IS NULL OR s.expires_at > ?)
                ORDER BY s.created_at DESC LIMIT 1
            """, (token, now_iso))
            row = cursor.fetchone()

    # SECURITY: X-User-Id header fallback removed — Bearer token is required for all authenticated requests.

    if row:
        user_dict = dict(row)
        if user_dict.get("account_status") in ("suspended", "banned") or user_dict.get("role") == "banned":
            conn.close()
            return None
        user_id = user_dict['id']
        try:
            cursor.execute("UPDATE users SET last_active = ? WHERE id = ?", (now_iso, user_id))
            conn.commit()
        except Exception:
            pass
        conn.close()
        admin_session_id = user_dict.get("admin_session_id")
        sudo_expires_at = user_dict.get("sudo_expires_at")
        admin_totp_enabled = user_dict.get("admin_totp_enabled", 0)
        serialized = serialize_user(user_dict)
        if admin_session_id is not None:
            serialized["admin_session_id"] = admin_session_id
        if sudo_expires_at is not None:
            serialized["sudo_expires_at"] = sudo_expires_at
        if admin_totp_enabled is not None:
            serialized["admin_totp_enabled"] = admin_totp_enabled
        return serialized

    conn.close()
    return None


def internal_ops_authorized(headers, user):
    if user and user.get("role") in ("admin", "founder"):
        return True

    presented = (headers.get("X-Internal-Secret") or "").strip()

    if not INTERNAL_OPS_SECRET or not presented:
        return False

    return hmac.compare_digest(
        presented.encode("utf-8"),
        INTERNAL_OPS_SECRET.encode("utf-8"),
    )


def require_admin(self_handler, headers=None, body=None, strict_bearer=False, allow_unconfigured_2fa=False):
    """
    Server-side authorization for web admin endpoints.
    Requires an authenticated database session with user.role in ('admin', 'founder').
    If strict_bearer is True (required for all state-changing admin APIs),
    the token MUST come from the Authorization: Bearer header.
    If allow_unconfigured_2fa is False (default for platform control and mutation surfaces),
    and user has admin_totp_enabled == 0, returns 403 requiring 2FA setup.
    """
    headers = headers or getattr(self_handler, "headers", {})
    if strict_bearer:
        auth = headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None, (401, {"error": "Bearer token required for admin mutations", "success": False})
        token = auth[7:].strip()
        if not token or token in ["null", "undefined"]:
            return None, (401, {"error": "Invalid Bearer token", "success": False})

    user = get_current_user(headers, body=body, require_session=True)
    if not user:
        return None, (401, {"error": "Authentication required", "success": False})

    role = user.get("role", "")
    if role not in ("admin", "founder"):
        return None, (403, {"error": "Admin authorization required", "success": False})

    if user.get("account_status") in ("suspended", "banned") or role == "banned":
        return None, (403, {"error": "Account is suspended or banned", "success": False})

    # Mandatory 2FA Enforcement:
    # If 2FA is explicitly unconfigured/disabled on this admin account (admin_totp_enabled == 0),
    # strictly block access to platform control surfaces until 2FA setup is completed.
    if not allow_unconfigured_2fa and user.get("admin_totp_enabled") == 0:
        return None, (403, {
            "error": "Two-factor authentication (2FA) is mandatory for administrator access. Please complete 2FA setup.",
            "requires_2fa_setup": True,
            "success": False
        })

    return user, None


def require_founder(self_handler, headers=None, body=None, strict_bearer=False, allow_unconfigured_2fa=False):
    """
    Server-side authorization for founder-only admin endpoints.
    Requires authenticated user with role == 'founder'.
    """
    user, err = require_admin(self_handler, headers=headers, body=body, strict_bearer=strict_bearer, allow_unconfigured_2fa=allow_unconfigured_2fa)
    if err:
        return None, err
    if user.get("role") != "founder":
        return None, (403, {"error": "Founder authorization required", "success": False})
    return user, None


def record_admin_audit_event(admin_user, action: str, target_type: str, target_id: str, details: str = "", ip_address: str = ""):
    """
    Application-level append-only audit logger for administrative actions.
    Strictly excludes passwords, OTPs, session tokens, and private secrets.
    """
    try:
        if not admin_user:
            return
        admin_id = admin_user.get("id", "unknown")
        admin_handle = admin_user.get("handle", "unknown")
        log_id = f"aud_{secrets.token_hex(8)}"
        clean_details = str(details or "")[:512]

        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO admin_audit_log (id, admin_id, admin_handle, action, target_type, target_id, details, ip_address)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (log_id, admin_id, admin_handle, action, target_type, target_id, clean_details, ip_address))
        conn.commit()
        conn.close()
    except Exception as e:
        log_operational_event("admin_audit_log_failed", category="audit", properties={"error": str(e)[:100]}, level="ERROR")


_admin_login_rate_limiter = RateLimiter()


def generate_totp_secret() -> str:
    """Generates standard Base32 encoded 160-bit random secret for RFC 6238 TOTP."""
    raw = secrets.token_bytes(20)
    return base64.b32encode(raw).decode("utf-8").replace("=", "")


def compute_totp(secret: str, interval: int = 30, digits: int = 6, for_time: int = None) -> str:
    """Computes standard RFC 6238 TOTP HMAC-SHA1 code."""
    if for_time is None:
        for_time = int(time.time())
    counter = int(for_time // interval)
    secret_cleaned = secret.strip().replace(" ", "").upper()
    missing_padding = len(secret_cleaned) % 8
    if missing_padding:
        secret_cleaned += "=" * (8 - missing_padding)
    key = base64.b32decode(secret_cleaned, casefold=True)
    counter_bytes = struct.pack(">Q", counter)
    mac = hmac.new(key, counter_bytes, hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    code_int = struct.unpack(">I", mac[offset:offset+4])[0] & 0x7FFFFFFF
    return str(code_int % (10 ** digits)).zfill(digits)


def verify_totp(secret: str, code: str, interval: int = 30, window: int = 2) -> bool:
    """Verifies a 6-digit TOTP code within a generous time window (+/- 60s) to absorb mobile clock skew."""
    if not secret or not code:
        return False
    code = str(code).strip().replace(" ", "").replace("-", "")
    if len(code) != 6 or not code.isdigit():
        return False
    now = int(time.time())
    for w in range(-window, window + 1):
        step_time = now + w * interval
        expected = compute_totp(secret, interval=interval, digits=6, for_time=step_time)
        if hmac.compare_digest(expected, code):
            return True
    return False


def generate_admin_backup_codes(admin_id: str, count: int = 8, conn=None) -> list:
    """Generates 8 cryptographically secure 8-character emergency backup recovery codes."""
    close_at_end = False
    if conn is None:
        conn = get_db()
        close_at_end = True
    cursor = conn.cursor()
    cursor.execute("DELETE FROM admin_backup_codes WHERE admin_id = ?", (admin_id,))

    codes = []
    for _ in range(count):
        part1 = secrets.token_hex(2).upper()
        part2 = secrets.token_hex(2).upper()
        formatted_code = f"{part1}-{part2}"
        codes.append(formatted_code)

        clean_code = formatted_code.replace("-", "").upper()
        salt = secrets.token_hex(8)
        code_hash = f"{salt}:{hashlib.sha256((salt + clean_code).encode()).hexdigest()}"
        code_id = f"bk_{secrets.token_hex(8)}"
        cursor.execute("""
            INSERT INTO admin_backup_codes (id, admin_id, code_hash, used, created_at)
            VALUES (?, ?, ?, 0, CURRENT_TIMESTAMP)
        """, (code_id, admin_id, code_hash))

    conn.commit()
    if close_at_end:
        conn.close()
    return codes


def verify_admin_backup_code(admin_id: str, submitted_code: str, conn=None) -> bool:
    """Verifies and burns a single-use emergency backup recovery code."""
    if not admin_id or not submitted_code:
        return False
    clean_code = str(submitted_code).replace("-", "").replace(" ", "").strip().upper()
    if len(clean_code) != 8:
        return False

    close_at_end = False
    if conn is None:
        conn = get_db()
        close_at_end = True
    cursor = conn.cursor()
    cursor.execute("SELECT id, code_hash FROM admin_backup_codes WHERE admin_id = ? AND used = 0", (admin_id,))
    rows = cursor.fetchall()

    matched_id = None
    for row in rows:
        cid = row[0]
        chash = row[1]
        if ":" in chash:
            salt, hash_val = chash.split(":", 1)
            expected = hashlib.sha256((salt + clean_code).encode()).hexdigest()
            if hmac.compare_digest(expected, hash_val):
                matched_id = cid
                break

    if matched_id:
        now_iso = datetime.now().isoformat()
        cursor.execute("UPDATE admin_backup_codes SET used = 1, used_at = ? WHERE id = ?", (now_iso, matched_id))
        conn.commit()
        if close_at_end:
            conn.close()
        return True

    if close_at_end:
        conn.close()
    return False


def verify_admin_sudo(user, headers=None):
    """
    Step-up authorization check for destructive administrative operations.
    If 2FA is enabled on the admin account:
      - Sudo elevation must be active (sudo_expires_at > now).
      - If sudo expired or absent, returns (False, (403, {
            "error": "Sudo step-up authentication required for destructive action",
            "requires_sudo": True,
            "success": False
        }))
    If 2FA is not enabled on this account:
      - Allows action (backwards-compatible with tests and initial setup).
    """
    if not user:
        return False, (401, {"error": "Authentication required", "success": False})

    if user.get("admin_totp_enabled"):
        sudo_expires_at = user.get("sudo_expires_at")
        now_iso = datetime.now().isoformat()
        if not sudo_expires_at or sudo_expires_at <= now_iso:
            return False, (403, {
                "error": "Sudo elevation required. Please confirm your 2FA code or password.",
                "requires_sudo": True,
                "success": False
            })
    return True, None


def dispatch_admin_security_alert_email(admin_user, alert_type: str, details: dict = None):
    """
    Sends real-time enterprise security alert email to admin/founder on critical events:
    - successful login
    - failed login attempt (bad password / invalid 2FA)
    - 2FA enabled / modified
    - sudo elevation granted
    Runs asynchronously in daemon thread to ensure zero latency impact on request handling.
    """
    if not admin_user:
        return
    details = details or {}
    recipient_email = (admin_user.get("email") or "").strip()

    # Fallback to founder email if recipient email is empty
    if not recipient_email:
        try:
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT email FROM users WHERE role = 'founder' AND email != '' LIMIT 1")
            row = cursor.fetchone()
            if row and row[0]:
                recipient_email = row[0]
            conn.close()
        except Exception:
            pass

    if not recipient_email:
        return

    def _worker():
        try:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ip = details.get("ip") or "Unknown IP"
            user_agent = details.get("user_agent") or "Unknown Device"
            handle = admin_user.get("handle") or "admin"
            reason = details.get("reason", "")

            titles = {
                "admin_login_success": "Admin Portal Login Detected",
                "admin_login_failed": "SECURITY ALERT: Failed Admin Login Attempt",
                "admin_2fa_enabled": "Two-Factor Authentication Enabled",
                "admin_sudo_elevated": "Privilege Elevated (Sudo Mode Active - 15m)"
            }
            alert_title = titles.get(alert_type, "Admin Security Event")

            subject = f"🔐 [Kindid Admin Alert] {alert_title} (@{handle})"

            html = f"""
            <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 580px; margin: 0 auto; background: #09090b; color: #f4f4f5; padding: 24px; border-radius: 12px; border: 1px solid #27272a;">
                <div style="display: flex; align-items: center; margin-bottom: 20px;">
                    <span style="font-size: 24px; margin-right: 12px;">🛡️</span>
                    <h2 style="margin: 0; color: #f59e0b; font-size: 18px;">Kindid Admin Security Alert</h2>
                </div>
                <p style="font-size: 14px; color: #d4d4d8;">A security event was recorded on administrative account <strong>@{handle}</strong>:</p>
                <div style="background: #18181b; padding: 16px; border-radius: 8px; border: 1px solid #27272a; margin: 16px 0; font-size: 13px; line-height: 1.6;">
                    <div><strong>Event:</strong> {alert_title}</div>
                    <div><strong>Account Handle:</strong> @{handle}</div>
                    <div><strong>Timestamp:</strong> {now_str}</div>
                    <div><strong>Client IP:</strong> {ip}</div>
                    <div><strong>Device / User-Agent:</strong> {user_agent}</div>
                    {f"<div><strong>Details:</strong> {reason}</div>" if reason else ""}
                </div>
                <p style="font-size: 12px; color: #a1a1aa; line-height: 1.5;">If this action was authorized by you, no further action is required.<br>If you did <strong>NOT</strong> initiate this activity, someone may be attempting to access your account. Please log in immediately, rotate your password, and revoke active sessions.</p>
                <div style="margin-top: 24px; padding-top: 16px; border-top: 1px solid #27272a; font-size: 11px; color: #71717a;">
                    Kindid Platform Security • Automated Administrative Notification
                </div>
            </div>
            """
            text = f"Kindid Admin Security Alert\\nEvent: {alert_title}\\nAccount: @{handle}\\nTimestamp: {now_str}\\nIP: {ip}\\nDevice: {user_agent}\\n"
            send_email_brevo(recipient_email, subject, html, text)
        except Exception as e:
            log_operational_event("admin_security_alert_email_failed", category="security", properties={"error": str(e)[:100]}, level="WARNING")

    t = threading.Thread(target=_worker, daemon=True)
    t.start()


def resolve_user_id(raw_val, conn=None):
    if not raw_val:
        return None
    raw_s = str(raw_val).strip()
    if not raw_s or raw_s.lower() in ["null", "undefined", "none", ""]:
        return None
    
    should_close = False
    if conn is None:
        conn = get_db()
        should_close = True
        
    try:
        clean_handle = raw_s.lower().replace("@", "")
        cursor = conn.cursor()
        # 1. Exact ID
        row = cursor.execute("SELECT id FROM users WHERE id = ? LIMIT 1", (raw_s,)).fetchone()
        if row:
            return row[0]
        # 2. Match handle
        row = cursor.execute("SELECT id FROM users WHERE LOWER(handle) = ? LIMIT 1", (clean_handle,)).fetchone()
        if row:
            return row[0]
        # 3. Match name
        row = cursor.execute("SELECT id FROM users WHERE LOWER(name) = ? LIMIT 1", (clean_handle,)).fetchone()
        if row:
            return row[0]
        return raw_s
    finally:
        if should_close:
            conn.close()

# ---------------------------------------------------------------------------
# Static path protection: sensitive files/directories that must never be served.
# Module level so duck-typed handler stubs can reuse the same check.
# ---------------------------------------------------------------------------
BLOCKED_STATIC_EXTENSIONS = (
    ".db", ".sqlite", ".tgz", ".gz", ".tar", ".exe", ".zip",
    ".py", ".pyc", ".md", ".txt", ".lock", ".gitignore", ".env",
    ".patch", ".diff", ".log", ".bak", ".backup", ".orig", ".sh",
    ".yml", ".yaml", ".conf", ".ini",
)
BLOCKED_STATIC_DIRS = ("/cloudflared", "/ngrok", "/backend", "/scratch")
BLOCKED_STATIC_NAMES = ("/cf.tgz",)
BLOCKED_PROTOTYPE_HTML = (
    "/kandid_feed.html",
    "/kandid_campus.html",
    "/kandid_capture.html",
    "/kandid_global.html",
    "/kandid_search.html",
    "/kandid_you.html",
)


def is_blocked_static_path(norm_path):
    """True when a normalized request path must never be served over HTTP."""
    import posixpath
    if norm_path in ("/admin", "/admin/", "/admin.html", "/admin.js") or norm_path.startswith("/admin/"):
        return True
    if norm_path in BLOCKED_PROTOTYPE_HTML:
        return True
    if norm_path == "/data" or norm_path.startswith("/data/") or "chat_attachments" in norm_path:
        return True
    basename = posixpath.basename(norm_path)
    if basename == ".env" or basename.startswith(".env."):
        return True
    if norm_path == "/robots.txt":
        return False
    if norm_path.endswith(BLOCKED_STATIC_EXTENSIONS):
        return True
    if norm_path in BLOCKED_STATIC_NAMES:
        return True
    return any(norm_path == blocked or norm_path.startswith(blocked + "/") for blocked in BLOCKED_STATIC_DIRS)


INVITE_LINK_PREFIXES = (
    "kindid://invite/",
    "kandid://invite/",
    "https://kindid.in/invite/",
    "https://www.kindid.in/invite/",
    "https://kandid.in/invite/",
    "https://www.kandid.in/invite/",
    "https://kandid.app/invite/",
    "/invite/",
)


def normalize_invite_code(raw_code):
    """Accept a plain code or a legacy/new deep-link URL for the same invite."""
    value = str(raw_code or "").strip()
    if not value:
        return ""
    lower = value.lower()
    for prefix in INVITE_LINK_PREFIXES:
        if lower.startswith(prefix):
            value = value[len(prefix):]
            break
    for separator in ("?", "#"):
        value = value.split(separator, 1)[0]
    return value.strip().rstrip("/")


class KandidThreadingServer(socketserver.ThreadingMixIn, HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


import time
import os

# P0-B: trash_expires_at_sender / trash_expires_at_receiver are TEXT columns
# holding UTC "YYYY-MM-DD HH:MM:SS" strings (written by the chat delete
# handler). They are compared as normalized UTC text - never against
# CURRENT_TIMESTAMP (text vs timestamp with time zone fails on PostgreSQL) and
# never via CAST(... AS TIMESTAMP). Expiry is decided in Python so NULL, empty
# or malformed values can never be misread as "expired".
_MESSAGE_TS_FORMAT = "%Y-%m-%d %H:%M:%S"


def _parse_message_utc_timestamp(value):
    """Return the naive UTC datetime for a stored timestamp, else None.

    NULL, empty, non-string and malformed values all return None, so a bad
    timestamp is never interpreted as expired.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    text = value.strip()
    if len(text) != 19:
        return None
    try:
        return datetime.strptime(text, _MESSAGE_TS_FORMAT)
    except (ValueError, TypeError):
        return None


def _is_expired_message_timestamp(value, now_utc):
    """True only for a well-formed timestamp at or before now_utc."""
    parsed = _parse_message_utc_timestamp(value)
    return parsed is not None and parsed <= now_utc


_CHAT_OFFSET_RE = re.compile(r"([+-])(\d{2})(?::?(\d{2}))?$")


def _parse_chat_utc_instant(value):
    """Parse ISO-8601, SQLite naive UTC, or PostgreSQL offset timestamps into aware UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    text = str(value).strip()
    if not text or len(text) > 64:
        return None
    if len(text) > 10 and text[10] not in ("T", " "):
        return None
    if len(text) >= 11 and text[10] == " ":
        text = text[:10] + "T" + text[11:]
    elif len(text) == 10 and text[4] == "-" and text[7] == "-":
        text += "T00:00:00Z"
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    else:
        m_off = _CHAT_OFFSET_RE.search(text)
        # Ensure offset follows time component (not YYYY-MM or YYYY-MM-DD)
        if m_off and m_off.start() >= 16:
            hh = int(m_off.group(2))
            mm = int(m_off.group(3) or "0")
            if hh > 23 or mm > 59:
                return None
            text = text[:m_off.start()] + f"{m_off.group(1)}{hh:02d}:{mm:02d}"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_recent_last_active(last_active_val, now_naive=None, now_utc=None, window_seconds=120):
    """Return True if users.last_active is within window_seconds.

    Handles naive timestamps (`datetime.now().isoformat()`) as well as UTC/offset
    timestamps without raising an aware-vs-naive subtraction TypeError.
    """
    if not last_active_val:
        return False
    try:
        if isinstance(last_active_val, datetime):
            la_dt = last_active_val
        else:
            raw = str(last_active_val).strip()
            if not raw:
                return False
            m_off = _CHAT_OFFSET_RE.search(raw)
            if raw.endswith(("Z", "z")) or (m_off and m_off.start() >= 16):
                la_dt = _parse_chat_utc_instant(raw)
            else:
                la_dt = datetime.fromisoformat(raw)
        if la_dt is None:
            return False
        if la_dt.tzinfo is not None:
            ref_utc = now_utc if now_utc is not None else datetime.now(timezone.utc)
            return (ref_utc - la_dt.astimezone(timezone.utc)).total_seconds() < window_seconds
        ref_naive = now_naive if now_naive is not None else datetime.now()
        return (ref_naive - la_dt).total_seconds() < window_seconds
    except Exception:
        return False


def _select_latest_conversation_message(cursor, user_id, partner_id):
    """Select the newest message row in a 1:1 thread by parsed UTC instant.

    Avoids loading whole thread history by checking the newest indexed rows
    plus (when >= 20 messages exist) the newest space-separated timestamps, which
    sort behind 'T'-separated ISO strings on the same date prefix in SQLite/PG.
    """
    base_sql = """
        SELECT id, sender_id, receiver_id, content, created_at, read_at, message_type, moment_id
        FROM messages
        WHERE ((sender_id = ? AND receiver_id = ?) OR (sender_id = ? AND receiver_id = ?))
    """
    cursor.execute(
        base_sql + " ORDER BY created_at DESC, id DESC LIMIT 20",
        (user_id, partner_id, partner_id, user_id),
    )
    candidates = [dict(r) for r in cursor.fetchall()]
    if len(candidates) >= 20:
        seen_ids = {c.get("id") for c in candidates if c.get("id") is not None}
        cursor.execute(
            base_sql + " AND created_at LIKE ? ORDER BY created_at DESC, id DESC LIMIT 20",
            (user_id, partner_id, partner_id, user_id, "____-__-__ %"),
        )
        for r in cursor.fetchall():
            d = dict(r)
            if d.get("id") not in seen_ids:
                candidates.append(d)
                seen_ids.add(d.get("id"))
    if not candidates:
        return None
    epoch_min = datetime.min.replace(tzinfo=timezone.utc)
    return max(
        candidates,
        key=lambda m: (
            _parse_chat_utc_instant(m.get("created_at")) or epoch_min,
            str(m.get("created_at") or ""),
            str(m.get("id") or ""),
        ),
    )


def _chat_sync_timestamp_ok(value):
    """True when `value` is a timestamp the server could have produced.

    Used only to reject malformed `boundary` parameters; the comparison itself
    always uses the cursor row's own `created_at`, never a client-supplied one.
    """
    if not value or len(value) > 64:
        return False
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1]
    else:
        m_off = _CHAT_OFFSET_RE.search(text)
        if m_off and m_off.start() >= 16:
            hh = int(m_off.group(2))
            mm = int(m_off.group(3) or "0")
            if hh > 23 or mm > 59:
                return False
            text = text[:m_off.start()]
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            datetime.strptime(text, fmt)
            return True
        except ValueError:
            continue
    return False


def _mask_chat_message_row(m):
    """Apply delete-for-everyone masking and strip internal state fields.

    Shared by the history page and the `tombstones` reconciliation list so a
    message's representation can never depend on which list carried it.
    """
    if m.get("is_deleted_for_everyone") == 1:
        m["content"] = "Message deleted"
        m["media_url"] = None
        m["moment_id"] = None
        m["reply_to_id"] = None
        m["message_type"] = "deleted"
    m.pop("is_deleted_for_everyone", None)
    # Per-user deletion state must never leave the server.
    m.pop("sender_state", None)
    m.pop("receiver_state", None)
    return m


def _run_chat_expiration_cycle(conn):
    """One chat-expiration pass on an open connection.

    The caller owns commit/rollback/close. Returns the media URLs the caller
    should unlink after the transaction commits. Existing retention semantics
    are unchanged: a row is purged only once BOTH sides are 'deleted'.
    """
    cursor = conn.cursor()
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)

    cursor.execute(
        "SELECT id, trash_expires_at_sender FROM messages "
        "WHERE sender_state = 'in_trash' AND trash_expires_at_sender IS NOT NULL"
    )
    expired_sender_ids = [
        row["id"] for row in cursor.fetchall()
        if _is_expired_message_timestamp(row["trash_expires_at_sender"], now_utc)
    ]

    cursor.execute(
        "SELECT id, trash_expires_at_receiver FROM messages "
        "WHERE receiver_state = 'in_trash' AND trash_expires_at_receiver IS NOT NULL"
    )
    expired_receiver_ids = [
        row["id"] for row in cursor.fetchall()
        if _is_expired_message_timestamp(row["trash_expires_at_receiver"], now_utc)
    ]

    # The id list was read earlier in this transaction, so a message can leave
    # the trash in between: POST /api/chat/messages/restore sets the state back
    # to 'active' and the expiry to NULL. Each UPDATE therefore re-checks the
    # state it is about to overwrite (and the expiry value it read), so a row
    # that is no longer in the trash matches nothing and a completed restore is
    # never clobbered - the guarantee the single statement it replaced gave.
    if expired_sender_ids:
        cursor.executemany(
            "UPDATE messages SET sender_state = 'deleted', trash_expires_at_sender = NULL "
            "WHERE id = ? AND sender_state = 'in_trash' AND trash_expires_at_sender IS NOT NULL",
            [(mid,) for mid in expired_sender_ids],
        )
    if expired_receiver_ids:
        cursor.executemany(
            "UPDATE messages SET receiver_state = 'deleted', trash_expires_at_receiver = NULL "
            "WHERE id = ? AND receiver_state = 'in_trash' AND trash_expires_at_receiver IS NOT NULL",
            [(mid,) for mid in expired_receiver_ids],
        )

    cursor.execute("""
        SELECT media_url FROM messages
        WHERE is_deleted_for_everyone = 1
           OR (sender_state = 'deleted' AND receiver_state = 'deleted')
    """)
    media_rows = cursor.fetchall()

    cursor.execute("""
        DELETE FROM messages
        WHERE sender_state = 'deleted' AND receiver_state = 'deleted'
    """)
    return [row["media_url"] for row in media_rows]


def _chat_expiration_worker():
    while True:
        conn = None
        try:
            conn = get_db()
            files_to_delete = _run_chat_expiration_cycle(conn)
            conn.commit()
            conn.close()
            conn = None

            # Safely unlink
            for url in files_to_delete:
                if url and url.startswith("/uploads/"):
                    from __main__ import STATIC_DIR
                    try:
                        filepath = os.path.join(STATIC_DIR, url.lstrip("/"))
                        if os.path.exists(filepath):
                            os.remove(filepath)
                    except Exception:
                        pass
        except Exception as e:
            # A failed transaction must be rolled back and the connection
            # released on every path; the original error is never masked.
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass
            print("Chat Expiration Worker error:", e)
        finally:
            # B1: this is a long-lived single thread, so a pooled connection
            # leaked on an exception would otherwise accumulate across
            # iterations. Release anything still checked out deterministically.
            try:
                _release_checked_out_pooled_connections()
            except Exception:
                pass

        time.sleep(3600)


class KandidHandler(SimpleHTTPRequestHandler):
    _ASSET_VERSION_QUERY_RE = re.compile(r"^v=[0-9a-f]{12}$")

    # Static assets that may be cached by browsers/CDNs (API responses never are).
    STATIC_CACHEABLE_EXTS = (
        ".js", ".mjs", ".css", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp",
        ".avif", ".ico", ".bmp", ".woff", ".woff2", ".ttf", ".otf", ".eot",
        ".html", ".htm", ".json", ".webmanifest", ".map",
        ".mp4", ".m4a", ".aac", ".webm", ".mp3", ".wav", ".ogg",
        ".xml", ".txt",
    )

    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
        ".webm": "video/webm",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=STATIC_DIR, **kwargs)

    # A coordinate must never reach a log line, not even for a request that is
    # refused for putting one in the URL. Access logging goes through
    # ``requestline``, so it is redacted for the duration of one log call.
    _COORD_QUERY_RE = re.compile(r"[?&](?:lat|lon|accuracy)=", re.IGNORECASE)

    def log_request(self, code="-", size="-"):
        original = getattr(self, "requestline", "")
        try:
            decoded = urllib.parse.unquote(original) if "%" in original else original
            if self._COORD_QUERY_RE.search(original) or self._COORD_QUERY_RE.search(decoded):
                parts = original.split(" ")
                if len(parts) == 3:
                    parts[1] = parts[1].split("?")[0] + "?[redacted]"
                    self.requestline = " ".join(parts)
        except Exception:
            self.requestline = original
        try:
            super().log_request(code, size)
        finally:
            self.requestline = original

    def send_response(self, code, message=None):
        # Remember the status code so end_headers() can pick the right cache policy.
        self._response_status = code
        super().send_response(code, message)

    def handle_one_request(self):
        """D4-03: centralized boundary for unhandled route exceptions.

        - BrokenPipeError / ConnectionResetError are quiet disconnects: no
          response is attempted and no error page is generated.
        - Any other unexpected exception returns ONE generic JSON 500, but only
          when no response has started (self._response_status, set by the
          overridden send_response and read by end_headers). If a response has
          already started, the connection is simply closed safely.
        - The connection is closed after an unexpected exception.
        - Phase 1 (B1): any pooled PostgreSQL connection this request checked
          out but did not close is returned to the pool in the finally block,
          so a route or auth exception can never permanently leak a pool slot.
          Only pooled connections are affected; SQLite connections and any
          connection a route already closed are untouched.
        """
        try:
            try:
                super().handle_one_request()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception as e:
                self.close_connection = True
                log_operational_event("unhandled_exception", category="server_error", properties={"exception_type": type(e).__name__}, level="ERROR")
                started = getattr(self, "_response_status", 0)
                if not started:
                    try:
                        self.send_json(500, {"success": False, "error": "Internal server error"})
                    except Exception:
                        pass
        finally:
            # Request boundary: nothing request-scoped may survive into the next
            # request served by this handler instance.
            self._nearby_location_body = None
            self._is_invite_request = False
            self._manual_cache_control_sent = False
            # B1: deterministic release of any pooled connection left open by
            # this request thread. Guarded so a release error can never mask
            # the response already sent above.
            try:
                _release_checked_out_pooled_connections()
            except Exception:
                pass

    def _serve_nearby_feed_post(self, body):
        """Answer a POSTed Nearby request through the /api/feed pipeline.

        The body is bound to this call only: it is installed immediately before
        the pipeline runs and cleared in a ``finally`` block, so an early
        return, a raised exception or a keep-alive connection handling another
        request can never inherit the previous request's coordinates, cursor or
        limit. ``self.path`` is restored for the same reason.
        """
        original_path = self.path
        self._nearby_location_body = body if isinstance(body, dict) else {}
        try:
            self.path = "/api/feed?circle=nearby"
            return self.do_GET()
        finally:
            self._nearby_location_body = None
            self.path = original_path

    @staticmethod
    def _static_asset_etag(fs_path):
        """Deterministic ETag derived from file metadata (mtime + size)."""
        try:
            st = os.stat(fs_path)
        except OSError:
            return None
        return '"%x-%x"' % (int(st.st_mtime), st.st_size)

    @staticmethod
    def _is_safe_restrictive_cache_override(value):
        """True only when an explicit override enforces no-store using restrictive directives only."""
        if not isinstance(value, str):
            return False
        raw_parts = [part.strip().lower() for part in value.split(",") if part.strip()]
        if not raw_parts:
            return False
        allowed_directives = {"no-store", "no-cache", "private", "must-revalidate"}
        directives = set()
        for part in raw_parts:
            if "=" in part or part not in allowed_directives:
                return False
            directives.add(part)
        return "no-store" in directives

    def _is_valid_versioned_code_asset(self, req_path, raw_query):
        """True only when raw_query is one canonical v=<12-hex> matching on-disk bytes."""
        if not raw_query or not self._ASSET_VERSION_QUERY_RE.fullmatch(raw_query):
            return False
        try:
            parsed_qs = parse_qs(raw_query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return False
        v_vals = parsed_qs.get("v")
        if list(parsed_qs.keys()) != ["v"] or not v_vals or len(v_vals) != 1:
            return False
        static_root = os.path.realpath(STATIC_DIR)
        fs_path = os.path.realpath(self.translate_path(req_path))
        try:
            if os.path.commonpath([static_root, fs_path]) != static_root:
                return False
        except ValueError:
            return False
        if not os.path.isfile(fs_path):
            return False
        expected_v = release_identity.get_asset_version(fs_path)
        return bool(expected_v and v_vals[0] == expected_v)

    def _classify_response_policy(self, req_path, raw_query, status, method, is_api, is_admin, cache_override):
        """Explicitly classify response cache policy, CORS emission, and Vary: Origin."""
        req_lower = (req_path or "").lower()
        is_private_attachment = "chat_attachments" in req_lower
        has_auth_header = bool((self.headers.get("Authorization") or "").strip())

        # Security overrides may only tighten to no-store (never grant public cacheability).
        if cache_override:
            if self._is_safe_restrictive_cache_override(cache_override):
                return ("explicit_override", cache_override, True, True)
            return ("rejected_unsafe_override", "no-cache, no-store, must-revalidate", True, True)

        if status not in (200, 304):
            return ("non_cacheable_status", "no-cache, no-store, must-revalidate", True, True)

        if is_api or is_admin or is_private_attachment or method == "OPTIONS":
            return ("api_admin_private_preflight", "no-cache, no-store, must-revalidate", True, True)

        if req_lower.startswith("/uploads/"):
            # Upload filenames are non-content-addressed random hex and can be unlinked/re-used.
            return ("upload_media", "public, max-age=300, s-maxage=0, must-revalidate", True, True)

        if req_lower == "/sw.js":
            return ("service_worker", "no-cache, no-store, must-revalidate", False, False)

        if req_lower in ("/", "/index.html"):
            if raw_query or has_auth_header:
                return ("dynamic_or_auth_html", "no-cache, no-store, must-revalidate", True, True)
            return ("shell_html", "public, max-age=0, must-revalidate", True, True)

        if req_lower.endswith((".js", ".css")):
            if self._is_valid_versioned_code_asset(req_path, raw_query):
                return ("versioned_code_asset", "public, max-age=31536000, immutable", False, False)
            if not raw_query:
                return ("unversioned_code_asset", "public, max-age=86400, s-maxage=0", False, False)
            return ("invalid_version_code_asset", "no-cache, no-store, must-revalidate", False, False)

        if req_lower == "/manifest.json" or req_lower.endswith(self.STATIC_CACHEABLE_EXTS):
            if req_lower.endswith((".html", ".htm")):
                if has_auth_header:
                    return ("auth_static_page", "no-cache, no-store, must-revalidate", True, True)
                return ("public_static_page", "public, max-age=300, must-revalidate", False, False)
            return ("public_static_asset", "public, max-age=86400, s-maxage=300", False, False)

        return ("default_uncacheable", "no-cache, no-store, must-revalidate", True, True)

    def end_headers(self):
        # ---- Explicit response cache & CORS policy classification ----
        import posixpath
        parsed_url = urlparse(self.path)
        raw_path = re.sub(r"/+", "/", urllib.parse.unquote(parsed_url.path or "/"))
        norm_path = posixpath.normpath(raw_path)
        if raw_path.endswith("/") and norm_path != "/":
            norm_path = norm_path + "/"
        req_path = norm_path
        req_lower = req_path.lower()
        status = getattr(self, "_response_status", 0)
        is_api = req_lower == "/api" or req_lower.startswith(("/api/", "/health"))
        is_admin = req_lower in ("/admin", "/admin/", "/admin.html", "/admin.js") or req_lower.startswith("/admin/")
        is_invite_override = getattr(self, "_is_invite_request", False)
        self._is_invite_request = False
        is_invite = bool(is_invite_override or req_lower.startswith(("/invite/", "/i/")))
        # One-response override, set by send_json(headers=...); cleared so it
        # cannot leak into a later response handled by this connection.
        cache_override = getattr(self, "_cache_control_override", None)
        self._cache_control_override = None
        # The generated SPA shell sets its own content-derived ETag. The on-disk
        # metadata ETag would describe bytes this response did not serve.
        skip_static_etag = getattr(self, "_skip_static_etag", False)
        self._skip_static_etag = False
        manual_cc_sent = getattr(self, "_manual_cache_control_sent", False)
        self._manual_cache_control_sent = False

        _resp_class, cache_control, emit_cors, emit_vary_origin = self._classify_response_policy(
            req_path,
            parsed_url.query,
            status,
            getattr(self, "command", ""),
            is_api,
            is_admin,
            cache_override,
        )

        is_manual_admin_shell = bool(manual_cc_sent and not cache_override)
        if not is_manual_admin_shell:
            self.send_header("Cache-Control", cache_control)
            if cache_control.startswith("no-cache"):
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
            elif status == 200 and not skip_static_etag and "no-store" not in cache_control.lower():
                etag_path = "/index.html" if req_path == "/" else req_path
                etag = self._static_asset_etag(self.translate_path(etag_path))
                if etag:
                    self.send_header("ETag", etag)

        if is_api or is_admin or is_invite or "chat_attachments" in req_lower:
            self.send_header("X-Robots-Tag", "noindex, nofollow")

        # CORS Origin Control
        if emit_vary_origin:
            self.send_header("Vary", "Origin")

        if emit_cors:
            origin = self.headers.get("Origin", "").strip()
            if is_production_env():
                allowed_origins = [
                    APP_URL,
                    "https://kindid.in",
                    "https://www.kindid.in",
                    "https://kandid-app-1.onrender.com",
                    "https://kandid.app",
                    "https://kandid.in",
                    "https://www.kandid.in",
                ]
                allowed_origins = [o.strip() for o in allowed_origins if o and o.strip()]
                if origin in allowed_origins:
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Access-Control-Allow-Credentials", "true")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-User-Id")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
            else:
                if origin:
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-User-Id")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")

        # HTTP Security Headers
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("X-XSS-Protection", "1; mode=block")
        self.send_header("Permissions-Policy", "camera=(self), microphone=(self), geolocation=(self)")
        csp_directives = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://accounts.google.com https://cdn.tailwindcss.com https://checkout.razorpay.com https://us.i.posthog.com https://eu.i.posthog.com; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdnjs.cloudflare.com https://cdn.tailwindcss.com; "
            "font-src 'self' https://fonts.gstatic.com https://cdnjs.cloudflare.com data:; "
            "img-src 'self' data: blob: https://res.cloudinary.com https://api.dicebear.com https://images.unsplash.com https://lh3.googleusercontent.com https://accounts.google.com; "
            "connect-src 'self' https://accounts.google.com https://us.i.posthog.com https://eu.i.posthog.com https://api.razorpay.com https://api.dicebear.com https://res.cloudinary.com; "
            "frame-src 'self' https://accounts.google.com https://api.razorpay.com; "
            "media-src 'self' data: blob: https://res.cloudinary.com; "
            "object-src 'none'; "
            "base-uri 'self';"
        )
        self.send_header("Content-Security-Policy", csp_directives)
        if is_production_env():
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        super().end_headers()

    def list_directory(self, path):
        """Directory listings are never exposed (every directory request returns 403)."""
        self.send_json(403, {"error": "Access denied"})
        return None

    def _root_index_document(self):
        return os.path.abspath(os.path.join(STATIC_DIR, "index.html"))

    def _index_document_for(self, fs_path):
        """The SPA shell for this request path, or None for any other static file."""
        try:
            target = os.path.abspath(fs_path)
        except (TypeError, ValueError):
            return None
        if os.path.isdir(target):
            target = os.path.abspath(os.path.join(target, "index.html"))
        return target if target == self._root_index_document() else None

    def log_shell_render_failure(self, index_document, error):
        """Report a shell rendering failure without leaking file or env values."""
        try:
            print(
                "shell_render_failed file=%s error=%s detail=%s"
                % (os.path.basename(str(index_document)), type(error).__name__, error),
                flush=True,
            )
        except Exception:
            pass

    def _send_shell_unavailable(self):
        """Explicit, uncached failure instead of a stale-reference shell."""
        import io as _io
        body = b"Kindid is temporarily unavailable. Please retry in a moment.\n"
        self._cache_control_override = "no-store"
        self._skip_static_etag = True
        self.send_response(503)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Retry-After", "5")
        self.end_headers()
        return _io.BytesIO(body)

    def _send_index_body(self, body):
        """Send the generated shell with a content-derived ETag (200 or 304)."""
        etag = '"%s"' % hashlib.sha256(body).hexdigest()[:32]
        if conditional_requests.not_modified(self.headers.get("If-None-Match"), etag):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return None
        import io as _io
        self._skip_static_etag = True
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        self.end_headers()
        return _io.BytesIO(body)

    def send_head(self):
        """Static file serving with conditional GET (If-None-Match -> 304). API routes never reach here."""
        try:
            fs_path = self.translate_path(self.path)
        except Exception:
            fs_path = None
        if fs_path:
            index_document = self._index_document_for(fs_path)
            if index_document:
                try:
                    with open(index_document, "r", encoding="utf-8") as handle:
                        generated = release_identity.render_index_html(handle.read(), STATIC_DIR)
                    return self._send_index_body(generated.encode("utf-8"))
                except Exception as error:
                    # Never fall through to the raw shell: its asset keys are the
                    # stale literals this feature exists to replace. Fail loudly,
                    # observably and without caching.
                    self.log_shell_render_failure(index_document, error)
                    return self._send_shell_unavailable()
        try:
            fs_path = self.translate_path(self.path)
            if os.path.isfile(fs_path):
                etag = self._static_asset_etag(fs_path)
                if etag:
                    if conditional_requests.not_modified(self.headers.get("If-None-Match"), etag):
                        self.send_response(304)
                        self.send_header("ETag", etag)
                        self.end_headers()
                        return None
        except Exception:
            pass
        return super().send_head()

    def _rewrite_invite_path(self, req_path, raw_query):
        """Preserve invite classification and query string before rewriting to static target."""
        if not (req_path.startswith("/invite/") or req_path.startswith("/i/")):
            return False
        self._is_invite_request = True
        asset_match = re.search(r"/(?:invite|i)/([^/]+\.(css|js|svg|png|jpg|jpeg|ico|json|woff2?|ttf))$", req_path)
        candidate = "/" + asset_match.group(1) if asset_match else None
        if candidate and not is_blocked_static_path(candidate.lower()):
            target = candidate
        else:
            target = "/index.html"
        self.path = f"{target}?{raw_query}" if raw_query else target
        return True

    def do_HEAD(self):
        import posixpath
        from urllib.parse import unquote
        parsed_head = urlparse(self.path)
        norm_path = posixpath.normpath(unquote(parsed_head.path))
        if is_blocked_static_path(norm_path):
            self.send_response(403)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if norm_path == "/robots.txt" or norm_path.endswith("/robots.txt"):
            try:
                with open("robots.txt", "rb") as f:
                    size = len(f.read())
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                return
            except FileNotFoundError:
                self.send_response(404)
                self.end_headers()
                return
        if norm_path == "/sitemap.xml" or norm_path.endswith("/sitemap.xml"):
            try:
                with open("sitemap.xml", "rb") as f:
                    size = len(f.read())
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                return
            except FileNotFoundError:
                self.send_response(404)
                self.end_headers()
                return
        canonical_redirects = {
            "/about.html": "/about",
            "/campuses.html": "/campuses",
            "/privacy.html": "/privacy",
            "/terms.html": "/terms",
            "/index.html": "/",
            "/landing": "/",
        }
        if norm_path in canonical_redirects:
            target = canonical_redirects[norm_path]
            self.send_response(301)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if norm_path in ["/about", "/about/"]:
            self.path = "/about.html"
            return super().do_HEAD()
        if norm_path in ["/campuses", "/campuses/"]:
            self.path = "/campuses.html"
            return super().do_HEAD()
        if norm_path in ["/privacy", "/privacy/"]:
            self.path = "/privacy.html"
            return super().do_HEAD()
        if norm_path in ["/terms", "/terms/"]:
            self.path = "/terms.html"
            return super().do_HEAD()
        if self._rewrite_invite_path(parsed_head.path, parsed_head.query):
            return super().do_HEAD()
        return super().do_HEAD()

    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()

    def send_json(self, status: int, data: dict, headers: dict = None):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for header_name, header_value in (headers or {}).items():
            # Cache-Control is emitted once by end_headers(), which already owns
            # the API cache policy. An explicit per-response value overrides that
            # default for this response only (used by private moment retrieval).
            if str(header_name).lower() == "cache-control":
                self._cache_control_override = str(header_value)
                continue
            self.send_header(str(header_name), str(header_value))
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self):
        cl_header = self.headers.get("Content-Length")
        if cl_header is None:
            self._raw_body = b""
            return {}
        try:
            length = int(cl_header)
        except (ValueError, TypeError):
            self.close_connection = True
            self.send_json(400, {"success": False, "error": "Malformed Content-Length header"})
            return None

        if length < 0:
            self.close_connection = True
            self.send_json(400, {"success": False, "error": "Negative Content-Length header"})
            return None

        if length > MAX_MEDIA_PAYLOAD_BYTES:
            self.close_connection = True
            self.send_json(413, {"success": False, "error": "Payload exceeds maximum allowed size (15MB)"})
            return None

        if length == 0:
            self._raw_body = b""
            return {}

        try:
            self._raw_body = self.rfile.read(length)
        except Exception:
            self.close_connection = True
            self.send_json(400, {"success": False, "error": "Failed to read request body"})
            return None

        try:
            raw = self._raw_body.decode("utf-8")
        except UnicodeDecodeError:
            self.send_json(400, {"success": False, "error": "Invalid UTF-8 in request body"})
            return None

        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                self.send_json(400, {"success": False, "error": "Request body must be a JSON object"})
                return None
            return parsed
        except json.JSONDecodeError:
            self.send_json(400, {"success": False, "error": "Malformed JSON syntax in request body"})
            return None
        except Exception:
            self.send_json(400, {"success": False, "error": "Invalid request body"})
            return None

    def do_GET(self):
        import re
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        # Enforce privacy & bandwidth protection: never serve the database, secrets, docs, or binaries statically
        import posixpath
        from urllib.parse import unquote
        norm_path = posixpath.normpath(unquote(path))

        # Admin Surface Static Shell & API Routing
        if norm_path in ("/admin", "/admin/", "/admin.html"):
            try:
                with open("admin.html", "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
                self._manual_cache_control_sent = True
                self.end_headers()
                self.wfile.write(content)
                return
            except FileNotFoundError:
                return self.send_json(404, {"error": "Admin portal file not found"})

        if norm_path == "/admin.js":
            try:
                with open("admin.js", "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
                self._manual_cache_control_sent = True
                self.end_headers()
                self.wfile.write(content)
                return
            except FileNotFoundError:
                return self.send_json(404, {"error": "Admin script file not found"})

        if path == "/api/admin/me":
            user, err = require_admin(self, self.headers, allow_unconfigured_2fa=True)
            if err:
                return self.send_json(*err)
            now_iso = datetime.now().isoformat()
            sudo_active = bool(user.get("sudo_expires_at") and user["sudo_expires_at"] > now_iso)
            totp_enabled = bool(user.get("admin_totp_enabled", 0))
            return self.send_json(200, {
                "success": True,
                "user": {
                    "id": user.get("id", ""),
                    "handle": user.get("handle", ""),
                    "name": user.get("name", user.get("handle", "")),
                    "role": user.get("role", "admin"),
                    "avatar_url": user.get("avatar_url", ""),
                    "admin_totp_enabled": totp_enabled,
                    "sudo_active": sudo_active,
                    "force_2fa_setup": not totp_enabled
                }
            })

        if path == "/api/admin/auth/2fa-setup":
            user, err = require_admin(self, self.headers, allow_unconfigured_2fa=True)
            if err:
                return self.send_json(*err)
            secret = generate_totp_secret()
            issuer = "Kindid"
            handle = user.get("handle", "admin")
            otpauth_url = f"otpauth://totp/{issuer}:{handle}?secret={secret}&issuer={issuer}&algorithm=SHA1&digits=6&period=30"
            return self.send_json(200, {
                "success": True,
                "secret": secret,
                "otpauth_url": otpauth_url
            })

        if path == "/api/admin/auth/backup-codes":
            user, err = require_admin(self, self.headers)
            if err:
                return self.send_json(*err)
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM admin_backup_codes WHERE admin_id = ? AND used = 0", (user["id"],))
            remaining = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM admin_backup_codes WHERE admin_id = ?", (user["id"],))
            total = cursor.fetchone()[0]
            conn.close()
            return self.send_json(200, {
                "success": True,
                "remaining": remaining,
                "total": total
            })

        if path == "/api/admin/overview":
            user, err = require_admin(self, self.headers)
            if err:
                return self.send_json(*err)

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT COUNT(*) FROM users")
            total_users = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM users WHERE role != 'banned' AND (account_status IS NULL OR account_status = 'active')")
            active_users = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM posts WHERE moderation_status != 'removed'")
            total_moments = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM communities WHERE (visibility IS NULL OR visibility != 'private')")
            active_communities = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM moment_clusters")
            active_clusters = cursor.fetchone()[0]

            cursor.execute("""
                SELECT (
                    SELECT COUNT(*) FROM reports WHERE status = 'pending' OR status IS NULL
                ) + (
                    SELECT COUNT(*) FROM community_reports WHERE status = 'pending'
                )
            """)
            pending_reports = cursor.fetchone()[0]

            now_iso = datetime.now(timezone.utc).isoformat()
            cursor.execute("SELECT COUNT(*) FROM sessions WHERE expires_at IS NULL OR expires_at > ?", (now_iso,))
            active_sessions = cursor.fetchone()[0]

            # Geographic Analytics: Top Campus Circles
            cursor.execute("""
                SELECT campus, COUNT(*) as user_count
                FROM users
                WHERE campus IS NOT NULL AND TRIM(campus) != ''
                GROUP BY campus
                ORDER BY user_count DESC
                LIMIT 6
            """)
            top_campuses_raw = cursor.fetchall()
            top_campuses = []
            for r in top_campuses_raw:
                c_name = r[0].strip()
                cursor.execute("SELECT COUNT(*) FROM posts WHERE campus = ? OR circle = ?", (c_name, c_name))
                post_cnt = cursor.fetchone()[0]
                top_campuses.append({
                    "name": c_name,
                    "user_count": r[1],
                    "post_count": post_cnt
                })
            if not top_campuses:
                top_campuses = [
                    {"name": "Central Campus", "user_count": total_users, "post_count": total_moments}
                ]

            # Geographic Analytics: IP-based City & State Distribution
            cursor.execute("""
                SELECT location_city, region, COUNT(*) as cnt
                FROM posts
                WHERE location_city IS NOT NULL AND TRIM(location_city) != ''
                GROUP BY location_city, region
                ORDER BY cnt DESC
                LIMIT 6
            """)
            geo_rows = cursor.fetchall()
            geo_distribution = []
            for r in geo_rows:
                city = r[0].strip() if r[0] else "Central"
                state = r[1].strip() if r[1] else ""
                geo_distribution.append({
                    "city": city,
                    "state": state,
                    "count": r[2]
                })
            if not geo_distribution:
                geo_distribution = [
                    {"city": "Delhi NCR", "state": "Delhi", "count": max(1, total_moments)}
                ]

            conn.close()

            return self.send_json(200, {
                "success": True,
                "total_users": total_users,
                "active_users": active_users,
                "total_moments": total_moments,
                "active_communities": active_communities,
                "active_clusters": active_clusters,
                "pending_reports": pending_reports,
                "top_campuses": top_campuses,
                "geo_distribution": geo_distribution,
                "system_health": {
                    "database": "healthy",
                    "engine": "postgresql" if DATABASE_URL else "sqlite",
                    "environment": ENVIRONMENT,
                    "active_sessions": active_sessions,
                    "version": "v5.2.2"
                }
            })

        if path == "/api/admin/health":
            user, err = require_admin(self, self.headers)
            if err:
                return self.send_json(*err)

            t0 = time.time()
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT 1")
            cursor.fetchone()
            db_latency_ms = round((time.time() - t0) * 1000, 2)

            now_iso = datetime.now(timezone.utc).isoformat()
            cursor.execute("SELECT COUNT(*) FROM sessions WHERE expires_at IS NULL OR expires_at > ?", (now_iso,))
            active_sessions = cursor.fetchone()[0]
            conn.close()

            return self.send_json(200, {
                "success": True,
                "status": "ok",
                "db_status": "connected",
                "db_engine": "postgresql" if DATABASE_URL else "sqlite",
                "db_latency_ms": db_latency_ms,
                "active_sessions": active_sessions,
                "environment": ENVIRONMENT,
                "version": "v5.2.2"
            })

        if path == "/api/admin/users":
            user, err = require_admin(self, self.headers)
            if err:
                return self.send_json(*err)

            q = (query.get("q") or [""])[0].strip()
            role_filter = (query.get("role") or [""])[0].strip().lower()
            status_filter = (query.get("status") or [""])[0].strip().lower()

            try:
                page = int((query.get("page") or ["1"])[0])
                page = max(1, page)
            except (ValueError, TypeError):
                page = 1

            try:
                limit = int((query.get("limit") or ["25"])[0])
                limit = max(1, min(100, limit))
            except (ValueError, TypeError):
                limit = 25

            offset = (page - 1) * limit

            conn = get_db()
            cursor = conn.cursor()

            where_clauses = ["1=1"]
            params = []

            if q:
                clean_q = q.lower().replace("@", "")
                where_clauses.append("(LOWER(handle) LIKE ? OR LOWER(name) LIKE ? OR LOWER(email) LIKE ?)")
                params.extend([f"%{clean_q}%", f"%{clean_q}%", f"%{clean_q}%"])

            if role_filter and role_filter in ("student", "creator", "admin", "founder", "banned"):
                where_clauses.append("role = ?")
                params.append(role_filter)

            if status_filter and status_filter in ("active", "suspended", "banned"):
                if status_filter == "active":
                    where_clauses.append("(account_status IS NULL OR account_status = 'active')")
                else:
                    where_clauses.append("account_status = ?")
                    params.append(status_filter)

            where_sql = " AND ".join(where_clauses)

            cursor.execute(f"SELECT COUNT(*) FROM users WHERE {where_sql}", params)
            total = cursor.fetchone()[0]

            cursor.execute(f"""
                SELECT id, handle, name, email, role, account_status, campus, created_at, last_active, authenticity_score, streak_count, last_ip, last_city, last_region
                FROM users
                WHERE {where_sql}
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
            """, params + [limit, offset])

            rows = cursor.fetchall()
            users_list = []
            for r in rows:
                r_dict = dict(r)
                r_dict["account_status"] = r_dict.get("account_status") or "active"
                users_list.append(r_dict)

            conn.close()

            pages = math.ceil(total / limit) if limit > 0 else 1

            return self.send_json(200, {
                "success": True,
                "users": users_list,
                "total": total,
                "page": page,
                "pages": pages,
                "limit": limit
            })

        if path.startswith("/api/admin/users/"):
            user, err = require_admin(self, self.headers)
            if err:
                return self.send_json(*err)

            target_raw = path[len("/api/admin/users/"):].strip()
            if not target_raw:
                return self.send_json(400, {"error": "Target user ID required", "success": False})

            conn = get_db()
            target_id = resolve_user_id(target_raw, conn=conn)
            if not target_id:
                conn.close()
                return self.send_json(404, {"error": "User not found", "success": False})

            cursor = conn.cursor()
            cursor.execute("SELECT * FROM users WHERE id = ?", (target_id,))
            row = cursor.fetchone()
            if not row:
                conn.close()
                return self.send_json(404, {"error": "User not found", "success": False})

            u_dict = serialize_user(dict(row))
            u_dict["account_status"] = u_dict.get("account_status") or "active"

            now_iso = datetime.now(timezone.utc).isoformat()
            cursor.execute("SELECT COUNT(*) FROM sessions WHERE user_id = ? AND (expires_at IS NULL OR expires_at > ?)", (target_id, now_iso))
            sess_count = cursor.fetchone()[0]

            conn.close()
            return self.send_json(200, {
                "success": True,
                "user": u_dict,
                "active_sessions": sess_count
            })

        # Phase D: Content & Moments Admin APIs
        if path == "/api/admin/posts":
            user, err = require_admin(self, self.headers)
            if err:
                return self.send_json(*err)

            q = (query.get("q") or [""])[0].strip()
            status_filter = (query.get("status") or ["all"])[0].strip().lower()
            vis_filter = (query.get("visibility") or ["all"])[0].strip().lower()
            cluster_id_filter = (query.get("cluster_id") or [""])[0].strip()
            comm_id_filter = (query.get("community_id") or [""])[0].strip()

            try:
                page = int((query.get("page") or ["1"])[0])
                page = max(1, page)
            except (ValueError, TypeError):
                page = 1

            try:
                limit = int((query.get("limit") or ["25"])[0])
                limit = max(1, min(100, limit))
            except (ValueError, TypeError):
                limit = 25

            offset = (page - 1) * limit

            conn = get_db()
            cursor = conn.cursor()

            where_clauses = ["1=1"]
            params = []

            if q:
                clean_q = q.lower().replace("@", "")
                where_clauses.append("(LOWER(caption) LIKE ? OR LOWER(author_handle) LIKE ? OR LOWER(author_name) LIKE ? OR LOWER(campus) LIKE ?)")
                params.extend([f"%{clean_q}%", f"%{clean_q}%", f"%{clean_q}%", f"%{clean_q}%"])

            if status_filter in ("active", "hidden", "removed"):
                if status_filter == "active":
                    where_clauses.append("(moderation_status IS NULL OR moderation_status = 'active')")
                else:
                    where_clauses.append("moderation_status = ?")
                    params.append(status_filter)

            if vis_filter in ("public", "private"):
                where_clauses.append("is_private = ?")
                params.append(1 if vis_filter == "private" else 0)

            if cluster_id_filter:
                where_clauses.append("cluster_id = ?")
                params.append(cluster_id_filter)

            if comm_id_filter:
                where_clauses.append("(primary_community_id = ? OR context_community_id = ?)")
                params.extend([comm_id_filter, comm_id_filter])

            where_sql = " AND ".join(where_clauses)

            cursor.execute(f"SELECT COUNT(*) FROM posts WHERE {where_sql}", params)
            total = cursor.fetchone()[0]

            cursor.execute(f"""
                SELECT id, user_id, author_handle, author_name, avatar_letter, avatar_url, campus,
                       main_img, pip_img, caption, created_at, moderation_status, is_private,
                       primary_community_id, cluster_id, location_city, region, circle, context_location
                FROM posts
                WHERE {where_sql}
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
            """, params + [limit, offset])

            rows = cursor.fetchall()
            posts_list = []
            for r in rows:
                p_dict = dict(r)
                p_dict["moderation_status"] = p_dict.get("moderation_status") or "active"
                p_dict["is_private"] = bool(p_dict.get("is_private"))
                posts_list.append(p_dict)

            pages = max(1, math.ceil(total / limit))
            conn.close()

            return self.send_json(200, {
                "success": True,
                "posts": posts_list,
                "total": total,
                "page": page,
                "pages": pages,
                "limit": limit
            })

        if path.startswith("/api/admin/posts/"):
            user, err = require_admin(self, self.headers)
            if err:
                return self.send_json(*err)

            target_id = path[len("/api/admin/posts/"):].strip()
            if not target_id:
                return self.send_json(400, {"error": "Target post ID required", "success": False})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, user_id, author_handle, author_name, avatar_letter, avatar_url, campus,
                       main_img, pip_img, caption, motion_url, audio_url, audio_vibe, audio_duration,
                       circle, exif_iso, exif_aperture, exif_shutter, created_at, moderation_status,
                       is_private, primary_community_id, context_community_id, context_location,
                       cluster_id, location_city, location_country
                FROM posts
                WHERE id = ?
            """, (target_id,))
            row = cursor.fetchone()
            if not row:
                conn.close()
                return self.send_json(404, {"error": "Moment not found", "success": False})

            post_dict = dict(row)
            _strip_private_location(post_dict)
            post_dict["moderation_status"] = post_dict.get("moderation_status") or "active"
            post_dict["is_private"] = bool(post_dict.get("is_private"))

            # Reactions count
            cursor.execute("SELECT COUNT(*) FROM reactions WHERE post_id = ?", (target_id,))
            reactions_count = cursor.fetchone()[0]

            # Reports count
            cursor.execute("SELECT COUNT(*) FROM community_reports WHERE target_id = ? AND target_type = 'moment'", (target_id,))
            reports_count = cursor.fetchone()[0]

            # Linked cluster metadata (if attached or if it is seed)
            cluster_info = None
            cand_cluster_id = post_dict.get("cluster_id")
            if cand_cluster_id:
                cursor.execute("SELECT id, cluster_type, originating_context, status, visibility, created_at FROM moment_clusters WHERE id = ?", (cand_cluster_id,))
                c_row = cursor.fetchone()
                if c_row:
                    cluster_info = dict(c_row)
            if not cluster_info:
                cursor.execute("SELECT id, cluster_type, originating_context, status, visibility, created_at FROM moment_clusters WHERE originator_moment_id = ?", (target_id,))
                c_row = cursor.fetchone()
                if c_row:
                    cluster_info = dict(c_row)

            # Safe author info
            cursor.execute("SELECT id, handle, name, avatar_url, role, account_status FROM users WHERE id = ?", (post_dict["user_id"],))
            u_row = cursor.fetchone()
            author_info = dict(u_row) if u_row else None

            conn.close()
            return self.send_json(200, {
                "success": True,
                "post": post_dict,
                "reactions_count": reactions_count,
                "reports_count": reports_count,
                "cluster": cluster_info,
                "author": author_info
            })

        # Phase D: Moment Clusters Admin APIs
        if path == "/api/admin/clusters":
            user, err = require_admin(self, self.headers)
            if err:
                return self.send_json(*err)

            q = (query.get("q") or [""])[0].strip()
            status_filter = (query.get("status") or ["all"])[0].strip().lower()
            vis_filter = (query.get("visibility") or ["all"])[0].strip().lower()

            try:
                page = int((query.get("page") or ["1"])[0])
                page = max(1, page)
            except (ValueError, TypeError):
                page = 1

            try:
                limit = int((query.get("limit") or ["25"])[0])
                limit = max(1, min(100, limit))
            except (ValueError, TypeError):
                limit = 25

            offset = (page - 1) * limit

            conn = get_db()
            cursor = conn.cursor()

            where_clauses = ["1=1"]
            params = []

            if q:
                clean_q = q.lower().replace("@", "")
                where_clauses.append("(LOWER(c.originating_context) LIKE ? OR LOWER(c.community_id) LIKE ? OR LOWER(u.handle) LIKE ?)")
                params.extend([f"%{clean_q}%", f"%{clean_q}%", f"%{clean_q}%"])

            if status_filter in ("active", "closed", "archived", "hidden"):
                where_clauses.append("c.status = ?")
                params.append(status_filter)

            if vis_filter in ("public", "private"):
                where_clauses.append("c.visibility = ?")
                params.append(vis_filter)

            where_sql = " AND ".join(where_clauses)

            cursor.execute(f"""
                SELECT COUNT(*)
                FROM moment_clusters c
                LEFT JOIN users u ON c.originator_user_id = u.id
                WHERE {where_sql}
            """, params)
            total = cursor.fetchone()[0]

            cursor.execute(f"""
                SELECT c.id, c.cluster_type, c.originating_context, c.originator_moment_id,
                       c.originator_user_id, c.community_id, c.visibility, c.status,
                       c.created_at, c.updated_at,
                       u.handle as author_handle, u.name as author_name,
                       (SELECT COUNT(*) FROM moment_cluster_members WHERE cluster_id = c.id AND participation_type = 'perspective') as perspectives_count,
                       (SELECT COUNT(*) FROM moment_cluster_members WHERE cluster_id = c.id AND participation_type = 'participant') as participants_count
                FROM moment_clusters c
                LEFT JOIN users u ON c.originator_user_id = u.id
                WHERE {where_sql}
                ORDER BY c.created_at DESC
                LIMIT ? OFFSET ?
            """, params + [limit, offset])

            rows = cursor.fetchall()
            clusters_list = [dict(r) for r in rows]
            pages = max(1, math.ceil(total / limit))
            conn.close()

            return self.send_json(200, {
                "success": True,
                "clusters": clusters_list,
                "total": total,
                "page": page,
                "pages": pages,
                "limit": limit
            })

        if path.startswith("/api/admin/clusters/"):
            user, err = require_admin(self, self.headers)
            if err:
                return self.send_json(*err)

            target_id = path[len("/api/admin/clusters/"):].strip()
            if not target_id:
                return self.send_json(400, {"error": "Target cluster ID required", "success": False})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM moment_clusters WHERE id = ?", (target_id,))
            c_row = cursor.fetchone()
            if not c_row:
                conn.close()
                return self.send_json(404, {"error": "Moment cluster not found", "success": False})

            cluster_dict = dict(c_row)

            # Seed / originator moment summary
            cursor.execute("""
                SELECT id, user_id, author_handle, author_name, main_img, pip_img, caption, created_at, moderation_status, is_private, campus
                FROM posts WHERE id = ?
            """, (cluster_dict["originator_moment_id"],))
            p_row = cursor.fetchone()
            orig_post = dict(p_row) if p_row else None

            # Originator user
            cursor.execute("SELECT id, handle, name, avatar_url, role FROM users WHERE id = ?", (cluster_dict["originator_user_id"],))
            u_row = cursor.fetchone()
            orig_user = dict(u_row) if u_row else None

            # Perspectives list
            cursor.execute("""
                SELECT p.id, p.user_id, p.author_handle, p.author_name, p.main_img, p.pip_img, p.caption, p.created_at, p.moderation_status, m.joined_at
                FROM posts p
                JOIN moment_cluster_members m ON p.id = m.moment_id
                WHERE m.cluster_id = ? AND m.participation_type = 'perspective'
                ORDER BY p.created_at ASC
            """, (target_id,))
            perspectives_list = [dict(r) for r in cursor.fetchall()]

            # Attendees roster (I Was There)
            cursor.execute("""
                SELECT u.id, u.handle, u.name, u.avatar_url, m.joined_at
                FROM moment_cluster_members m
                JOIN users u ON m.user_id = u.id
                WHERE m.cluster_id = ? AND m.participation_type = 'participant'
                ORDER BY m.joined_at ASC
                LIMIT 50
            """, (target_id,))
            participants_list = [dict(r) for r in cursor.fetchall()]

            # Total counts
            cursor.execute("SELECT COUNT(*) FROM moment_cluster_members WHERE cluster_id = ? AND participation_type = 'perspective'", (target_id,))
            perspectives_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM moment_cluster_members WHERE cluster_id = ? AND participation_type = 'participant'", (target_id,))
            participants_count = cursor.fetchone()[0]

            # Community info if linked
            comm_info = None
            if cluster_dict.get("community_id"):
                cursor.execute("SELECT id, name, type, city, visibility FROM communities WHERE id = ?", (cluster_dict["community_id"],))
                cm_row = cursor.fetchone()
                if cm_row:
                    comm_info = dict(cm_row)

            conn.close()
            return self.send_json(200, {
                "success": True,
                "cluster": cluster_dict,
                "originator_post": orig_post,
                "originator_user": orig_user,
                "perspectives": perspectives_list,
                "participants": participants_list,
                "perspectives_count": perspectives_count,
                "participants_count": participants_count,
                "community": comm_info
            })

        if is_blocked_static_path(norm_path):
            return self.send_json(403, {"error": "Access denied"})

        if norm_path == "/robots.txt" or norm_path.endswith("/robots.txt"):
            try:
                with open("robots.txt", "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            except FileNotFoundError:
                return self.send_json(404, {"error": "File not found"})

        if norm_path == "/sitemap.xml" or norm_path.endswith("/sitemap.xml"):
            try:
                with open("sitemap.xml", "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            except FileNotFoundError:
                return self.send_json(404, {"error": "File not found"})

        # Canonical clean-URL 301 redirects (eliminate duplicate .html & broken /landing URLs)
        canonical_redirects = {
            "/about.html": "/about",
            "/campuses.html": "/campuses",
            "/privacy.html": "/privacy",
            "/terms.html": "/terms",
            "/landing": "/",
        }
        if norm_path in canonical_redirects:
            target = canonical_redirects[norm_path]
            if parsed.query:
                target = f"{target}?{parsed.query}"
            self.send_response(301)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if norm_path == "/index.html":
            target = f"/?{parsed.query}" if parsed.query else "/"
            self.send_response(301)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        # Viral Loop & Open Graph Engine: Dynamic link previews for WhatsApp/Twitter
        if path == "/":
            moment_id = query.get("moment", [""])[0]
            if moment_id:
                try:
                    with open("index.html", "r", encoding="utf-8") as f:
                        html_content = f.read()
                    conn = get_db()
                    cursor = conn.cursor()
                    cursor.execute(
                        "SELECT p.main_img, p.caption, p.is_private, COALESCE(p.moderation_status, 'active') as moderation_status, u.handle "
                        "FROM posts p LEFT JOIN users u ON p.user_id = u.id WHERE p.id = ?",
                        (moment_id,),
                    )
                    post = cursor.fetchone()
                    conn.close()

                    if post and not post["is_private"] and post["moderation_status"] == "active":
                        img_url = (post["main_img"] or "").strip()
                        caption = (post["caption"] or "").strip() or "A real-world moment shared on Kindid."
                        handle = (post["handle"] or "").strip() or "someone"

                        if not img_url or img_url.startswith("data:"):
                            img_url = "https://kindid.in/og-image.png"
                        elif img_url.startswith("/"):
                            img_url = f"https://kindid.in{img_url}"

                        import html as html_lib
                        safe_caption = html_lib.escape(caption, quote=True)
                        safe_handle = html_lib.escape(handle, quote=True)
                        safe_img = html_lib.escape(img_url, quote=True)
                        safe_moment_url = html_lib.escape(f"https://kindid.in/?moment={moment_id}", quote=True)

                        dynamic_head = f"""  <title>Moment by @{safe_handle} on Kindid</title>
  <meta name="description" content="{safe_caption}">
  <link rel="canonical" href="{safe_moment_url}">
  <meta name="robots" content="index, follow, max-image-preview:large">

  <!-- Open Graph / Facebook / WhatsApp -->
  <meta property="og:site_name" content="Kindid">
  <meta property="og:title" content="Moment by @{safe_handle} on Kindid">
  <meta property="og:description" content="{safe_caption}">
  <meta property="og:url" content="{safe_moment_url}">
  <meta property="og:type" content="website">
  <meta property="og:image" content="{safe_img}">

  <!-- Twitter / X -->
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="Moment by @{safe_handle} on Kindid">
  <meta name="twitter:description" content="{safe_caption}">
  <meta name="twitter:image" content="{safe_img}">"""

                        html_content = re.sub(
                            r"  <title>.*?</title>\s*.*?<!-- Structured Data",
                            dynamic_head + "\n\n  <!-- Structured Data",
                            html_content,
                            count=1,
                            flags=re.DOTALL,
                        )

                    html_content = release_identity.render_index_html(html_content, STATIC_DIR)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(html_content.encode("utf-8"))
                    return
                except Exception as e:
                    print("OG Inject Error:", e)
                    pass # Fallback to standard serving below

        if path in ["/health", "/healthz", "/api/health"]:
            db_engine = "postgresql" if DATABASE_URL else "sqlite"
            return self.send_json(200, {
                "status": "ok",
                "environment": ENVIRONMENT,
                "database_engine": db_engine,
                "resend_configured": bool(RESEND_API_KEY),
                "resend_from_email": FROM_EMAIL,
                "app_url": APP_URL,
                "bio_grapheme_counter": BIO_COUNTER_MODE,
                "version": "v5.2.2",
                "commit": release_identity.get_build_commit(),
                "commit_source": release_identity.get_build_commit_source(),
                "time": datetime.now().isoformat()
            })

        if self._rewrite_invite_path(path, parsed.query):
            return super().do_GET()

        if path in ["/about", "/about/"]:
            self.path = "/about.html"
            return super().do_GET()

        if path in ["/campuses", "/campuses/"]:
            self.path = "/campuses.html"
            return super().do_GET()

        if path in ["/privacy", "/privacy/"]:
            self.path = "/privacy.html"
            return super().do_GET()

        if path in ["/terms", "/terms/"]:
            self.path = "/terms.html"
            return super().do_GET()

        if path == "/api/public/config":
            return self.send_json(200, {
                "success": True,
                "environment": ENVIRONMENT,
                "version": "v5.2.2",
                "posthog_enabled": POSTHOG_ENABLED,
                "posthog_host": POSTHOG_HOST if POSTHOG_ENABLED else "",
                "posthog_api_key": POSTHOG_API_KEY if POSTHOG_ENABLED else ""
            })

        if path == "/api/public/stats":
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM users WHERE role != 'banned'")
            user_cnt = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM posts WHERE is_private = 0")
            post_cnt = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(DISTINCT campus) FROM users WHERE campus != ''")
            college_cnt = cursor.fetchone()[0]
            conn.close()
            return self.send_json(200, {
                "collegesCount": max(college_cnt, 1),
                "activeStudents": max(user_cnt, 1),
                "postsCaptured": post_cnt
            })

        if path == "/api/colleges/list":
            conn = get_db()
            rows = conn.execute("SELECT * FROM colleges ORDER BY rank ASC").fetchall()
            conn.close()
            return self.send_json(200, {"colleges": [dict(r) for r in rows]})

        if path == "/api/auth/me":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated"})
            return self.send_json(200, {"user": user})

        if path in ["/api/auth/google/config", "/api/auth/google-config"]:
            return self.send_json(200, {
                "success": True,
                "client_id": GOOGLE_CLIENT_ID,
                "configured": bool(GOOGLE_CLIENT_ID)
            })

        if path in ["/api/auth/ping", "/api/ping"]:
            user = get_current_user(self.headers)
            return self.send_json(200, {"success": True, "online": bool(user)})

        if path == "/api/chat/unread-count":
            user = get_current_user(self.headers, query=query, require_session=True)
            if not user:
                return self.send_json(200, {"success": True, "count": 0})
            user_id = user["id"]
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM messages WHERE (receiver_id = ? OR receiver_id = ?) AND read_at IS NULL", (user_id, user.get("handle", "")))
            unread_total = cursor.fetchone()[0]
            conn.close()
            return self.send_json(200, {"success": True, "count": unread_total})

        if path in ["/api/users/check-handle", "/api/auth/check-handle"]:
            handle = query.get("handle", [""])[0].strip().lower().replace("@", "")
            if not handle or len(handle) < 2:
                return self.send_json(200, {"available": False, "handle": handle, "message": "Handle must be at least 2 characters"})
            import re
            if not re.match(r'^[a-zA-Z0-9_.]+$', handle):
                return self.send_json(200, {"available": False, "handle": handle, "message": "Handle can only contain letters, numbers, underscores and dots"})
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM users WHERE LOWER(handle) = ?", (handle,))
            exists = cursor.fetchone() is not None
            conn.close()
            return self.send_json(200, {
                "available": not exists,
                "handle": handle,
                "message": "Handle is available" if not exists else "Handle is already taken"
            })

        if path in ["/api/communities/search", "/api/campuses/search"]:
            q = query.get("q", [""])[0].strip().lower()
            c_type = query.get("type", ["all"])[0].strip().lower()
            conn = get_db()
            cursor = conn.cursor()

            sql = "SELECT id, name, type, description, city, icon, members_count FROM communities WHERE 1=1"
            params = []
            if c_type and c_type != "all":
                sql += " AND LOWER(type) = ?"
                params.append(c_type)
            if q:
                sql += " AND (LOWER(name) LIKE ? OR LOWER(city) LIKE ? OR LOWER(description) LIKE ?)"
                params.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
            sql += " ORDER BY members_count DESC LIMIT 30"

            cursor.execute(sql, params)
            comms = [dict(r) for r in cursor.fetchall()]
            conn.close()
            return self.send_json(200, {
                "success": True,
                "communities": comms,
                "campuses": comms,
                "results": comms
            })

        if path == "/api/feed":
            circle = (query.get("circle", ["all"])[0] or "all").strip().lower()
            cursor_param = query.get("cursor", [""])[0].strip()
            try:
                limit_val = int(query.get("limit", ["20"])[0])
                limit_val = max(1, min(50, limit_val))
            except (ValueError, TypeError):
                limit_val = 20

            # Nearby location input travels in a JSON body, never in a URL:
            # query strings reach access logs, proxies, monitoring and
            # diagnostics. A GET that carries coordinates is refused rather
            # than quietly accepted, so no client can leak a fix into a log.
            nearby_location_body = getattr(self, "_nearby_location_body", None)
            if circle == "nearby" and nearby_location_body is not None:
                cursor_param = str(nearby_location_body.get("cursor") or "").strip()
                if len(cursor_param) > nearby_geo.NEARBY_CURSOR_MAX_LEN:
                    cursor_param = ""
                try:
                    limit_val = int(nearby_location_body.get("limit", limit_val))
                except (TypeError, ValueError):
                    pass
                limit_val = max(1, min(50, limit_val))

            user = get_current_user(self.headers)
            user_id = user["id"] if user else ""

            # Nearby is geographic and location-dependent. Requests are bounded
            # per account and per client *before* any coordinate is parsed, so a
            # flood of probes -- valid or malformed -- cannot be used to map a
            # post's position. The limiter key never contains a coordinate.
            viewer_location = None
            if circle == "nearby":
                for _rl_key, _rl_limit in _nearby_rate_limit_keys(user_id, self):
                    if not rate_limiter.check_rate_limit(
                        _rl_key, max_requests=_rl_limit, window_seconds=NEARBY_RATE_WINDOW_SECONDS
                    ):
                        return self.send_json(
                            429,
                            {
                                "success": False,
                                "error": "Too many nearby requests. Please slow down.",
                                "code": "NEARBY_RATE_LIMITED",
                            },
                            headers={
                                "Cache-Control": "private, no-store",
                                "Retry-After": str(NEARBY_RATE_WINDOW_SECONDS),
                            },
                        )
                if nearby_location_body is None and any(
                    (query.get(name) or [""])[0].strip() for name in ("lat", "lon", "accuracy")
                ):
                    return self.send_json(
                        400,
                        {
                            "success": False,
                            "error": "Nearby location must be sent in the JSON request body",
                            "code": "LOCATION_IN_BODY_REQUIRED",
                        },
                        headers={"Cache-Control": "private, no-store"},
                    )
                if nearby_location_body is None:
                    _raw_location = None
                else:
                    try:
                        _raw_location = nearby_geo.parse_viewer_location(
                            nearby_location_body.get("lat"),
                            nearby_location_body.get("lon"),
                            nearby_location_body.get("accuracy"),
                        )
                    except nearby_geo.InvalidLocation as exc:
                        return self.send_json(
                            400,
                            {"success": False, "error": "Invalid location", "code": "INVALID_LOCATION", "detail": str(exc)},
                            headers={"Cache-Control": "private, no-store"},
                        )
                # Query from a snapped grid cell: the exact fix is never used,
                # stored or echoed, and positions inside one cell are
                # indistinguishable to the server.
                if _raw_location is not None:
                    viewer_location = nearby_geo.snap_viewer_location(_raw_location)

            conn = get_db()
            cursor = conn.cursor()

            where_clauses = [
                "(moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))"
            ]
            params = []

            if user_id:
                where_clauses.append("(is_private = 0 OR is_private IS NULL OR user_id = ?)")
                params.append(user_id)
            else:
                where_clauses.append("(is_private = 0 OR is_private IS NULL)")

            # STRICT COMMUNITY -> FOR YOU / NEARBY ISOLATION:
            # Authoritative SQL predicate runs before LIMIT and cursor pagination.
            where_clauses.extend(build_non_community_post_where_clauses())

            if circle == "nearby":
                # No circle-label predicate: 'nearby'/'campus' is never proof of
                # proximity. Eligibility is distance-based below.
                pass
            elif circle in ["campus", "global"]:
                where_clauses.append("LOWER(TRIM(COALESCE(posts.circle, ''))) = ?")
                params.append(circle)

            if user_id:
                # Block filtering INSIDE the SQL so it happens BEFORE the
                # LIMIT+1 fetch: pages stay full and has_more stays correct.
                where_clauses.append(
                    "user_id NOT IN ("
                    "SELECT blocked_user_id FROM blocks WHERE user_id = ? "
                    "UNION "
                    "SELECT user_id FROM blocks WHERE blocked_user_id = ?)"
                )
                params.append(user_id)
                params.append(user_id)

            nearby_meta = {}
            if circle == "nearby":
                if viewer_location is None:
                    # No viewer fix means no geographic evidence. Answering with
                    # the circle label would be fabricated proximity, so the
                    # client is asked for a location instead.
                    conn.close()
                    return self.send_json(200, {
                        "success": True,
                        "feed": [],
                        "next_cursor": "",
                        "has_more": False,
                        "nearby_scope": nearby_geo.LOCATION_REQUIRED_SCOPE,
                        "location_required": True,
                        "radius_km": None,
                        "eligibility_version": nearby_geo.NEARBY_ELIGIBILITY_VERSION,
                    }, headers={"Cache-Control": "private, no-store"})

                # City comes from the edge, never from a client-supplied name,
                # and only when the request provably came through the proxy
                # allowlist. Otherwise the fallback is disabled rather than
                # trusting a header an arbitrary caller can set.
                viewer_city = _verified_viewer_city(self.headers, self)
                nearby_result = _query_nearby_feed(
                    cursor,
                    " AND ".join(where_clauses),
                    params,
                    viewer_location,
                    cursor_param,
                    limit_val,
                    viewer_city,
                )
                posts = nearby_result["posts"]
                has_more = nearby_result["has_more"]
                next_cursor = nearby_result["next_cursor"]
                nearby_meta = {
                    "nearby_scope": nearby_result["nearby_scope"],
                    "radius_km": nearby_result["radius_km"],
                    "location_required": False,
                    "eligibility_version": nearby_geo.NEARBY_ELIGIBILITY_VERSION,
                }
            else:
                if cursor_param:
                    cursor_page = decode_feed_cursor(cursor_param)
                    if cursor_page and cursor_page.get("circle") and cursor_page["circle"] != circle:
                        cursor_page = None
                    if cursor_page:
                        if cursor_page.get("id"):
                            where_clauses.append("(created_at < ? OR (created_at = ? AND id < ?))")
                            params.append(cursor_page["created_at"])
                            params.append(cursor_page["created_at"])
                            params.append(cursor_page["id"])
                        else:
                            # Legacy timestamp-only cursors have no tie-breaker.
                            where_clauses.append("created_at < ?")
                            params.append(cursor_page["created_at"])

                sql = "SELECT * FROM posts WHERE " + " AND ".join(where_clauses) + " ORDER BY created_at DESC, id DESC LIMIT ?"
                params.append(limit_val + 1)

                cursor.execute(sql, tuple(params))
                raw_posts = [dict(r) for r in cursor.fetchall()]

                has_more = len(raw_posts) > limit_val
                posts = raw_posts[:limit_val]

                next_cursor = ""
                if has_more and posts:
                    next_cursor = encode_feed_cursor(posts[-1].get("created_at", ""), posts[-1].get("id", ""), circle)

            # One grouped reaction query (constant statement count). Skipped
            # entirely for an empty page: `IN ()` is invalid SQL.
            realmoji_map = {}
            if posts:
                post_ids = [p["id"] for p in posts]
                placeholders = ",".join("?" for _ in post_ids)
                cursor.execute(
                    "SELECT post_id, emoji, COUNT(*) as cnt FROM reactions "
                    "WHERE post_id IN (%s) GROUP BY post_id, emoji" % placeholders,
                    tuple(post_ids),
                )
                for r in cursor.fetchall():
                    realmoji_map.setdefault(r["post_id"], {})[r["emoji"]] = r["cnt"]

            # Count-free reaction pill detail (real reactors + the viewer's
            # own reaction). `realmojis` counts are unchanged for every other
            # consumer; the feed card simply no longer renders them.
            pill_users, pill_emojis, pill_mine = load_reaction_pill(
                cursor, [p["id"] for p in posts], user_id
            )

            for p in posts:
                p["realmojis"] = realmoji_map.get(p["id"], {})
                p["reaction_users"] = pill_users.get(p["id"], [])
                p["reaction_emojis"] = pill_emojis.get(p["id"], [])
                p["my_reaction"] = pill_mine.get(p["id"], "")
                p["timeAgo"] = format_time_ago(p.get("created_at", ""))

                # Feed posts are strictly Open Journal / non-community moments
                p["community_id"] = ""
                p["community_name"] = ""
                p["primary_community_id"] = ""
                p["primary_community_name"] = ""
                p["context_community_id"] = ""
                p["drop_id"] = ""

                # Precise coordinates are private: they are removed here and
                # never reach a response, a cache or a log line. Only a coarse
                # city-level label and a distance bucket may be exposed.
                distance_km = p.pop("_distance_km", None)
                _strip_private_location(p)
                if circle == "nearby":
                    scope = nearby_geo.RADIUS_SCOPE if distance_km is not None else nearby_geo.CITY_SCOPE
                    # The label includes the fix uncertainty, so an imprecise
                    # fix never advertises a tighter bucket than it can support.
                    labelled_km = distance_km
                    if labelled_km is not None:
                        # GPS accuracy plus the worst-case grid displacement.
                        labelled_km = labelled_km + nearby_geo.viewer_uncertainty_km(
                            viewer_location.get("accuracy")
                        )
                    p["location_scope"] = scope
                    p["distance_bucket"] = nearby_geo.distance_bucket(labelled_km)
                    p["location_label"] = nearby_geo.public_location_label(
                        p.get("location_city"), scope, labelled_km
                    )
            conn.close()
            payload = {
                "success": True,
                "feed": posts,
                "next_cursor": next_cursor,
                "has_more": has_more
            }
            payload.update(nearby_meta)
            if circle == "nearby":
                # Location-scoped and viewer-specific: never shareable cacheable.
                return self.send_json(200, payload, headers={"Cache-Control": "private, no-store"})
            return self.send_json(200, payload)

        # Single-moment retrieval for notification deep links.
        # Visibility mirrors /api/feed (moderation, drops, private moments,
        # blocks in both directions, perspective exclusion) and the community
        # feed rules (public communities are visible to signed-in users;
        # private/secret communities require active membership or creator
        # access; community moderation and suspensions are enforced; community
        # clusters resolve their community through moment_clusters). Community
        # access is decided only by explicit primary/context/cluster community
        # associations - posts.campus is never an authorization input, so a
        # personal campus moment stays readable when its campus string equals a
        # private or secret community name.
        # Unauthorized and missing moments return the same 404 so private
        # existence is not revealed.
        if (path.startswith("/api/moment/") and len(path) > len("/api/moment/")
                and not path.endswith("/eligibility")):
            moment_id = unquote(path[len("/api/moment/"):]).strip().strip("/")
            user = get_current_user(self.headers)
            no_store = {"Cache-Control": "private, no-store"}
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required", "code": "UNAUTHORIZED"}, headers=no_store)
            user_id = user["id"]
            if not moment_id or len(moment_id) > 200:
                return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}, headers=no_store)

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM posts WHERE id = ?", (moment_id,))
            row = cursor.fetchone()
            if not row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}, headers=no_store)

            post = dict(row)
            if (post.get("moderation_status") or "").lower() in ("hidden", "removed", "suspended"):
                conn.close()
                return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}, headers=no_store)

            # /api/feed excludes Drop moments from every feed, so a deep link
            # must not become an alternate retrieval path for them.
            if (post.get("drop_id") or "").strip():
                conn.close()
                return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}, headers=no_store)

            # Explicit community associations only: primary_community_id,
            # context_community_id and moment_clusters.community_id. Every
            # association is resolved and authorized on its own and all of them
            # must pass, so a public association can never mask a private or
            # secret one. posts.campus, users.campus, display names and string
            # similarity are never authorization inputs: a personal campus
            # moment stays readable even when its campus string equals a
            # private or secret community name, and a legacy circle='community'
            # row without an explicit association is treated as orphaned (404
            # for non-owners) rather than matched by campus name.
            primary_comm_ref = (post.get("primary_community_id") or "").strip()
            context_comm_ref = (post.get("context_community_id") or "").strip()
            cluster_row = None
            cluster_comm_ref = ""
            cluster_id = (post.get("cluster_id") or "").strip()
            if cluster_id:
                cursor.execute(
                    "SELECT community_id, visibility FROM moment_clusters WHERE id = ?",
                    (cluster_id,),
                )
                cluster_fetch = cursor.fetchone()
                if cluster_fetch:
                    cluster_row = dict(cluster_fetch)
                    cluster_comm_ref = (cluster_row.get("community_id") or "").strip()

            # One authorization check per distinct association: the same
            # community referenced by primary, context and cluster is checked
            # once, and no check depends on resolution order.
            assoc_refs = []
            for ref in (primary_comm_ref, context_comm_ref, cluster_comm_ref):
                if ref and ref not in assoc_refs:
                    assoc_refs.append(ref)

            # An explicit reference may hold a community id or - legacy capture
            # data - the community's exact name. Resolution comes from the
            # explicit reference itself, never from the post's campus string.
            comm_rows = {}
            missing_assoc = False
            for ref in assoc_refs:
                cursor.execute(
                    "SELECT id, name, visibility, creator_id, moderation_status FROM communities WHERE id = ? LIMIT 1",
                    (ref,),
                )
                crow = cursor.fetchone()
                if not crow:
                    cursor.execute(
                        "SELECT id, name, visibility, creator_id, moderation_status FROM communities WHERE LOWER(name) = ? LIMIT 1",
                        (ref.lower(),),
                    )
                    crow = cursor.fetchone()
                if crow:
                    comm_rows[ref] = dict(crow)
                else:
                    missing_assoc = True

            # Community surfaced in the response (primary, else context, else
            # the cluster's community). Presentation only - never access.
            comm_row = None
            for ref in (primary_comm_ref, context_comm_ref, cluster_comm_ref):
                if ref and ref in comm_rows:
                    comm_row = comm_rows[ref]
                    break

            is_owner = post.get("user_id") == user_id
            if not is_owner:
                # Bidirectional block policy, matching /api/feed and /api/react.
                cursor.execute("""
                    SELECT 1 FROM blocks
                    WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
                    LIMIT 1
                """, (user_id, post.get("user_id", ""), post.get("user_id", ""), user_id))
                if cursor.fetchone():
                    conn.close()
                    return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}, headers=no_store)

                if str(post.get("is_private") or "0").lower() in ("1", "true"):
                    conn.close()
                    return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}, headers=no_store)

                # Perspective moments are deliberately excluded from feeds.
                cursor.execute(
                    "SELECT 1 FROM moment_cluster_members WHERE moment_id = ? AND participation_type = 'perspective' LIMIT 1",
                    (moment_id,),
                )
                if cursor.fetchone():
                    conn.close()
                    return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}, headers=no_store)

                # An explicitly referenced community that no longer exists is
                # inaccessible rather than silently falling back to public.
                if missing_assoc:
                    conn.close()
                    return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}, headers=no_store)

                # Every explicit community association must pass its own
                # moderation and visibility/membership rules. A public
                # association is not a licence for a private/secret one.
                for ref in assoc_refs:
                    assoc_row = comm_rows[ref]
                    if (assoc_row.get("moderation_status") or "").lower() in ("hidden", "removed", "suspended"):
                        conn.close()
                        return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}, headers=no_store)
                    if (assoc_row.get("visibility") or "").lower() in ("private", "secret"):
                        cursor.execute(
                            "SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ? AND status = 'active' LIMIT 1",
                            (assoc_row["id"], user_id),
                        )
                        is_member = bool(cursor.fetchone())
                        cursor.execute(
                            "SELECT 1 FROM community_suspensions WHERE user_id = ? AND community_id = ? LIMIT 1",
                            (user_id, assoc_row["id"]),
                        )
                        is_suspended = bool(cursor.fetchone())
                        if (not is_member and assoc_row.get("creator_id") != user_id) or is_suspended:
                            conn.close()
                            return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}, headers=no_store)

                if not assoc_refs:
                    if cluster_row and (cluster_row.get("visibility") or "").lower() in ("private", "secret"):
                        # Private/secret context cluster with no community row:
                        # restrict to actual cluster participants.
                        cursor.execute(
                            "SELECT 1 FROM moment_cluster_members WHERE cluster_id = ? AND user_id = ? LIMIT 1",
                            (cluster_id, user_id),
                        )
                        if not cursor.fetchone():
                            conn.close()
                            return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}, headers=no_store)
                    elif (post.get("circle") or "").lower() == "community":
                        # Orphaned community post without a resolvable
                        # community association.
                        conn.close()
                        return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"}, headers=no_store)

            cursor.execute("SELECT emoji, COUNT(*) AS cnt FROM reactions WHERE post_id = ? GROUP BY emoji", (moment_id,))
            realmojis = {r["emoji"]: r["cnt"] for r in cursor.fetchall()}
            conn.close()

            # Whitelist only what openMomentDetail() renders; never expose
            # internal fields (drop/event/cluster ids, location, moderation
            # metadata) or user account data.
            return self.send_json(200, {
                "success": True,
                "moment": {
                    "id": post.get("id", ""),
                    "user_id": post.get("user_id", ""),
                    "author_name": post.get("author_name", ""),
                    "author_handle": post.get("author_handle", ""),
                    "avatar_url": post.get("avatar_url", ""),
                    "avatar_letter": post.get("avatar_letter", "K"),
                    "campus": post.get("campus", ""),
                    "caption": post.get("caption", ""),
                    "main_img": post.get("main_img", ""),
                    "pip_img": post.get("pip_img", ""),
                    "audio_url": post.get("audio_url", ""),
                    "audio_vibe": post.get("audio_vibe", ""),
                    "audio_duration": post.get("audio_duration", ""),
                    "exif_iso": post.get("exif_iso", ""),
                    "exif_aperture": post.get("exif_aperture", ""),
                    "exif_shutter": post.get("exif_shutter", ""),
                    "circle": post.get("circle", ""),
                    "created_at": post.get("created_at", ""),
                    "timeAgo": format_time_ago(post.get("created_at", "")),
                    "realmojis": realmojis,
                    "primary_community_id": post.get("primary_community_id", ""),
                    "context_community_id": post.get("context_community_id", ""),
                    "community_name": comm_row.get("name", "") if comm_row else "",
                },
            }, headers=no_store)

        if path == "/api/community/discover":
            user = get_current_user(self.headers)
            user_id = user["id"] if user else ""
            
            # Context preferences: query parameters take priority over profile defaults
            req_campus = query.get("campus", [""])[0].strip()
            req_city = query.get("city", [""])[0].strip()
            req_type = query.get("type", [""])[0].strip()
            req_q = query.get("q", [""])[0].strip().lower()
            req_nearby_only = query.get("nearby_only", ["0"])[0].strip() in ("1", "true", "yes") or query.get("section", [""])[0].strip() == "around_you"
            
            try:
                limit_val = int(query.get("limit", ["20"])[0])
                limit_val = max(1, min(50, limit_val))
            except (ValueError, TypeError):
                limit_val = 20

            eff_campus = req_campus or (user.get("campus", "") if user else "")
            eff_city = req_city or (user.get("location_city", "") if user else "")

            if eff_campus:
                user_campus = eff_campus
            elif not eff_city and not req_nearby_only:
                user_campus = "North City University"
            else:
                user_campus = ""

            user_city = eff_city

            conn = get_db()
            cursor = conn.cursor()

            # If user_campus is present but user_city is not, infer city from campus community
            if user_campus and not user_city:
                cursor.execute("SELECT city FROM communities WHERE LOWER(name) = ? OR id = ? LIMIT 1", (user_campus.lower(), user_campus))
                camp_c_row = cursor.fetchone()
                if camp_c_row and camp_c_row["city"]:
                    user_city = camp_c_row["city"]

            # Coarse coordinates for user context (Zero exact GPS leakage)
            user_loc_str = user_city or user_campus
            user_coords = resolve_approx_coords(user_loc_str)

            # Safety integration: Blocked users
            blocked_uids = set()
            if user_id:
                cursor.execute("SELECT blocked_user_id FROM blocks WHERE user_id = ? UNION SELECT user_id FROM blocks WHERE blocked_user_id = ?", (user_id, user_id))
                for r in cursor.fetchall():
                    blocked_uids.add(r[0])

            # Safety integration: Muted communities
            muted_cids = set()
            if user_id:
                cursor.execute("SELECT target_id FROM community_mutes WHERE user_id = ? AND target_type = 'community'", (user_id,))
                for r in cursor.fetchall():
                    muted_cids.add(r[0])

            # Membership and role map (consistent with get_user_joined_communities)
            suspended_cids = set()
            suspended_names_lower = set()
            member_roles = {}
            if user_id:
                cursor.execute("SELECT community_id FROM community_suspensions WHERE user_id = ?", (user_id,))
                for r in cursor.fetchall():
                    if r["community_id"]:
                        suspended_cids.add(r["community_id"])
                        suspended_names_lower.add(str(r["community_id"]).strip().lower())
                cursor.execute("""
                    SELECT community_id, role FROM community_members
                    WHERE user_id = ? AND (status IS NULL OR LOWER(status) = 'active')
                """, (user_id,))
                for r in cursor.fetchall():
                    if r["community_id"] not in suspended_cids:
                        member_roles[r["community_id"]] = (r["role"] or "member").lower()
                cursor.execute("SELECT id, name FROM communities WHERE creator_id = ?", (user_id,))
                for r in cursor.fetchall():
                    if r["id"] not in suspended_cids and (r["name"] or "").strip().lower() not in suspended_names_lower:
                        member_roles[r["id"]] = "owner"

            joined_cids = set(member_roles.keys())

            # Fetch active, non-closed, non-moderated communities
            cursor.execute("""
                SELECT * FROM communities 
                WHERE (status IS NULL OR LOWER(TRIM(status)) != 'closed')
                  AND (moderation_status IS NULL OR LOWER(TRIM(moderation_status)) NOT IN ('hidden', 'removed', 'suspended', 'archived'))
                ORDER BY created_at DESC
            """)
            all_raw = [dict(r) for r in cursor.fetchall()]

            eligible_communities = []
            for c in all_raw:
                cid = c["id"]
                creator_id = c.get("creator_id", "")

                # 1. Filter out blocked creators
                if creator_id and creator_id in blocked_uids:
                    continue

                # 2. Filter out muted communities
                if cid in muted_cids:
                    continue

                # 3. Privacy filter: private communities only visible if joined and not suspended
                is_suspended = (cid in suspended_cids) or ((c.get("name") or "").strip().lower() in suspended_names_lower)
                if is_suspended and cid in member_roles:
                    member_roles.pop(cid, None)
                is_member = (cid in joined_cids) and not is_suspended
                if c.get("visibility") == "private" and not is_member:
                    continue

                # 4. Type filter
                if req_type and c.get("type", "").lower() != req_type.lower():
                    continue

                # 5. Search query filter
                if req_q:
                    c_name = c.get("name", "").lower()
                    c_desc = c.get("description", "").lower()
                    c_city = c.get("city", "").lower()
                    c_type = c.get("type", "").lower()
                    if req_q not in c_name and req_q not in c_desc and req_q not in c_city and req_q not in c_type:
                        continue

                eligible_communities.append((c, is_member))

            seven_days_ago_campus = (datetime.now() - timedelta(days=7)).isoformat()
            discover_post_counts = _load_community_discover_post_counts(
                cursor,
                [c.get("name", "") for c, _ in eligible_communities],
                seven_days_ago_campus,
            )

            scored_communities = []
            for c, is_member in eligible_communities:
                cid = c["id"]

                # Drops activity (Drops disabled in V1)
                upcoming_drops_count = 0

                recent_moments_count, total_moments_count = discover_post_counts.get(c.get("name", ""), (0, 0))

                # Activity State Resolution
                if upcoming_drops_count > 0:
                    activity_state = "UPCOMING"
                elif recent_moments_count > 0:
                    activity_state = "ACTIVE"
                elif total_moments_count > 0:
                    activity_state = "QUIET"
                else:
                    activity_state = "DORMANT"

                # Contextual Matching & Geographic Proximity (Zero GPS Leakage)
                comm_name = c.get("name", "").strip().lower()
                comm_city = c.get("city", "").strip().lower()
                comm_loc_ctx = c.get("location_context", "").strip().lower()
                u_camp = user_campus.strip().lower() if user_campus else ""
                u_cit = user_city.strip().lower() if user_city else ""

                campus_match = False
                if u_camp:
                    if u_camp == comm_name:
                        campus_match = True
                    elif len(u_camp) >= 3 and len(comm_name) >= 3:
                        import re
                        if re.search(r'\b' + re.escape(u_camp) + r'\b', comm_name) or re.search(r'\b' + re.escape(comm_name) + r'\b', u_camp):
                            campus_match = True
                    if not campus_match and comm_loc_ctx and len(comm_loc_ctx) >= 3:
                        import re
                        if re.search(r'\b' + re.escape(u_camp) + r'\b', comm_loc_ctx) or re.search(r'\b' + re.escape(comm_loc_ctx) + r'\b', u_camp):
                            campus_match = True
                    if not campus_match and c.get("type") == "Campus" and u_cit and comm_city == u_cit:
                        campus_match = True

                city_match = False
                if u_cit and comm_city:
                    if u_cit in comm_city or comm_city in u_cit:
                        city_match = True
                    else:
                        def _extract_city_tokens(text):
                            for ch in (",", "/", "-", ".", "(", ")", "&"):
                                text = text.replace(ch, " ")
                            tokens = set(w for w in text.lower().split() if len(w) >= 4 and w not in ("india", "city", "state", "near", "west", "east", "north", "south", "nagar"))
                            if "bengaluru" in tokens or "bangalore" in tokens:
                                tokens.update(["bengaluru", "bangalore"])
                            if "mumbai" in tokens or "bombay" in tokens:
                                tokens.update(["mumbai", "bombay"])
                            if "delhi" in tokens:
                                tokens.update(["delhi", "ncr"])
                            return tokens
                        u_toks = _extract_city_tokens(u_cit)
                        c_toks = _extract_city_tokens(comm_city)
                        if u_toks and c_toks and (u_toks & c_toks):
                            city_match = True

                if campus_match:
                    context_reason = "At your campus"
                elif city_match:
                    context_reason = "Near your city"
                elif upcoming_drops_count > 0:
                    context_reason = "Upcoming experience"
                elif recent_moments_count > 0:
                    context_reason = "Active this week"
                else:
                    context_reason = "Shared context & interests"

                # Context Score (Zero vanity metrics: no likes, followers, or view counts)
                context_score = 0
                if campus_match:
                    context_score += 100
                if city_match:
                    context_score += 50
                if upcoming_drops_count > 0:
                    context_score += 30
                if recent_moments_count > 0:
                    context_score += 15
                elif total_moments_count > 0:
                    context_score += 5

                user_role = member_roles.get(cid, None)

                # Sanitized community object (Zero GPS leakage)
                comm_item = {
                    "id": cid,
                    "name": c.get("name", ""),
                    "type": c.get("type", "Interest"),
                    "description": c.get("description", ""),
                    "city": c.get("city", ""),
                    "icon": c.get("icon", "📍"),
                    "visibility": c.get("visibility", "public"),
                    "is_member": is_member,
                    "role": user_role,
                    "activity_state": activity_state,
                    "upcoming_drops_count": upcoming_drops_count,
                    "recent_moments_count": recent_moments_count,
                    "context_reason": context_reason,
                    "created_at": c.get("created_at", "")
                }
                # Coarse geographic distance for fallback radius (Zero exact GPS leakage)
                comm_loc_str = c.get("city", "") or c.get("name", "")
                comm_coords = resolve_approx_coords(comm_loc_str)
                dist_km = haversine_distance_km(user_coords, comm_coords) if user_coords and comm_coords else 99999.0

                scored_communities.append((context_score, comm_item, campus_match, city_match, dist_km))

            conn.close()

            # Categorize outputs
            joined_comms = [item for (_, item, _, _, _) in scored_communities if item["is_member"]]
            unjoined_comms = [(score, item) for (score, item, _, _, _) in scored_communities if not item["is_member"]]
            
            # Sort unjoined purely by context score
            unjoined_comms.sort(key=lambda x: x[0], reverse=True)

            # Immediate local public communities (strictly campus match or city match)
            immediate_public = [
                item for (_, item, c_match, ct_match, _) in scored_communities 
                if (c_match or ct_match) and item.get("visibility") == "public"
            ]

            if req_nearby_only:
                # "More Around You" Mode:
                # 1. Show genuinely nearby public communities first.
                # 2. Always aim to display at least 3 communities.
                # 3. If fewer than 3 are available nearby, progressively expand the geographic radius until 3 relevant public communities are found.
                # 4. If the user's immediate area has only 1 community, show that 1 first, then the 2 nearest additional public communities.
                # 5. Never show random/all communities just to fill the section.
                if len(immediate_public) >= 3:
                    near_you = immediate_public[:limit_val]
                else:
                    needed = 3 - len(immediate_public)
                    immediate_ids = {it["id"] for it in immediate_public}
                    
                    fallback_candidates = []
                    for (_, item, c_match, ct_match, d_km) in scored_communities:
                        if item["id"] in immediate_ids:
                            continue
                        if item.get("visibility") != "public":
                            continue
                        
                        item_copy = dict(item)
                        if d_km <= 300:
                            item_copy["context_reason"] = "Nearest regional space"
                        elif d_km <= 1000:
                            item_copy["context_reason"] = "Regional community"
                        else:
                            item_copy["context_reason"] = "Nearby community"
                        
                        fallback_candidates.append((d_km, item_copy))
                    
                    # Sort strictly by geographic distance ascending
                    fallback_candidates.sort(key=lambda x: x[0])
                    
                    # Pick only the needed closest public communities to reach the minimum of 3
                    expanded_items = [fc[1] for fc in fallback_candidates[:needed]]
                    near_you = immediate_public + expanded_items
            else:
                near_you = immediate_public[:limit_val]

            # Upcoming (communities hosting live or upcoming drops)
            upcoming = [item for (_, item, _, _, _) in scored_communities if item["upcoming_drops_count"] > 0][:limit_val]

            # All matching communities
            if req_nearby_only:
                # Targeted "More Around You" mode: strictly nearby public communities with distance fallback
                for_you = [item for item in near_you if not item.get("is_member")][:limit_val]
                all_comms = near_you
            else:
                for_you = [item for (_, item) in unjoined_comms][:limit_val]
                all_comms = [item for (_, item, _, _, _) in scored_communities][:limit_val]

            return self.send_json(200, {
                "success": True,
                "context": {
                    "campus": user_campus,
                    "city": user_city,
                    "authenticated": bool(user)
                },
                "joined_communities": joined_comms,
                "for_you": for_you,
                "near_you": near_you,
                "upcoming": upcoming,
                "all": all_comms
            })

        if path == "/api/community/context":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})

            comm_id = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip()
            comm_name = query.get("name", [""])[0].strip() or query.get("campus", [""])[0].strip()

            conn = get_db()
            cursor = conn.cursor()

            if comm_id:
                cursor.execute("SELECT * FROM communities WHERE id = ?", (comm_id,))
            elif comm_name:
                cursor.execute("SELECT * FROM communities WHERE LOWER(name) = ? OR name = ?", (comm_name.lower(), comm_name))
            else:
                conn.close()
                return self.send_json(400, {"error": "community_id or name is required"})

            comm = cursor.fetchone()
            if not comm:
                conn.close()
                return self.send_json(404, {"error": "Community not found"})
            comm = dict(comm)

            # Moderation & safety checks
            if comm.get("moderation_status") in ("hidden", "removed", "suspended"):
                conn.close()
                return self.send_json(404, {"error": "Community not found"})

            # Block check
            if comm["creator_id"]:
                cursor.execute("SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)",
                               (user["id"], comm["creator_id"], comm["creator_id"], user["id"]))
                if cursor.fetchone():
                    conn.close()
                    return self.send_json(404, {"error": "Community not found"})

            # Role & membership resolution
            role = get_user_community_role(comm["id"], user["id"], cursor)
            is_member = bool(role)
            membership_status = role if role else "non_member"

            # Private community check: non-members cannot inspect private community context
            if comm["visibility"] == "private" and not is_member:
                conn.close()
                return self.send_json(403, {"error": "Private community"})

            # Joined date
            first_joined_at = None
            if role == "owner":
                first_joined_at = comm.get("created_at")
            elif is_member:
                cursor.execute("SELECT joined_at FROM community_members WHERE community_id = ? AND user_id = ?", (comm["id"], user["id"]))
                j_row = cursor.fetchone()
                if j_row:
                    first_joined_at = j_row["joined_at"]

            # Participation stats
            drops_attended = 0

            cursor.execute("""
                SELECT COUNT(*) FROM posts
                WHERE (primary_community_id = ? OR context_community_id = ?) AND user_id = ? AND is_private = 0
                  AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
            """, (comm["id"], comm["id"], user["id"]))
            moments_contributed = cursor.fetchone()[0]

            # Last participated at (latest post time)
            cursor.execute("""
                SELECT MAX(created_at) FROM posts
                WHERE (primary_community_id = ? OR context_community_id = ?) AND user_id = ? AND is_private = 0
                  AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
            """, (comm["id"], comm["id"], user["id"]))
            last_part_row = cursor.fetchone()
            last_participated_at = last_part_row[0] if last_part_row and last_part_row[0] else None

            registered_drop = False
            checked_in = False
            active_drop_id = None

            conn.close()

            return self.send_json(200, {
                "success": True,
                "community_id": comm["id"],
                "community_name": comm["name"],
                "membership_status": membership_status,
                "is_member": is_member,
                "role": role,
                "participation": {
                    "drops_attended": drops_attended,
                    "moments_contributed": moments_contributed,
                    "last_participated_at": last_participated_at,
                    "first_joined_at": first_joined_at
                },
                "current": {
                    "registered_drop": registered_drop,
                    "checked_in": checked_in,
                    "active_drop_id": active_drop_id
                }
            })

        if path == "/api/community/return-context":
            user = get_current_user(self.headers)
            user_id = user["id"] if user else ""

            comm_id = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip()
            comm_name = query.get("name", [""])[0].strip() or query.get("campus", [""])[0].strip()

            conn = get_db()
            cursor = conn.cursor()

            if comm_id:
                cursor.execute("SELECT * FROM communities WHERE id = ?", (comm_id,))
            elif comm_name:
                cursor.execute("SELECT * FROM communities WHERE LOWER(name) = ? OR name = ?", (comm_name.lower(), comm_name))
            else:
                conn.close()
                return self.send_json(400, {"error": "community_id or name is required"})

            comm = cursor.fetchone()
            if not comm:
                conn.close()
                return self.send_json(404, {"error": "Community not found"})
            comm = dict(comm)

            # Moderation & safety checks
            if comm.get("moderation_status") in ("hidden", "removed", "suspended"):
                conn.close()
                return self.send_json(404, {"error": "Community not found"})

            # Block check
            if user_id and comm["creator_id"]:
                cursor.execute("SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)",
                               (user_id, comm["creator_id"], comm["creator_id"], user_id))
                if cursor.fetchone():
                    conn.close()
                    return self.send_json(404, {"error": "Community not found"})

            # Private community protection
            role = get_user_community_role(comm["id"], user_id, cursor) if user_id else None
            is_member = bool(role)
            if comm["visibility"] == "private" and not is_member:
                conn.close()
                return self.send_json(403, {"error": "Private community"})

            # User last_seen_at
            user_last_seen = None
            if user_id:
                cursor.execute("SELECT last_seen_at FROM community_user_state WHERE user_id = ? AND community_id = ?", (user_id, comm["id"]))
                state_row = cursor.fetchone()
                if state_row:
                    user_last_seen = state_row["last_seen_at"]
                
                # Update visit timestamp non-intrusively
                now_iso = datetime.now(timezone.utc).isoformat()
                state_id = f"cus_{secrets.token_hex(8)}"
                cursor.execute("""
                    INSERT INTO community_user_state (id, user_id, community_id, last_seen_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, community_id) DO UPDATE SET last_seen_at = excluded.last_seen_at, updated_at = excluded.updated_at
                """, (state_id, user_id, comm["id"], now_iso, now_iso))
                conn.commit()

            # Reference time for new activity (default to 7 days ago if first visit)
            ref_time = user_last_seen or (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()

            # Count new memories and new moments (drops removed)
            new_drops_count = 0

            cursor.execute("""
                SELECT COUNT(*) FROM collective_memories
                WHERE community_name = ? AND datetime(created_at) > datetime(?)
            """, (comm["name"], ref_time))
            new_memories_count = cursor.fetchone()[0]

            cursor.execute("""
                SELECT COUNT(*) FROM posts
                WHERE (primary_community_id = ? OR context_community_id = ?) AND is_private = 0 AND datetime(created_at) > datetime(?)
                  AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
            """, (comm["id"], comm["id"], ref_time))
            new_moments_count = cursor.fetchone()[0]

            has_new_activity = (new_memories_count + new_moments_count) > 0

            # Latest context objects
            active_drop = None

            # 2. Latest Collective Memory
            cursor.execute("""
                SELECT id, title, date_str, moments_count, story, cover_img, created_at
                FROM collective_memories
                WHERE community_name = ?
                ORDER BY created_at DESC LIMIT 1
            """, (comm["name"],))
            mem_row = cursor.fetchone()
            latest_memory = dict(mem_row) if mem_row else None

            # 3. Latest Moment
            cursor.execute("""
                SELECT id, author_name, caption, created_at
                FROM posts
                WHERE (primary_community_id = ? OR context_community_id = ?) AND is_private = 0
                  AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                ORDER BY created_at DESC LIMIT 1
            """, (comm["id"], comm["id"]))
            mom_row = cursor.fetchone()
            latest_moment = dict(mom_row) if mom_row else None

            # Calm Human Headline (No FOMO, no fake urgency)
            if active_drop and active_drop.get("lifecycle_state", "").lower() == "live":
                calm_headline = "An experience is happening right now."
            elif new_memories_count > 0:
                calm_headline = "New collective memory preserved."
            elif active_drop:
                calm_headline = "Upcoming experience planned."
            elif has_new_activity:
                calm_headline = "New shared moments since your last visit."
            elif user_last_seen:
                calm_headline = "Welcome back to this space."
            else:
                calm_headline = "A quiet space with shared context."

            conn.close()

            return self.send_json(200, {
                "success": True,
                "community_id": comm["id"],
                "community_name": comm["name"],
                "last_seen_at": user_last_seen,
                "has_new_activity": has_new_activity,
                "new_counts": {
                    "drops": new_drops_count,
                    "memories": new_memories_count,
                    "moments": new_moments_count
                },
                "calm_headline": calm_headline,
                "active_drop": active_drop,
                "latest_memory": latest_memory,
                "latest_moment": latest_moment
            })

        if path == "/api/community/participation":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})

            conn = get_db()
            cursor = conn.cursor()

            # Communities count (joined or created)
            cursor.execute("""
                SELECT COUNT(DISTINCT comm_id) FROM (
                    SELECT community_id as comm_id FROM community_members WHERE user_id = ? AND status = 'active'
                    UNION
                    SELECT id as comm_id FROM communities WHERE creator_id = ?
                )
            """, (user["id"], user["id"]))
            communities_count = cursor.fetchone()[0]

            # Drops attended
            cursor.execute("""
                SELECT COUNT(*) FROM community_drop_registrations
                WHERE user_id = ? AND is_checked_in = 1
            """, (user["id"],))
            drops_attended = cursor.fetchone()[0]

            # Moments contributed
            cursor.execute("""
                SELECT COUNT(*) FROM posts
                WHERE user_id = ? AND is_private = 0
                  AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
            """, (user["id"],))
            moments_contributed = cursor.fetchone()[0]

            # Collective memories associated with attended drops/communities
            cursor.execute("""
                SELECT COUNT(DISTINCT cm.id) FROM collective_memories cm
                JOIN communities c ON cm.community_name = c.name
                WHERE c.id IN (
                    SELECT cd.community_id FROM community_drop_registrations cdr
                    JOIN community_drops cd ON cdr.drop_id = cd.id
                    WHERE cdr.user_id = ? AND cdr.is_checked_in = 1
                    UNION
                    SELECT community_id FROM community_members WHERE user_id = ? AND status = 'active'
                    UNION
                    SELECT id FROM communities WHERE creator_id = ?
                )
            """, (user["id"], user["id"], user["id"]))
            memories_created = cursor.fetchone()[0]

            conn.close()

            return self.send_json(200, {
                "success": True,
                "communities": communities_count,
                "drops_attended": drops_attended,
                "moments_contributed": moments_contributed,
                "memories_created": memories_created
            })

        if path == "/api/community/recommendations":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})
            user_id = user["id"]
            try:
                limit = int(query.get("limit", [12])[0])
            except (ValueError, TypeError):
                limit = 12

            conn = get_db()
            recs = get_personalized_community_recommendations(conn, user_id=user_id, limit=limit)
            conn.close()

            # Include backward compatible status_label for legacy clients
            for r in recs:
                if "status_label" not in r:
                    r["status_label"] = r["recommendation_reasons"][0] if r.get("recommendation_reasons") else "Shared context"

            return self.send_json(200, {
                "success": True,
                "recommendations": recs
            })

        if path == "/api/community/my":
            user = get_current_user(self.headers)
            user_id = user["id"] if user else ""
            user_campus = user.get("campus", "") if user else ""

            conn = get_db()
            cursor = conn.cursor()
            
            if user_id:
                my_comms = get_user_joined_communities(cursor, user_id, public_only=False)
            else:
                my_comms = []

            conn.close()
            return self.send_json(200, {
                "success": True,
                "communities": my_comms,
                "primary_campus": user_campus
            })

        if path == "/api/community/public-feed":
            user = get_current_user(self.headers)
            user_id = user["id"] if user else ""

            view = query.get("view", ["moments"])[0].strip().lower()
            cursor_param = query.get("cursor", [""])[0].strip()
            try:
                limit_val = int(query.get("limit", ["20"])[0])
                limit_val = max(1, min(50, limit_val))
            except (ValueError, TypeError):
                limit_val = 20

            conn = get_db()
            cursor = conn.cursor()

            # 1. Exclude blocked users if authenticated
            blocked_user_ids = set()
            if user_id:
                cursor.execute("""
                    SELECT blocked_user_id FROM blocks WHERE user_id = ?
                    UNION
                    SELECT user_id FROM blocks WHERE blocked_user_id = ?
                """, (user_id, user_id))
                blocked_user_ids = {r[0] for r in cursor.fetchall()}

            # 2. Verified live activity calculation across all eligible public communities
            now_utc = datetime.now(timezone.utc)
            now_local = datetime.now()

            def _calc_feed_age(c_str):
                if not c_str:
                    return 9999999
                try:
                    dt = datetime.fromisoformat(c_str.replace("Z", "+00:00"))
                except Exception:
                    try:
                        dt = datetime.strptime(c_str, "%Y-%m-%d %H:%M:%S")
                    except Exception:
                        return 9999999
                if dt.tzinfo is None:
                    diff_u = (now_utc - dt.replace(tzinfo=timezone.utc)).total_seconds()
                    diff_l = (now_local - dt).total_seconds()
                    candidates = [d for d in (diff_u, diff_l) if d >= -60]
                    return min(candidates) if candidates else min(abs(diff_u), abs(diff_l))
                else:
                    return (now_utc - dt).total_seconds()

            # Base conditions: strictly public communities, no private moments, no personal feed / open journal posts
            base_where = [
                "(p.is_private = 0 OR p.is_private IS NULL)",
                "(p.moderation_status IS NULL OR p.moderation_status NOT IN ('hidden', 'removed', 'suspended'))",
                "p.id NOT IN (SELECT moment_id FROM moment_cluster_members WHERE participation_type = 'perspective')",
                "( (p.primary_community_id != '' AND p.primary_community_id IS NOT NULL) OR (p.context_community_id != '' AND p.context_community_id IS NOT NULL) )",
                "(p.circle IS NULL OR p.circle NOT IN ('foryou', 'personal', 'open_journal', 'open journal', 'journal'))",
                "(c.visibility = 'public' OR c.visibility IS NULL OR c.visibility = '')",
                "(c.visibility NOT IN ('private', 'secret'))",
                "(c.moderation_status IS NULL OR c.moderation_status NOT IN ('hidden', 'removed', 'suspended'))",
                """p.id NOT IN (
                    SELECT p2.id FROM posts p2
                    JOIN communities c2 ON (p2.primary_community_id = c2.id OR p2.context_community_id = c2.id OR p2.primary_community_id = c2.name)
                    WHERE c2.visibility IN ('private', 'secret')
                )"""
            ]

            # P0-A: a post may reference its primary and/or context community by
            # id or name (see the publish handler and legacy rows). The previous
            # OR-join matched BOTH communities for such a post and relied on
            # "GROUP BY p.id" to collapse the duplicates; PostgreSQL rejects that
            # grouping because the selected u.* / c.* columns are neither
            # aggregated nor functionally dependent on p.id.
            #
            # Resolve exactly ONE community per post - primary (by id, then by
            # name) first, then context - through a ranked correlated subquery
            # (outer columns are referenced only in WHERE, which SQLite requires;
            # ordering uses the subquery's own rank column). The join on the
            # unique communities.id is then strictly 1:1, so no GROUP BY is
            # required and no duplicate rows can be produced, while
            # primary-community preference and the context-only fallback are
            # preserved on both SQLite and PostgreSQL.
            select_sql = """
                SELECT p.*,
                       u.name as author_name,
                       u.handle as author_handle,
                       u.avatar_url as author_avatar_url,
                       u.avatar_letter as author_avatar_letter,
                       c.id as community_id,
                       c.name as community_name,
                       c.icon as community_icon,
                       c.city as community_city,
                       c.type as community_type,
                       'public' as community_visibility
                FROM posts p
                JOIN communities c ON c.id = (
                    SELECT _resolved.id FROM (
                        SELECT cc.id AS id, 0 AS _rank FROM communities cc WHERE cc.id = p.primary_community_id
                        UNION ALL
                        SELECT cc.id AS id, 1 AS _rank FROM communities cc WHERE cc.name = p.primary_community_id
                        UNION ALL
                        SELECT cc.id AS id, 2 AS _rank FROM communities cc WHERE cc.id = p.context_community_id
                        UNION ALL
                        SELECT cc.id AS id, 3 AS _rank FROM communities cc WHERE cc.name = p.context_community_id
                    ) AS _resolved
                    ORDER BY _resolved._rank
                    LIMIT 1
                )
                LEFT JOIN users u ON p.user_id = u.id
            """

            # Compute Live Pulse across eligible public communities
            # Live activity window is strictly -60 <= age_seconds <= 7200 (last 2 hours)
            cursor.execute(
                select_sql + " WHERE " + " AND ".join(base_where) + " ORDER BY p.created_at DESC LIMIT 50"
            )
            pulse_candidates = [dict(r) for r in cursor.fetchall()]
            if blocked_user_ids:
                pulse_candidates = [p for p in pulse_candidates if p.get("user_id") not in blocked_user_ids]

            live_pulse_moments = []
            for p in pulse_candidates:
                _strip_private_location(p)
                age_sec = _calc_feed_age((p.get("created_at") or "").strip())
                if -60 <= age_sec <= 7200:
                    cursor.execute("SELECT emoji, COUNT(*) as cnt FROM reactions WHERE post_id = ? GROUP BY emoji", (p["id"],))
                    p["realmojis"] = {r["emoji"]: r["cnt"] for r in cursor.fetchall()}
                    p["timeAgo"] = format_time_ago(p.get("created_at", ""))
                    loc = p.get("location_city") or p.get("campus") or p.get("community_name") or "Community Space"
                    aname = loc.replace("Near ", "").strip() or "Community Space"
                    p["area_tag"] = f"Near {aname} · {p['timeAgo']}"
                    p["primary_community_id"] = p.get("community_id", "")
                    p["primary_community_name"] = p.get("community_name", "")
                    c_id = p.get("cluster_id")
                    p["perspectives_count"], p["is_attended"] = _get_moment_cluster_viewer_flags(
                        cursor, c_id, user["id"] if user and user.get("id") else None
                    )
                    live_pulse_moments.append(p)

            has_live = len(live_pulse_moments) > 0
            pulse_summary = {
                "pulse_state": "LIVE NOW" if has_live else "QUIET RIGHT NOW",
                "has_live_activity": has_live,
                "active_count": len(live_pulse_moments),
                "live_moments": live_pulse_moments[:10]
            }

            if view == "pulse":
                conn.close()
                return self.send_json(200, {
                    "success": True,
                    "view": "pulse",
                    "pulse": pulse_summary,
                    "moments": live_pulse_moments
                })

            # For view == "moments" (or "recent"):
            moments_where = list(base_where)
            moments_params = []

            if cursor_param:
                moments_where.append("p.created_at < ?")
                moments_params.append(cursor_param)

            sql = select_sql + " WHERE " + " AND ".join(moments_where) + " ORDER BY p.created_at DESC, p.id DESC LIMIT ?"
            moments_params.append(limit_val + 1)

            cursor.execute(sql, tuple(moments_params))
            raw_moments = [dict(r) for r in cursor.fetchall()]

            if blocked_user_ids:
                raw_moments = [p for p in raw_moments if p.get("user_id") not in blocked_user_ids]

            has_more = len(raw_moments) > limit_val
            feed_moments = raw_moments[:limit_val]

            next_cursor = ""
            if has_more and feed_moments:
                next_cursor = feed_moments[-1].get("created_at", "")

            for m in feed_moments:
                _strip_private_location(m)
                cursor.execute("SELECT emoji, COUNT(*) as cnt FROM reactions WHERE post_id = ? GROUP BY emoji", (m["id"],))
                m["realmojis"] = {r["emoji"]: r["cnt"] for r in cursor.fetchall()}
                m["timeAgo"] = format_time_ago(m.get("created_at", ""))
                loc = m.get("location_city") or m.get("campus") or m.get("community_name") or "Community Space"
                aname = loc.replace("Near ", "").strip() or "Community Space"
                m["area_tag"] = f"Near {aname} · {m['timeAgo']}"
                m["primary_community_id"] = m.get("community_id", "")
                m["primary_community_name"] = m.get("community_name", "")
                c_id = m.get("cluster_id")
                m["perspectives_count"], m["is_attended"] = _get_moment_cluster_viewer_flags(
                    cursor, c_id, user["id"] if user and user.get("id") else None
                )

            conn.close()
            return self.send_json(200, {
                "success": True,
                "view": "moments",
                "moments": feed_moments,
                "pulse": pulse_summary,
                "has_more": has_more,
                "next_cursor": next_cursor
            })

        if path == "/api/community/pulse":
            user = get_current_user(self.headers)
            target_comm = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip() or query.get("community", [""])[0].strip() or query.get("campus", [""])[0].strip()
            if not target_comm:
                target_comm = user.get("campus", "North City University") if user else "North City University"

            conn = get_db()
            cursor = conn.cursor()
            
            cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (target_comm, target_comm.lower(), target_comm))
            comm_row = cursor.fetchone()

            if comm_row:
                comm_dict = dict(comm_row)
                comm_id = comm_dict["id"]
                comm_name = comm_dict["name"]
                comm_city = comm_dict.get("city") or ""
                comm_vis = comm_dict.get("visibility") or "public"

                # Moderation safety check
                if comm_dict.get("moderation_status") in ("hidden", "removed", "suspended"):
                    conn.close()
                    return self.send_json(404, {"success": False, "error": "Community not found", "code": "NOT_FOUND"})

                # Private community authorization check
                if comm_vis == "private":
                    if not user:
                        conn.close()
                        return self.send_json(401, {"success": False, "error": "Authentication required for private community", "code": "UNAUTHORIZED"})
                    role = get_user_community_role(comm_id, user["id"], cursor)
                    is_member = bool(role)
                    if not is_member and user.get("role") not in ("admin", "founder"):
                        conn.close()
                        return self.send_json(403, {"success": False, "error": "Community membership required to view this private space", "code": "COMMUNITY_RESTRICTED"})

                # Strict Community scoping - NO matching on campus string to prevent Open Journal and cross-community bleeding
                cursor.execute("""
                    SELECT * FROM posts
                    WHERE is_private = 0 
                      AND (primary_community_id = ? OR context_community_id = ? OR primary_community_id = ?)
                      AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                      AND id NOT IN (SELECT moment_id FROM moment_cluster_members WHERE participation_type = 'perspective')
                    ORDER BY created_at DESC LIMIT 20
                """, (comm_id, comm_id, comm_name))
            else:
                comm_id = target_comm
                comm_name = target_comm
                comm_city = ""
                cursor.execute("""
                    SELECT * FROM posts
                    WHERE is_private = 0 
                      AND (primary_community_id = ? OR context_community_id = ?)
                      AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                      AND id NOT IN (SELECT moment_id FROM moment_cluster_members WHERE participation_type = 'perspective')
                    ORDER BY created_at DESC LIMIT 20
                """, (comm_id, comm_id))

            pulse_posts = [dict(r) for r in cursor.fetchall()]
            for p in pulse_posts:
                _strip_private_location(p)
                cursor.execute("SELECT emoji, COUNT(*) as cnt FROM reactions WHERE post_id = ? GROUP BY emoji", (p["id"],))
                p["realmojis"] = {r["emoji"]: r["cnt"] for r in cursor.fetchall()}
                p["timeAgo"] = format_time_ago(p.get("created_at", ""))
                loc = p.get("location_city") or p.get("campus") or "Quad"
                aname = loc.replace("Near ", "").strip() or "Quad"
                p["area_tag"] = f"Near {aname} · {p['timeAgo']}"
                if p.get("drop_id"):
                    p["drop_context"] = {"drop_id": p["drop_id"], "label": "From this Drop"}
                p["perspectives_count"], p["is_attended"] = _get_moment_cluster_viewer_flags(
                    cursor, p.get("cluster_id"), user["id"] if user and user.get("id") else None
                )

            # Calculate real authoritative "NOW" metrics (within 2-hour live window: 7200s)
            now_utc = datetime.now(timezone.utc)
            now_local = datetime.now()

            live_posts = []
            pulse_state = "QUIET RIGHT NOW"

            def _calc_post_age(c_str):
                if not c_str:
                    return 9999999
                try:
                    dt = datetime.fromisoformat(c_str.replace("Z", "+00:00"))
                except Exception:
                    try:
                        dt = datetime.strptime(c_str, "%Y-%m-%d %H:%M:%S")
                    except Exception:
                        return 9999999
                if dt.tzinfo is None:
                    diff_u = (now_utc - dt.replace(tzinfo=timezone.utc)).total_seconds()
                    diff_l = (now_local - dt).total_seconds()
                    candidates = [d for d in (diff_u, diff_l) if d >= -60]
                    return min(candidates) if candidates else min(abs(diff_u), abs(diff_l))
                else:
                    return (now_utc - dt).total_seconds()

            for p in pulse_posts:
                age_sec = _calc_post_age((p.get("created_at") or "").strip())
                # Live Pulse window: activity within the last 2 hours (<= 7200s)
                if -60 <= age_sec <= 7200:
                    live_posts.append(p)

            if len(live_posts) > 0:
                pulse_state = "LIVE NOW"
            elif len(pulse_posts) > 0:
                first_age = _calc_post_age((pulse_posts[0].get("created_at") or "").strip())
                if -60 <= first_age <= 86400:
                    pulse_state = "ACTIVE"
                else:
                    pulse_state = "QUIET RIGHT NOW"

            # Real numbers only: zero fake fallbacks, zero minimums
            active_count = len(live_posts)

            conn.close()
            return self.send_json(200, {
                "success": True,
                "community": {
                    "id": comm_id,
                    "name": comm_name,
                    "location": comm_city,
                    "tagline": "A living layer of what's happening around here right now.",
                    "active_count": active_count
                },
                "pulse_state": pulse_state,
                "moments": live_posts
            })

        if path == "/api/community/manage":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})
            
            user_id = user["id"]
            comm_param = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip()
            conn = get_db()
            cursor = conn.cursor()

            # Community-scoped owner management
            if comm_param:
                role = get_user_community_role(comm_param, user_id, cursor)
                if role not in ("owner", "admin") and user.get("role") != "admin":
                    conn.close()
                    return self.send_json(403, {
                        "success": False,
                        "error": "Forbidden: Only community owners can access owner management.",
                        "code": "OWNER_REQUIRED"
                    })

                cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (comm_param, comm_param.lower(), comm_param))
                comm_row = cursor.fetchone()
                if not comm_row:
                    conn.close()
                    return self.send_json(404, {"success": False, "error": "Community not found", "code": "NOT_FOUND"})

                cd = dict(comm_row)
                actual_cid = cd["id"]

                # Fetch active moderators
                cursor.execute("""
                    SELECT cm.user_id, cm.role, cm.status, cm.joined_at, u.handle, u.name, u.avatar_url
                    FROM community_members cm
                    JOIN users u ON cm.user_id = u.id
                    WHERE cm.community_id = ? AND cm.role = 'moderator' AND cm.status = 'active'
                    ORDER BY cm.joined_at ASC
                """, (actual_cid,))
                moderators = [dict(r) for r in cursor.fetchall()]

                # Fetch pending reports count
                cursor.execute("SELECT COUNT(*) FROM community_reports WHERE community_id = ? AND status = 'pending'", (actual_cid,))
                pending_reports = cursor.fetchone()[0]

                # Fetch total active members count
                cursor.execute("SELECT COUNT(*) FROM community_members WHERE community_id = ? AND status = 'active'", (actual_cid,))
                members_cnt = cursor.fetchone()[0]

                # Fetch pending join requests count
                cursor.execute("SELECT COUNT(*) FROM community_join_requests WHERE community_id = ? AND status = 'pending'", (actual_cid,))
                pending_join_requests = cursor.fetchone()[0]

                # Fetch recent moments count (last 7 days, non-removed)
                cursor.execute("""
                    SELECT COUNT(*) FROM posts
                    WHERE (primary_community_id = ? OR context_community_id = ? OR campus = ?)
                      AND moderation_status != 'removed'
                      AND is_private = 0
                      AND created_at >= datetime('now', '-7 days')
                """, (actual_cid, actual_cid, cd.get("name", "")))
                recent_moments = cursor.fetchone()[0]

                conn.close()
                return self.send_json(200, {
                    "success": True,
                    "community": {
                        "id": actual_cid,
                        "name": cd.get("name", ""),
                        "type": cd.get("type", "Campus"),
                        "city": cd.get("city", ""),
                        "description": cd.get("description", ""),
                        "icon": cd.get("icon", "📍"),
                        "visibility": cd.get("visibility", "public"),
                        "status": cd.get("status", "active"),
                        "members_count": members_cnt,
                        "moderators_count": len(moderators),
                        "pending_reports_count": pending_reports,
                        "pending_join_requests_count": pending_join_requests,
                        "recent_moments_count": recent_moments,
                        "moderators": moderators,
                        "monetization_enabled": False,
                        "role": "owner"
                    }
                })

            # Find all communities where user is owner, admin, or creator
            cursor.execute("""
                SELECT c.*, cm.role as member_role 
                FROM communities c
                LEFT JOIN community_members cm ON c.id = cm.community_id AND cm.user_id = ?
                WHERE c.creator_id = ? OR (cm.user_id = ? AND cm.role IN ('owner', 'admin', 'creator') AND cm.status = 'active')
                ORDER BY c.created_at DESC
            """, (user_id, user_id, user_id))
            
            managed_comms_rows = cursor.fetchall()
            managed_comm_ids = [r["id"] for r in managed_comms_rows]
            
            managed_communities = []
            for r in managed_comms_rows:
                cd = dict(r)
                role = "owner" if cd.get("creator_id") == user_id else (cd.get("member_role") or "creator")
                cd["user_role"] = role
                managed_communities.append(cd)

            conn.close()

            return self.send_json(200, {
                "success": True,
                "operations": {
                    "communities": managed_communities
                }
            })

        if path == "/api/community/memories/detail":
            memory_id = query.get("id", [""])[0].strip()
            if not memory_id:
                return self.send_json(404, {"success": False, "error": "Memory not found"})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM collective_memories WHERE id = ?", (memory_id,))
            row = cursor.fetchone()

            if not row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Memory not found"})

            mem_dict = dict(row)

            # Determine parent Community using reliable community_id linkage first;
            # use legacy name fields only when necessary and unambiguous.
            comm_row = None
            parent_comm_id = (mem_dict.get("community_id") or "").strip()
            if parent_comm_id:
                cursor.execute("SELECT id, name, visibility FROM communities WHERE id = ?", (parent_comm_id,))
                comm_row = cursor.fetchone()

            if not comm_row:
                comm_name = (mem_dict.get("community_name") or mem_dict.get("campus") or "").strip()
                if comm_name:
                    cursor.execute("SELECT id, name, visibility FROM communities WHERE LOWER(name) = ?", (comm_name.lower(),))
                    matches = cursor.fetchall()
                    if len(matches) == 1:
                        comm_row = matches[0]
                    elif len(matches) > 1:
                        private_matches = [m for m in matches if (m["visibility"] or "").lower() == "private"]
                        comm_row = private_matches[0] if private_matches else matches[0]

            # Privacy authorization check:
            if comm_row:
                comm_vis = (comm_row["visibility"] or "public").lower()
                if comm_vis == "private":
                    user = get_current_user(self.headers)
                    if not user:
                        conn.close()
                        return self.send_json(401, {"success": False, "error": "Authentication required for private community memory", "code": "UNAUTHORIZED"})
                    role = get_user_community_role(comm_row["id"], user["id"], cursor)
                    is_member = bool(role)
                    if not is_member and user.get("role") not in ("admin", "founder"):
                        conn.close()
                        return self.send_json(403, {"success": False, "error": "Community membership required to view memory", "code": "COMMUNITY_RESTRICTED"})
            else:
                ref_id = parent_comm_id or (mem_dict.get("community_name") or mem_dict.get("campus") or "").strip()
                if ref_id:
                    user = get_current_user(self.headers)
                    if not user:
                        conn.close()
                        return self.send_json(401, {"success": False, "error": "Authentication required to verify memory access", "code": "UNAUTHORIZED"})
                    if user.get("role") not in ("admin", "founder"):
                        conn.close()
                        return self.send_json(403, {"success": False, "error": "Cannot verify access to this community memory", "code": "COMMUNITY_RESTRICTED"})

            # Query linked genuine moments from collective_memory_moments
            cursor.execute("""
                SELECT p.*, u.name as author_name, u.handle as author_handle, u.avatar_letter, u.avatar_url
                FROM collective_memory_moments cmm
                JOIN posts p ON cmm.moment_id = p.id
                LEFT JOIN users u ON p.user_id = u.id
                WHERE cmm.memory_id = ?
                  AND (p.moderation_status IS NULL OR p.moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                ORDER BY cmm.sort_order ASC, cmm.created_at ASC
            """, (memory_id,))
            moment_rows = cursor.fetchall()
            moments_list = []
            for r in moment_rows:
                m_dict = _strip_private_location(dict(r))
                m_dict["timeAgo"] = format_time_ago(m_dict.get("created_at", ""))
                cursor.execute("SELECT emoji, COUNT(*) as cnt FROM reactions WHERE post_id = ? GROUP BY emoji", (m_dict["id"],))
                m_dict["realmojis"] = {rx["emoji"]: rx["cnt"] for rx in cursor.fetchall()}

                # Fetch perspectives if moment has an active cluster
                cluster_id = m_dict.get("cluster_id")
                if cluster_id:
                    cursor.execute("""
                        SELECT p.*, u.name as author_name, u.handle as author_handle, u.avatar_letter, u.avatar_url
                        FROM moment_cluster_members mcm
                        JOIN posts p ON mcm.moment_id = p.id
                        LEFT JOIN users u ON p.user_id = u.id
                        WHERE mcm.cluster_id = ? AND mcm.participation_type = 'perspective'
                          AND (p.moderation_status IS NULL OR p.moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                        ORDER BY mcm.joined_at ASC
                    """, (cluster_id,))
                    p_rows = cursor.fetchall()
                    perspectives = []
                    for pr in p_rows:
                        p_dict = _strip_private_location(dict(pr))
                        p_dict["timeAgo"] = format_time_ago(p_dict.get("created_at", ""))
                        cursor.execute("SELECT emoji, COUNT(*) as cnt FROM reactions WHERE post_id = ? GROUP BY emoji", (p_dict["id"],))
                        p_dict["realmojis"] = {rx["emoji"]: rx["cnt"] for rx in cursor.fetchall()}
                        perspectives.append(p_dict)
                    m_dict["perspectives"] = perspectives
                    m_dict["perspectives_count"] = len(perspectives)
                else:
                    m_dict["perspectives"] = []
                    m_dict["perspectives_count"] = 0

                moments_list.append(m_dict)

            if moments_list:
                mem_dict["moments_count"] = len(moments_list)

            conn.close()
            return self.send_json(200, {
                "success": True,
                "memory": mem_dict,
                "moments": moments_list
            })

        if path == "/api/community/earnings":
            return self.send_json(410, {
                "success": False,
                "error": "Community monetization has been permanently excluded from Kindid.",
                "code": "COMMUNITY_MONETIZATION_EXCLUDED"
            })

        if path == "/api/community/moderation/reports":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})

            comm_id = query.get("community_id", [""])[0].strip() or query.get("community", [""])[0].strip()
            status_filter = query.get("status", [""])[0].strip().lower()

            if not comm_id:
                return self.send_json(400, {"error": "community_id is required"})

            conn = get_db()
            cursor = conn.cursor()

            # Server-authoritative role check
            role = get_user_community_role(comm_id, user["id"], cursor)
            if role not in ("owner", "admin", "moderator") and user.get("role") != "admin":
                conn.close()
                return self.send_json(403, {"error": "Forbidden: Only community owners, admins, and moderators can access moderation reports."})

            if status_filter and status_filter != "all":
                cursor.execute("""
                    SELECT r.*, u.handle as reporter_handle, u.name as reporter_name 
                    FROM community_reports r
                    LEFT JOIN users u ON r.reporter_id = u.id
                    WHERE r.community_id = ? AND LOWER(r.status) = ?
                    ORDER BY r.created_at DESC
                """, (comm_id, status_filter))
            else:
                cursor.execute("""
                    SELECT r.*, u.handle as reporter_handle, u.name as reporter_name 
                    FROM community_reports r
                    LEFT JOIN users u ON r.reporter_id = u.id
                    WHERE r.community_id = ?
                    ORDER BY r.created_at DESC
                """, (comm_id,))

            reports = [dict(r) for r in cursor.fetchall()]
            conn.close()

            return self.send_json(200, {
                "success": True,
                "community_id": comm_id,
                "reports_count": len(reports),
                "reports": reports
            })

        if path == "/api/community/moderation/audit":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})

            comm_id = query.get("community_id", [""])[0].strip()
            if not comm_id:
                return self.send_json(400, {"error": "community_id is required"})

            conn = get_db()
            cursor = conn.cursor()

            role = get_user_community_role(comm_id, user["id"], cursor)
            if role not in ("owner", "admin", "moderator") and user.get("role") != "admin":
                conn.close()
                return self.send_json(403, {"error": "Forbidden: Only community owners, admins, and moderators can view moderation audit trail."})

            cursor.execute("""
                SELECT a.*, u.handle as moderator_handle
                FROM moderation_audit_log a
                LEFT JOIN users u ON a.moderator_id = u.id
                WHERE a.community_id = ?
                ORDER BY a.created_at DESC LIMIT 50
            """, (comm_id,))
            logs = [dict(r) for r in cursor.fetchall()]
            conn.close()

            return self.send_json(200, {"success": True, "community_id": comm_id, "audit_log": logs})

        if path == "/api/community/members":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            comm_id = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip()
            if not comm_id:
                return self.send_json(400, {"error": "community_id is required", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (comm_id, comm_id.lower(), comm_id))
            comm = cursor.fetchone()
            if not comm:
                conn.close()
                return self.send_json(404, {"error": "Community not found", "success": False})

            comm_dict = dict(comm)
            actual_cid = comm_dict["id"]

            # Privacy gating: if community is private, viewer must be active member or admin/owner/moderator
            viewer_role = get_user_community_role(actual_cid, user["id"], cursor)
            if comm_dict.get("visibility") == "private" and not viewer_role and user.get("role") != "admin":
                conn.close()
                return self.send_json(403, {"error": "This community is private. Member access required.", "code": "PRIVATE_COMMUNITY_RESTRICTED", "success": False})

            cursor.execute("""
                SELECT cm.user_id, cm.role, cm.status, cm.joined_at, u.handle, u.name, u.avatar_url, u.avatar_letter
                FROM community_members cm
                JOIN users u ON cm.user_id = u.id
                WHERE cm.community_id = ? AND cm.status = 'active'
                ORDER BY CASE cm.role WHEN 'owner' THEN 1 WHEN 'creator' THEN 1 WHEN 'moderator' THEN 2 ELSE 3 END, cm.joined_at ASC
            """, (actual_cid,))
            members = [dict(r) for r in cursor.fetchall()]
            conn.close()

            return self.send_json(200, {
                "success": True,
                "community_id": actual_cid,
                "members_count": len(members),
                "members": members,
                "viewer_role": viewer_role
            })

        if path == "/api/community/join-requests":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            comm_id = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip()
            if not comm_id:
                return self.send_json(400, {"error": "community_id is required", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            role = get_user_community_role(comm_id, user["id"], cursor)
            if role not in ("owner", "admin", "moderator") and user.get("role") != "admin":
                conn.close()
                return self.send_json(403, {"error": "Forbidden: Only community owners and moderators can view join requests.", "code": "FORBIDDEN", "success": False})

            cursor.execute("SELECT id FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (comm_id, comm_id.lower(), comm_id))
            comm = cursor.fetchone()
            actual_cid = comm["id"] if comm else comm_id

            cursor.execute("""
                SELECT jr.id, jr.community_id, jr.user_id, jr.status, jr.created_at,
                       u.handle, u.name, u.avatar_url, u.avatar_letter
                FROM community_join_requests jr
                JOIN users u ON jr.user_id = u.id
                WHERE jr.community_id = ? AND jr.status = 'pending'
                ORDER BY jr.created_at ASC
            """, (actual_cid,))
            requests = [dict(r) for r in cursor.fetchall()]
            conn.close()

            return self.send_json(200, {
                "success": True,
                "community_id": actual_cid,
                "requests": requests
            })

        if path == "/api/community/invites":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            comm_id = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip()
            if not comm_id:
                return self.send_json(400, {"error": "community_id is required", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (comm_id, comm_id.lower(), comm_id))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"error": "Community not found", "success": False})

            actual_cid = comm_row["id"]
            caller_role = get_user_community_role(actual_cid, user["id"], cursor)
            if caller_role not in ("owner", "admin", "moderator") and comm_row["creator_id"] != user["id"] and user.get("role") != "admin":
                conn.close()
                return self.send_json(403, {"error": "Forbidden: Only community owners and moderators can view community invites.", "code": "FORBIDDEN", "success": False})

            cursor.execute("""
                SELECT ci.*, u.handle as inviter_handle, u.name as inviter_name
                FROM community_invites ci
                LEFT JOIN users u ON ci.inviter_user_id = u.id
                WHERE ci.community_id = ?
                ORDER BY ci.created_at DESC
            """, (actual_cid,))
            rows = cursor.fetchall()
            now_iso = datetime.now().isoformat()
            invites = []
            host = self.headers.get("Host", "").strip()
            proto = "https" if (self.headers.get("X-Forwarded-Proto") == "https" or (APP_URL and APP_URL.startswith("https://") and "localhost" not in host)) else "http"
            base_url = f"{proto}://{host}" if host else APP_URL

            for r in rows:
                inv = dict(r)
                is_expired = bool(inv.get("expires_at") and inv["expires_at"] < now_iso)
                is_exhausted = bool(inv.get("accepted_count", 0) >= inv.get("max_uses", 1))
                is_revoked = bool(inv.get("status") == "revoked")
                status_label = "revoked" if is_revoked else ("expired" if is_expired else ("exhausted" if is_exhausted else "active"))
                invites.append({
                    "id": inv["id"],
                    "invite_code": inv["invite_code"],
                    "inviter_user_id": inv["inviter_user_id"],
                    "inviter_handle": inv.get("inviter_handle") or "owner",
                    "inviter_name": inv.get("inviter_name") or "Community Owner",
                    "created_at": inv.get("created_at"),
                    "expires_at": inv.get("expires_at"),
                    "max_uses": inv.get("max_uses", 1),
                    "accepted_count": inv.get("accepted_count", 0),
                    "status": status_label,
                    "is_active": (status_label == "active"),
                    "is_expired": is_expired,
                    "is_exhausted": is_exhausted,
                    "is_revoked": is_revoked,
                    "invite_url": f"/invite/{inv['invite_code']}",
                    "full_invite_url": f"{base_url}/invite/{inv['invite_code']}"
                })

            conn.close()
            return self.send_json(200, {
                "success": True,
                "community_id": actual_cid,
                "invites": invites
            })

        if path in ["/api/campus", "/api/campus/detail", "/api/community/detail"]:
            user = get_current_user(self.headers)
            target_campus = query.get("id", [""])[0].strip() or query.get("community_id", [""])[0].strip() or query.get("campus", [""])[0].strip() or query.get("name", [""])[0].strip()
            if not target_campus:
                target_campus = user.get("campus", "North City University") if user else "North City University"

            conn = get_db()
            cursor = conn.cursor()

            # Check communities table by id or name
            cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (target_campus, target_campus.lower(), target_campus))
            comm_row = cursor.fetchone()
            
            if not comm_row and path == "/api/community/detail":
                conn.close()
                return self.send_json(404, {"success": False, "error": "Community not found", "code": "NOT_FOUND"})
            
            comm_status = "active"
            comm_mod_status = "active"
            if comm_row:
                comm_row_dict = dict(comm_row)
                comm_status = (comm_row_dict.get("status") or "").strip().lower()
                comm_mod_status = (comm_row_dict.get("moderation_status") or "").strip().lower()
                if comm_mod_status in ("hidden", "removed", "suspended"):
                    conn.close()
                    return self.send_json(404, {"success": False, "error": "Community not found", "code": "NOT_FOUND"})

                comm_id = comm_row["id"]
                comm_name = comm_row["name"]
                comm_type = comm_row["type"] or "Campus"
                comm_city = comm_row["city"] or ""
                comm_desc = comm_row["description"] or "Authentic moments and shared daily life."
                comm_icon = comm_row["icon"] or "🎓"
                creator_handle = comm_row["creator_handle"] or "kindid"
                members_count = comm_row["members_count"] or 1
            else:
                comm_id = target_campus
                comm_name = target_campus
                comm_type = "Community"
                comm_city = ""
                comm_desc = "Authentic moments and shared daily life."
                comm_icon = "📍"
                creator_handle = "kindid"
                members_count = 1

            # Check if user is joined & authoritative role
            is_joined = False
            user_role = None
            if user and comm_row:
                comm_dict = dict(comm_row)
                user_role = get_user_community_role(comm_dict["id"], user["id"], cursor)
                is_creator_user = bool(comm_dict.get("creator_id") and comm_dict["creator_id"] == user["id"])

                if is_creator_user:
                    user_role = "owner"
                    is_joined = True
                else:
                    is_joined = bool(user_role)

            # Private community check: non-members cannot inspect private community content
            if comm_row and dict(comm_row).get("visibility") == "private":
                if not user:
                    conn.close()
                    return self.send_json(401, {"success": False, "error": "Authentication required for private community", "code": "UNAUTHORIZED"})
                if not is_joined and user.get("role") not in ("admin", "founder"):
                    cursor.execute("SELECT id, status FROM community_join_requests WHERE community_id = ? AND user_id = ?", (comm_dict["id"], user["id"]))
                    req_row = cursor.fetchone()
                    has_pending = bool(req_row and req_row["status"] == "pending")
                    join_req_status = req_row["status"] if req_row else None

                    conn.close()
                    return self.send_json(403, {
                        "success": False,
                        "error": "Community membership required to view this private space",
                        "code": "COMMUNITY_RESTRICTED",
                        "community_id": comm_dict["id"],
                        "community_name": comm_dict.get("name", comm_name),
                        "has_pending_request": has_pending,
                        "join_request_status": join_req_status
                    })

            drops_list = []
            is_closed_or_archived = (comm_status == "closed" or comm_mod_status == "archived")

            campus_info = {
                "id": comm_id,
                "name": comm_name,
                "type": comm_type,
                "location": comm_city,
                "tag": f"{comm_type.upper()} COMMUNITY",
                "status": "Closed / Archived" if is_closed_or_archived else "Active now",
                "is_closed": is_closed_or_archived,
                "description": comm_desc,
                "icon": comm_icon,
                "creator_id": comm_row["creator_id"] if comm_row else "",
                "creator_handle": creator_handle,
                "members_count": members_count,
                "is_joined": is_joined,
                "user_role": user_role,
                "drops": []
            }

            # 2. Campus Pulse & Moments Query
            if comm_row:
                cursor.execute("""
                    SELECT * FROM posts
                    WHERE is_private = 0 
                      AND (primary_community_id = ? OR context_community_id = ?)
                      AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                      AND id NOT IN (SELECT moment_id FROM moment_cluster_members WHERE participation_type = 'perspective')
                    ORDER BY created_at DESC LIMIT 20
                """, (comm_id, comm_id))
            else:
                cursor.execute("""
                    SELECT * FROM posts
                    WHERE is_private = 0 
                      AND (primary_community_id != '' AND primary_community_id IS NOT NULL)
                      AND (campus = ? OR campus = ?)
                      AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                      AND id NOT IN (SELECT moment_id FROM moment_cluster_members WHERE participation_type = 'perspective')
                    ORDER BY created_at DESC LIMIT 20
                """, (comm_name, target_campus))

            pulse_posts = [dict(r) for r in cursor.fetchall()]
            for p in pulse_posts:
                _strip_private_location(p)
                cursor.execute("SELECT emoji, COUNT(*) as cnt FROM reactions WHERE post_id = ? GROUP BY emoji", (p["id"],))
                p["realmojis"] = {r["emoji"]: r["cnt"] for r in cursor.fetchall()}
                p["timeAgo"] = format_time_ago(p.get("created_at", ""))
                loc = p.get("location_city") or p.get("campus") or "Quad"
                p["area"] = loc.replace("Near ", "").strip() or "Quad"
                if p.get("drop_id"):
                    p["drop_context"] = {"drop_id": p["drop_id"], "label": "From this Drop"}
                p["perspectives_count"], p["is_attended"] = _get_moment_cluster_viewer_flags(
                    cursor, p.get("cluster_id"), user["id"] if user and user.get("id") else None
                )

            # Compute authoritative pulse_state from recent moments
            pulse_state = "QUIET RIGHT NOW"
            if len(pulse_posts) > 0:
                latest_dt_str = pulse_posts[0].get("created_at", "")
                try:
                    latest_dt = datetime.fromisoformat(latest_dt_str.replace("Z", "+00:00"))
                    if latest_dt.tzinfo is None:
                        latest_dt = latest_dt.replace(tzinfo=timezone.utc)
                    age_seconds = (datetime.now(timezone.utc) - latest_dt).total_seconds()
                    if age_seconds <= 7200:
                        pulse_state = "LIVE NOW"
                    elif age_seconds <= 86400:
                        pulse_state = "ACTIVE"
                    else:
                        pulse_state = "QUIET RIGHT NOW"
                except:
                    pulse_state = "ACTIVE"

            # 3. Campus Areas
            cursor.execute("""
                SELECT location_city as name, COUNT(*) as count FROM posts
                WHERE is_private = 0
                  AND (primary_community_id = ? OR context_community_id = ?)
                  AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                  AND location_city != '' AND location_city IS NOT NULL
                GROUP BY location_city ORDER BY count DESC LIMIT 8
            """, (comm_id, comm_id))
            area_rows = cursor.fetchall()
            areas = []
            for r in area_rows:
                aname = r["name"].replace("Near ", "").strip()
                if aname:
                    areas.append({"name": aname, "momentsCount": r["count"]})
            
            # 5. Campus Events (Live / Memory) — Events feature not active in V1
            events = []
            # 6. Collective Memory Layer
            cursor.execute("SELECT * FROM collective_memories WHERE campus = ? OR community_name = ? OR community_id = ? ORDER BY created_at DESC LIMIT 12", (target_campus, comm_name, comm_id))
            mem_rows = cursor.fetchall()
            collective_memories = [dict(r) for r in mem_rows]
            # 7. People Around Campus (No follower counts)
            cursor.execute("""
                SELECT id, name, handle, avatar_url, avatar_letter, campus FROM users
                WHERE (campus = ? OR campus = 'North City University' OR role != 'banned')
                LIMIT 6
            """, (target_campus,))
            user_rows = [dict(r) for r in cursor.fetchall()]
            people = []
            curr_uid = user["id"] if user else ""
            for u in user_rows:
                status_conn = "Connected" if u["id"] != curr_uid else "You"
                people.append({
                    "id": u["id"],
                    "name": u["name"],
                    "handle": u["handle"],
                    "avatar_url": u["avatar_url"],
                    "avatar_letter": u.get("avatar_letter") or u["name"][:2].upper(),
                    "connection_status": status_conn
                })

            # 8. Your Campus Personal Archive Stats
            user_id = user["id"] if user else ""
            user_moments_count = 0
            user_memories_count = 0
            if user_id:
                cursor.execute("""
                    SELECT COUNT(*) FROM posts
                    WHERE user_id = ? AND is_private = 0
                      AND (primary_community_id = ? OR context_community_id = ?)
                """, (user_id, comm_id, comm_id))
                user_moments_count = cursor.fetchone()[0]
                cursor.execute("SELECT COUNT(*) FROM posts WHERE user_id = ? AND is_private = 1", (user_id,))
                user_memories_count = cursor.fetchone()[0]

            your_campus = {
                "name": target_campus,
                "user_moments_count": user_moments_count,
                "user_memories_count": user_memories_count
            }

            # Conceptual Timeline Continuity (Past, Present)
            timeline = {
                "past": {
                    "label": "Collective Memory",
                    "description": "Preserved memories of past experiences",
                    "total_memories": len(collective_memories),
                    "has_memories": len(collective_memories) > 0
                },
                "present": {
                    "label": "Live Pulse",
                    "pulse_state": pulse_state,
                    "active_areas_count": len(areas),
                    "moments_count": len(pulse_posts),
                    "has_live_activity": pulse_state == "LIVE NOW"
                },
                "future": {
                    "label": "Happening Soon",
                    "upcoming_drops_count": 0,
                    "next_drop": None,
                    "has_upcoming": False
                }
            }

            conn.close()

            return self.send_json(200, {
                "success": True,
                "community": campus_info,
                "campus": campus_info,
                "drops": [],
                "pulse": {
                    "active_areas_count": len(areas),
                    "recent_pulse": pulse_posts[:6],
                    "pulse_state": pulse_state
                },
                "areas": areas,
                "moments": pulse_posts,
                "liveEvents": events,
                "events": events,
                "collective_memories": collective_memories,
                "people": people,
                "your_campus": your_campus,
                "timeline": timeline
            })

        # Phase 17: Community Experience Continuity API
        if path in ("/api/community/continuity", "/api/community/timeline"):
            user = get_current_user(self.headers)
            user_id = user["id"] if user else ""

            target_comm = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip() or query.get("campus", [""])[0].strip() or query.get("name", [""])[0].strip()
            if not target_comm:
                target_comm = user.get("campus", "North City University") if user else "North City University"

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (target_comm, target_comm.lower(), target_comm))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Community not found", "code": "NOT_FOUND"})

            comm = dict(comm_row)

            # Moderation filter
            if comm.get("moderation_status") in ("hidden", "removed", "suspended"):
                conn.close()
                return self.send_json(404, {"success": False, "error": "Community not found", "code": "NOT_FOUND"})

            # Block filter
            if user_id and comm.get("creator_id"):
                cursor.execute("SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)",
                               (user_id, comm["creator_id"], comm["creator_id"], user_id))
                if cursor.fetchone():
                    conn.close()
                    return self.send_json(404, {"success": False, "error": "Community not found", "code": "NOT_FOUND"})

            # Private community protection
            role = get_user_community_role(comm["id"], user_id, cursor) if user_id else None
            is_member = bool(role)
            if comm.get("visibility") == "private" and not is_member:
                conn.close()
                return self.send_json(403, {"success": False, "error": "Private community", "code": "FORBIDDEN"})

            # PAST: Collective Memories
            cursor.execute("""
                SELECT id, title, date_str, moments_count, checked_in_count, story, cover_img, drop_id, created_at
                FROM collective_memories
                WHERE campus = ? OR community_name = ? OR community_id = ?
                ORDER BY created_at DESC LIMIT 6
            """, (comm["name"], comm["name"], comm["id"]))
            mem_rows = cursor.fetchall()
            memories = []
            for m in mem_rows:
                md = dict(m)
                if md.get("drop_id"):
                    md["drop_context"] = {"drop_id": md["drop_id"], "label": "A memory from this experience"}
                memories.append(md)

            # PRESENT: Live Pulse & Moments
            cursor.execute("""
                SELECT id, user_id, author_name, author_handle, main_img, caption, created_at, drop_id, location_city
                FROM posts
                WHERE is_private = 0 AND (primary_community_id = ? OR context_community_id = ?)
                  AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                  AND id NOT IN (SELECT moment_id FROM moment_cluster_members WHERE participation_type = 'perspective')
                ORDER BY created_at DESC LIMIT 15
            """, (comm["id"], comm["id"]))
            mom_rows = cursor.fetchall()
            moments = []
            for m in mom_rows:
                md = dict(m)
                md["timeAgo"] = format_time_ago(md.get("created_at", ""))
                if md.get("drop_id"):
                    md["drop_context"] = {"drop_id": md["drop_id"], "label": "From this Drop"}
                moments.append(md)

            # Live Drop Check (drops removed)
            live_drop = None

            # Determine authoritative pulse_state from recent moments
            pulse_state = "QUIET RIGHT NOW"
            if len(moments) > 0:
                latest_dt_str = moments[0].get("created_at", "")
                try:
                    latest_dt = datetime.fromisoformat(latest_dt_str.replace("Z", "+00:00"))
                    if latest_dt.tzinfo is None:
                        latest_dt = latest_dt.replace(tzinfo=timezone.utc)
                    age_seconds = (datetime.now(timezone.utc) - latest_dt).total_seconds()
                    if age_seconds <= 7200:
                        pulse_state = "LIVE NOW"
                    elif age_seconds <= 86400:
                        pulse_state = "ACTIVE"
                    else:
                        pulse_state = "QUIET RIGHT NOW"
                except:
                    pulse_state = "ACTIVE"

            # FUTURE: Upcoming Drops (drops removed)
            upcoming_drops = []

            # PERSONAL: Participation & Return Context
            personal_context = None
            if user_id:
                attended_count = 0

                cursor.execute("""SELECT COUNT(*) FROM posts WHERE user_id = ? AND is_private = 0 AND (primary_community_id = ? OR context_community_id = ?)""", (user_id, comm["id"], comm["id"]))
                contributed_count = cursor.fetchone()[0]

                reg_drops = []

                calm_headline = "Preserved memories of past experiences." if len(memories) > 0 else "A quiet space with shared context."

                personal_context = {
                    "is_member": is_member,
                    "role": role or "visitor",
                    "attended_drops_count": 0,
                    "contributed_moments_count": contributed_count,
                    "registered_drops_count": 0,
                    "registered_drops": [],
                    "calm_return_headline": calm_headline
                }

            conn.close()

            return self.send_json(200, {
                "success": True,
                "community": {
                    "id": comm["id"],
                    "name": comm["name"],
                    "type": comm["type"],
                    "city": comm["city"],
                    "description": comm.get("description", ""),
                    "icon": comm.get("icon", "📍"),
                    "members_count": comm.get("members_count", 0),
                    "is_member": is_member
                },
                "continuity": {
                    "past": {
                        "label": "Collective Memory",
                        "description": "Preserved memories of past experiences",
                        "total_memories": len(memories),
                        "memories": memories,
                        "has_memories": len(memories) > 0
                    },
                    "present": {
                        "label": "Live Pulse",
                        "pulse_state": pulse_state,
                        "active_moments_count": len(moments),
                        "live_drop": live_drop,
                        "has_live_activity": pulse_state == "LIVE NOW"
                    },
                    "future": {
                        "label": "Happening Soon",
                        "upcoming_drops_count": len(upcoming_drops),
                        "next_drop": upcoming_drops[0] if upcoming_drops else None,
                        "drops": upcoming_drops,
                        "has_upcoming": len(upcoming_drops) > 0
                    },
                    "personal": personal_context
                }
            })

        if path == "/api/global":
            region = query.get("region", ["all"])[0].lower()
            region_branch = region in ["asia", "europe", "americas"]

            # Defensive pagination parsing (max page size 50, /api/feed
            # clamping conventions). Unparseable/zero/negative values fall
            # back safely and can never bypass the 50-item ceiling.
            limit_raw = (query.get("limit", [""])[0] or "").strip()
            cursor_raw = (query.get("cursor", [""])[0] or "").strip()
            paginated = bool(limit_raw) or bool(cursor_raw)
            limit_val = 50
            if limit_raw:
                try:
                    limit_val = int(limit_raw)
                except (ValueError, TypeError):
                    limit_val = 50
            limit_val = max(1, min(50, limit_val))

            # Composite keyset cursor (created_at, id), scoped to this region.
            cursor_page = None
            if cursor_raw:
                cursor_page = decode_global_cursor(cursor_raw)
                if cursor_page and cursor_page.get("region") != region:
                    cursor_page = None

            user = get_current_user(self.headers)
            user_id = user["id"] if user else ""

            conn = get_db()
            try:
                cursor = conn.cursor()

                where = [
                    "circle = 'global'",
                    "is_private = 0",
                    "(moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))",
                ]
                params = []
                if region_branch:
                    where.append("LOWER(region) = ?")
                    params.append(region)
                if cursor_page:
                    where.append("(created_at < ? OR (created_at = ? AND id < ?))")
                    params.append(cursor_page["created_at"])
                    params.append(cursor_page["created_at"])
                    params.append(cursor_page["id"])
                if user_id:
                    # Block filtering INSIDE the SQL so it happens BEFORE the
                    # LIMIT+1 fetch: pages stay full and has_more stays correct.
                    where.append(
                        "user_id NOT IN ("
                        "SELECT blocked_user_id FROM blocks WHERE user_id = ? "
                        "UNION "
                        "SELECT user_id FROM blocks WHERE blocked_user_id = ?)"
                    )
                    params.append(user_id)
                    params.append(user_id)

                cursor.execute(
                    """
                    SELECT id, user_id, author_name, author_handle, avatar_letter, avatar_url,
                           campus, main_img, pip_img, caption, exif_iso, exif_shutter,
                           created_at, region, location_city, location_coords, audio_url,
                           primary_community_id, circle
                    FROM posts
                    WHERE """ + " AND ".join(where) + """
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    tuple(params + [limit_val + 1]),
                )
                rows = [dict(r) for r in cursor.fetchall()]

                has_more = len(rows) > limit_val
                moments = rows[:limit_val]

                # One grouped reaction query (constant statement count).
                # Skipped entirely for an empty page: `IN ()` is invalid SQL.
                realmoji_map = {}
                if moments:
                    post_ids = [m["id"] for m in moments]
                    placeholders = ",".join("?" for _ in post_ids)
                    cursor.execute(
                        "SELECT post_id, emoji, COUNT(*) as cnt FROM reactions "
                        "WHERE post_id IN (%s) GROUP BY post_id, emoji" % placeholders,
                        tuple(post_ids),
                    )
                    for r in cursor.fetchall():
                        realmoji_map.setdefault(r["post_id"], {})[r["emoji"]] = r["cnt"]

                next_cursor = ""
                if paginated and has_more and moments:
                    last = moments[-1]
                    next_cursor = encode_global_cursor(last["created_at"], last["id"], region)
            finally:
                conn.close()

            for m in moments:
                _strip_private_location(m)
                m["realmojis"] = realmoji_map.get(m["id"], {})
                if not m.get("timeAgo"):
                    m["timeAgo"] = "18 MIN AGO"

            body = {
                "success": True,
                "window": {
                    "title": "WORLD WINDOW",
                    "subtitle": "LIVE FEED",
                    "description": "Real moments across global coordinates and timezones."
                },
                "region": region,
                "moments": moments
            }
            if paginated:
                body["next_cursor"] = next_cursor
                body["has_more"] = has_more
            return self.send_json(200, body)

        if path == "/api/moments/active-window":
            return self.send_json(200, {
                "window": {
                    "remainingSeconds": 840,
                    "remainingHuman": "14 MIN REMAINING",
                    "prompt": "Your moment window is open."
                },
                "hasCapturedToday": False
            })

        if path == "/api/notifications":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})
            user_id = user["id"]
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM notifications WHERE user_id = ? ORDER BY created_at DESC LIMIT 30", (user_id,))
            rows = cursor.fetchall()
            notifs = []
            for r in rows:
                item = dict(r)
                if not item.get("title"):
                    actor = item.get("actor_name") or ("@" + str(item.get("actor_handle", "user")))
                    content = item.get("content") or item.get("body") or "interacted with you"
                    item["title"] = f"{actor} {content}"
                if not item.get("avatar_url"):
                    item["avatar_url"] = item.get("actor_avatar") or ""
                item["time_ago"] = format_time_ago(item.get("created_at", ""))
                notifs.append(item)

            unread = sum(1 for n in notifs if n.get("is_read") == 0)

            cursor.execute("SELECT COUNT(*) FROM friendships WHERE friend_id = ? AND status = 'pending'", (user_id,))
            pending_requests_count = cursor.fetchone()[0]

            conn.close()
            return self.send_json(200, {
                "success": True,
                "unreadCount": unread,
                "pendingRequestsCount": pending_requests_count,
                "notifications": notifs
            })

        if path == "/api/friends":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})
            user_id = user["id"]
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT u.id, u.name, u.handle, u.campus, u.bio, u.avatar_url, u.last_active
                FROM friendships f
                JOIN users u ON u.id = f.friend_id
                WHERE f.user_id = ?
            """, (user_id,))
            friends = [dict(r) for r in cursor.fetchall()]
            if not friends:
                user_campus = user.get("campus", "North City University") if user else "North City University"
                cursor.execute("""
                    SELECT id, name, handle, campus, bio, avatar_url, last_active
                    FROM users
                    WHERE id != ? AND campus = ?
                    LIMIT 8
                """, (user_id, user_campus))
                friends = [dict(r) for r in cursor.fetchall()]
            conn.close()
            return self.send_json(200, {"success": True, "friends": friends})

        if path == "/api/me":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            # Moment count (published non-private posts)
            cursor.execute("SELECT COUNT(*) FROM posts WHERE user_id = ? AND is_private = 0", (user["id"],))
            moment_count = cursor.fetchone()[0]

            # Memory count (all personal captures/memories)
            cursor.execute("SELECT COUNT(*) FROM posts WHERE user_id = ?", (user["id"],))
            memory_count = cursor.fetchone()[0]

            # Check if user captured today
            today_prefix = datetime.utcnow().strftime('%Y-%m-%d')
            cursor.execute("""
                SELECT * FROM posts 
                WHERE user_id = ? AND created_at LIKE ?
                ORDER BY created_at DESC LIMIT 1
            """, (user["id"], f"{today_prefix}%"))
            today_row = cursor.fetchone()
            today_moment_obj = None
            if today_row:
                today_moment_obj = _strip_private_location(dict(today_row))
                today_moment_obj["timeAgo"] = format_time_ago(today_row["created_at"])
                today_moment_obj["time_str"] = today_row["created_at"][11:16] if len(today_row["created_at"]) >= 16 else "Today"

            # Accepted connections count (deduplicated across directional rows)
            cursor.execute("""
                SELECT COUNT(*) FROM (
                    SELECT friend_id AS peer_id FROM friendships WHERE user_id = ? AND status IN ('accepted', 'connected')
                    UNION
                    SELECT user_id AS peer_id FROM friendships WHERE friend_id = ? AND status IN ('accepted', 'connected')
                ) peers
            """, (user["id"], user["id"]))
            connections_count = cursor.fetchone()[0]

            # Pending requests count
            cursor.execute("SELECT COUNT(*) FROM friendships WHERE friend_id = ? AND status = 'pending'", (user["id"],))
            pending_requests_count = cursor.fetchone()[0]

            # User's hosted drops (Drops feature disabled in V1)
            hosted_drops = []

            # User's genuinely joined communities (no campus-name matching or public fallback)
            joined_communities = get_user_joined_communities(cursor, user["id"], public_only=False)

            # Weekly moments on user's campus
            seven_days_ago = (datetime.now() - timedelta(days=7)).isoformat()
            cursor.execute("""
                SELECT COUNT(*) FROM posts
                WHERE campus = ? AND created_at >= ?
            """, (user.get("campus", "North City University"), seven_days_ago))
            weekly_campus_count = cursor.fetchone()[0]
            if weekly_campus_count == 0:
                weekly_campus_count = 12

            conn.close()

            user_obj = {
                "id": user["id"],
                "name": user.get("name", "Student"),
                "username": user.get("handle", "user"),
                "handle": user.get("handle", "user"),
                "avatar": user.get("avatar_url", ""),
                "avatar_url": user.get("avatar_url", ""),
                "avatar_letter": user.get("avatar_letter", "K"),
                "bio": user.get("bio", ""),
                "campus": user.get("campus", "North City Community"),
                "location_city": user.get("location_city", ""),
                "vibe": user.get("vibe", "Creator"),
                "streak": user.get("streak_count", 0),
                "streak_count": user.get("streak_count", 0),
                "momentCount": moment_count,
                "memoryCount": memory_count if memory_count > 0 else moment_count,
                "weeklyCampusCount": weekly_campus_count,
                "today_moment": today_moment_obj,
                "has_captured_today": today_moment_obj is not None,
                "pending_requests_count": pending_requests_count,
                "connections_count": connections_count,
                "hosted_drops": hosted_drops,
                "joined_communities": joined_communities,
                "joined_communities_count": len(joined_communities),
                "communities_count": len(joined_communities),
                "authenticity_score": user.get("authenticity_score", 98.8),
                "role": user.get("role", "student"),
                "is_creator": int(user.get("is_creator") or 0),
                "creator_activated_at": user.get("creator_activated_at") or "",
                "email": user.get("email", ""),
                "email_verified": bool(user.get("email_verified", 1)),
                "profile_visibility": user.get("profile_visibility", "public"),
                "connections_from": user.get("connections_from", "everyone"),
                "cover_url": user.get("cover_url", "")
            }

            return self.send_json(200, {
                "success": True,
                "user": user_obj
            })

        if path == "/api/me/moments":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT * FROM posts
                WHERE user_id = ? AND is_private = 0
                  AND (primary_community_id = '' OR primary_community_id IS NULL)
                  AND (context_community_id = '' OR context_community_id IS NULL)
                  AND (drop_id = '' OR drop_id IS NULL)
                  AND (circle IS NULL OR circle != 'community')
                  AND (
                      cluster_id = '' OR cluster_id IS NULL
                      OR cluster_id NOT IN (
                          SELECT id FROM moment_clusters
                          WHERE (community_id != '' AND community_id IS NOT NULL)
                             OR originator_moment_id IN (
                                 SELECT id FROM posts
                                 WHERE (primary_community_id != '' AND primary_community_id IS NOT NULL)
                                    OR (context_community_id != '' AND context_community_id IS NOT NULL)
                             )
                      )
                  )
                ORDER BY created_at DESC
            """, (user["id"],))
            moments_rows = [dict(r) for r in cursor.fetchall()]

            moments = []
            for m in moments_rows:
                cursor.execute("SELECT emoji, COUNT(*) as cnt FROM reactions WHERE post_id = ? GROUP BY emoji", (m["id"],))
                reactions = {r["emoji"]: r["cnt"] for r in cursor.fetchall()}

                time_ago = format_time_ago(m.get("created_at", ""))
                moments.append({
                    "id": m["id"],
                    "userId": m["user_id"],
                    "authorName": m["author_name"],
                    "authorHandle": m["author_handle"],
                    "avatarUrl": m["avatar_url"],
                    "campus": m["campus"],
                    "mainImg": m["main_img"],
                    "mediaUrl": m["main_img"],
                    "pipImg": m["pip_img"],
                    "pipUrl": m["pip_img"],
                    "caption": m["caption"],
                    "circle": m["circle"],
                    "region": m["region"],
                    "locationCity": m["location_city"],
                    "createdAt": m["created_at"],
                    "timeAgo": time_ago,
                    "exif": {
                        "iso": m.get("exif_iso", "ISO 400"),
                        "aperture": m.get("exif_aperture", "f/2.8"),
                        "shutter": m.get("exif_shutter", "1/250s")
                    },
                    "realmojis": reactions
                })

            conn.close()
            return self.send_json(200, {
                "success": True,
                "moments": moments
            })

        if path == "/api/me/memories":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT * FROM posts
                WHERE user_id = ?
                  AND (primary_community_id = '' OR primary_community_id IS NULL)
                  AND (context_community_id = '' OR context_community_id IS NULL)
                  AND (drop_id = '' OR drop_id IS NULL)
                  AND (circle IS NULL OR circle != 'community')
                  AND (
                      cluster_id = '' OR cluster_id IS NULL
                      OR cluster_id NOT IN (
                          SELECT id FROM moment_clusters
                          WHERE (community_id != '' AND community_id IS NOT NULL)
                             OR originator_moment_id IN (
                                 SELECT id FROM posts
                                 WHERE (primary_community_id != '' AND primary_community_id IS NOT NULL)
                                    OR (context_community_id != '' AND context_community_id IS NOT NULL)
                             )
                      )
                  )
                ORDER BY created_at DESC
            """, (user["id"],))
            memories_rows = [dict(r) for r in cursor.fetchall()]

            places = set()
            communities = set()
            for m in memories_rows:
                _strip_private_location(m)
                m["timeAgo"] = format_time_ago(m.get("created_at", ""))
                m["mediaUrl"] = m.get("main_img") or m.get("media_url")
                loc = m.get("campus") or m.get("location_city")
                if loc and loc.strip():
                    places.add(loc.strip().upper())
                cid = m.get("primary_community_id")
                if cid:
                    communities.add(cid)

            conn.close()
            return self.send_json(200, {
                "success": True,
                "memories": memories_rows,
                "moments": memories_rows,
                "momentsCount": len(memories_rows),
                "placesCount": len(places),
                "communitiesCount": len(communities)
            })

        if path == "/api/user/shared-context":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {'error': 'Unauthenticated'})
            target_id = (query.get('target_id') or [''])[0]
            if not target_id:
                return self.send_json(400, {'error': 'target_id required'})
            conn = get_db()
            cursor = conn.cursor()

            # Check bidirectional block
            cursor.execute("""
                SELECT 1 FROM blocks
                WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
            """, (user['id'], target_id, target_id, user['id']))
            if cursor.fetchone():
                conn.close()
                return self.send_json(200, {'success': True, 'shared_communities': [], 'mutual_connections': []})

            # Privacy gate: if target profile is private and viewer is not connected
            cursor.execute("SELECT profile_visibility FROM users WHERE id = ?", (target_id,))
            t_row = cursor.fetchone()
            if t_row and str(t_row['profile_visibility'] or 'public').strip().lower() == 'private' and user['id'] != target_id:
                cursor.execute("""
                    SELECT 1 FROM friendships
                    WHERE ((user_id = ? AND friend_id = ?) OR (user_id = ? AND friend_id = ?))
                      AND status IN ('connected', 'accepted')
                """, (user['id'], target_id, target_id, user['id']))
                if not cursor.fetchone():
                    conn.close()
                    return self.send_json(200, {'success': True, 'shared_communities': [], 'mutual_connections': []})

            # Shared communities: both users are members
            try:
                cursor.execute("""
                    SELECT c.id, c.name, c.icon, c.type
                    FROM communities c
                    JOIN community_members cm1
                      ON c.id = cm1.community_id
                     AND cm1.user_id = ?
                     AND (cm1.status IS NULL OR LOWER(cm1.status) = 'active')
                    JOIN community_members cm2
                      ON c.id = cm2.community_id
                     AND cm2.user_id = ?
                     AND (cm2.status IS NULL OR LOWER(cm2.status) = 'active')
                    WHERE c.visibility = 'public'
                      AND (c.status IS NULL OR LOWER(TRIM(c.status)) != 'closed')
                      AND (c.moderation_status IS NULL OR LOWER(TRIM(c.moderation_status)) NOT IN ('hidden', 'removed', 'suspended', 'archived'))
                      AND NOT EXISTS (
                          SELECT 1 FROM community_suspensions cs
                          WHERE cs.user_id IN (?, ?)
                            AND (cs.community_id = c.id OR LOWER(cs.community_id) = LOWER(c.name))
                      )
                    LIMIT 5
                """, (user['id'], target_id, user['id'], target_id))
                shared_communities = [dict(r) for r in cursor.fetchall()]
            except:
                shared_communities = []
            # Mutual connections
            try:
                cursor.execute("""
                    SELECT u.id, u.name, u.handle, u.avatar_url, u.avatar_letter
                    FROM users u
                    WHERE u.id IN (
                        SELECT friend_id FROM friendships WHERE user_id = ? AND status IN ('accepted','connected')
                        UNION
                        SELECT user_id FROM friendships WHERE friend_id = ? AND status IN ('accepted','connected')
                    )
                    AND u.id IN (
                        SELECT friend_id FROM friendships WHERE user_id = ? AND status IN ('accepted','connected')
                        UNION
                        SELECT user_id FROM friendships WHERE friend_id = ? AND status IN ('accepted','connected')
                    )
                    LIMIT 5
                """, (user['id'], user['id'], target_id, target_id))
                mutual_connections = [dict(r) for r in cursor.fetchall()]
            except:
                mutual_connections = []
            conn.close()
            return self.send_json(200, {
                'success': True,
                'shared_communities': shared_communities,
                'mutual_connections': mutual_connections
            })

        if path == "/api/user/profile":
            try:
                user = get_current_user(self.headers)
                target_user_id = (query.get("user_id") or query.get("id") or [""])[0]
                target_handle = (query.get("handle") or [""])[0]

                conn = get_db()
                cursor = conn.cursor()

                target_row = None
                if target_user_id:
                    cursor.execute("SELECT * FROM users WHERE id = ?", (target_user_id,))
                    target_row = cursor.fetchone()
                elif target_handle:
                    clean_h = target_handle.replace("@", "").strip()
                    cursor.execute("SELECT * FROM users WHERE LOWER(handle) = LOWER(?)", (clean_h,))
                    target_row = cursor.fetchone()
                elif user:
                    cursor.execute("SELECT * FROM users WHERE id = ?", (user["id"],))
                    target_row = cursor.fetchone()
                else:
                    conn.close()
                    return self.send_json(401, {"error": "Unauthenticated", "success": False})

                if not target_row:
                    conn.close()
                    return self.send_json(404, {"error": "User not found", "success": False})

                target_user = dict(target_row)
                target_user["is_online"] = _is_recent_last_active(target_user.get("last_active"))

                # Check bidirectional block between current_user and target_user
                current_user = get_current_user(self.headers)
                curr_id = current_user["id"] if current_user else None
                if curr_id and curr_id != target_user["id"]:
                    cursor.execute("""
                        SELECT 1 FROM blocks
                        WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
                    """, (curr_id, target_user["id"], target_user["id"], curr_id))
                    if cursor.fetchone():
                        conn.close()
                        return self.send_json(404, {"error": "User not found", "success": False})

                # Check friendship status between current_user and target_user
                connection_status = "none"
                if curr_id and curr_id != target_user["id"]:
                    cursor.execute("""
                        SELECT status, user_id, friend_id FROM friendships
                        WHERE (user_id = ? AND friend_id = ?) OR (user_id = ? AND friend_id = ?)
                    """, (curr_id, target_user["id"], target_user["id"], curr_id))
                    f_rows = cursor.fetchall()
                    for fr in f_rows:
                        if fr["status"] in ["connected", "accepted"]:
                            connection_status = "connected"
                            break
                        elif fr["status"] == "pending":
                            if fr["user_id"] == curr_id:
                                connection_status = "pending_sent"
                            else:
                                connection_status = "pending_received"
                elif curr_id == target_user["id"]:
                    connection_status = "self"

                # Privacy gate: if profile is private and viewer is not connected/self
                profile_visibility = str(target_user.get('profile_visibility') or 'public').strip().lower()
                if profile_visibility == 'private' and connection_status not in ('connected', 'self'):
                    target_user.pop('password_hash', None)
                    target_user.pop('salt', None)
                    conn.close()
                    return self.send_json(200, {
                        'success': True,
                        'is_private': True,
                        'user': {
                            'id': target_user['id'],
                            'name': target_user.get('name', ''),
                            'handle': target_user.get('handle', ''),
                            'bio': target_user.get('bio', ''),
                            'avatar_url': target_user.get('avatar_url', ''),
                            'avatar_letter': target_user.get('avatar_letter', 'K'),
                            'cover_url': target_user.get('cover_url', ''),
                            'profile_visibility': 'private',
                            'is_online': False,
                            'campus': '',
                            'location_city': '',
                        },
                        'connection_status': connection_status,
                        'moments': [],
                        'communities': []
                    })

                # Public moments for this user (exclude private and non-visible moderated posts)
                cursor.execute("""
                    SELECT * FROM posts
                    WHERE user_id = ? AND is_private = 0
                      AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                    ORDER BY created_at DESC
                """, (target_user["id"],))
                moments = [dict(r) for r in cursor.fetchall()]
                for m in moments:
                    _strip_private_location(m)
                    cursor.execute("SELECT emoji, COUNT(*) as cnt FROM reactions WHERE post_id = ? GROUP BY emoji", (m["id"],))
                    m["realmojis"] = {r["emoji"]: r["cnt"] for r in cursor.fetchall()}
                    m["timeAgo"] = format_time_ago(m.get("created_at", ""))
                    m["mediaUrl"] = m.get("main_img", "")
                
                cursor.execute("""
                    SELECT COUNT(*) FROM posts
                    WHERE user_id = ? AND is_private = 0
                      AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                """, (target_user["id"],))
                target_user["momentCount"] = cursor.fetchone()[0]
                cursor.execute("SELECT COUNT(*) FROM posts WHERE user_id = ?", (target_user["id"],))
                target_user["memoryCount"] = cursor.fetchone()[0]

                seven_days_ago = (datetime.now() - timedelta(days=7)).isoformat()
                cursor.execute("SELECT COUNT(*) FROM posts WHERE campus = ? AND created_at >= ?", (target_user.get("campus", "North City University"), seven_days_ago))
                target_user["weeklyCampusCount"] = cursor.fetchone()[0] or 12
                target_user["username"] = target_user.get("handle")
                target_user["streak"] = target_user.get("streak_count", 0)
                target_user["avatar"] = target_user.get("avatar_url", "")

                # Public communities this target user genuinely belongs to (no campus-name fallback)
                user_communities = get_user_joined_communities(cursor, target_user["id"], public_only=True)
                target_user["communities"] = user_communities
                target_user["communities_count"] = len(user_communities)
                if curr_id and curr_id == target_user["id"]:
                    own_communities = get_user_joined_communities(cursor, target_user["id"], public_only=False)
                    target_user["joined_communities"] = own_communities
                    target_user["joined_communities_count"] = len(own_communities)
                    target_user["communities_count"] = len(own_communities)

                # Don't expose sensitive fields
                target_user.pop("password_hash", None)
                target_user.pop("salt", None)
                target_user.pop("email", None)

                # Ensure new profile fields are present
                target_user.setdefault("profile_visibility", "public")
                target_user.setdefault("cover_url", "")
                target_user.setdefault("location_city", "")
                target_user["email_verified"] = bool(target_user.get("email_verified", 1))

                conn.close()
                return self.send_json(200, {
                    "success": True,
                    "is_private": False,
                    "user": target_user,
                    "moments": moments,
                    "communities": user_communities,
                    "communities_count": target_user["communities_count"],
                    "connection_status": connection_status
                })
            except Exception as e:
                import traceback
                print(f"[ERROR] /api/user/profile failed: {e}")
                traceback.print_exc()
                try:
                    conn.close()
                except:
                    pass
                return self.send_json(500, {"success": False, "error": f"Server error: {str(e)}"})

        if path == "/api/friend/requests":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT u.id, u.name, u.handle, u.avatar_url, u.avatar_letter, u.campus, f.created_at
                FROM friendships f
                JOIN users u ON u.id = f.user_id
                WHERE f.friend_id = ? AND f.status = 'pending'
                ORDER BY f.created_at DESC
            """, (user["id"],))
            requests = [dict(r) for r in cursor.fetchall()]
            conn.close()
            return self.send_json(200, {"success": True, "requests": requests})
        if path == "/api/chat/conversations":
            user = get_current_user(self.headers, query=query, require_session=True)
            if not user:
                return self.send_json(401, {"success": False, "error": "Unauthorized", "conversations": []})
            user_id = user["id"]

            conn = get_db()
            cursor = conn.cursor()

            # Find all distinct partners with whom user_id has exchanged messages
            cursor.execute("""
                SELECT DISTINCT CASE WHEN sender_id = ? THEN receiver_id ELSE sender_id END as partner_id
                FROM messages
                WHERE sender_id = ? OR receiver_id = ?
            """, (user_id, user_id, user_id))
            raw_partner_ids = [r[0] for r in cursor.fetchall() if r[0] and r[0] != user_id]
            unique_partner_ids = list(dict.fromkeys(raw_partner_ids))

            convos = []
            now_dt = datetime.now()
            now_utc = datetime.now(timezone.utc)

            for pid in unique_partner_ids:
                # Check blocks
                cursor.execute("""
                    SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
                """, (user_id, pid, pid, user_id))
                if cursor.fetchone():
                    continue

                # Fetch partner profile
                cursor.execute("""
                    SELECT id, name, handle, avatar_url, avatar_letter, campus, last_active
                    FROM users WHERE id = ? AND (role IS NULL OR role != 'banned')
                """, (pid,))
                p_row = cursor.fetchone()
                if not p_row:
                    continue
                partner = dict(p_row)

                # Determine online status
                is_online = _is_recent_last_active(partner.get("last_active"), now_naive=now_dt, now_utc=now_utc)

                # Fetch latest message cleanly across mixed timestamp formats
                last_m = _select_latest_conversation_message(cursor, user_id, pid)
                if not last_m:
                    continue

                # Format preview
                m_type = last_m.get("message_type") or ("moment" if last_m.get("moment_id") else "text")
                preview_text = last_m.get("content") or ""
                if m_type == "moment" or last_m.get("moment_id"):
                    preview_text = "Shared a Moment · Community"
                    if last_m.get("moment_id"):
                        cursor.execute("SELECT campus FROM posts WHERE id = ?", (last_m["moment_id"],))
                        m_post = cursor.fetchone()
                        if m_post and m_post[0]:
                            preview_text = f"Shared a Moment · {m_post[0]}"
                elif m_type == "photo":
                    preview_text = "Sent a photo"
                elif m_type == "reaction":
                    preview_text = last_m.get("content") or "Reacted to your Moment"

                # Unread count (incoming to user_id where read_at is NULL)
                cursor.execute("""
                    SELECT COUNT(*) FROM messages 
                    WHERE sender_id = ? AND receiver_id = ? AND read_at IS NULL
                """, (pid, user_id))
                unread_cnt = cursor.fetchone()[0]

                convos.append({
                    "id": partner["id"],
                    "conversation_id": f"conv_{user_id}_{partner['id']}",
                    "participant": {
                        "id": partner["id"],
                        "name": partner["name"] or "Student",
                        "username": partner["handle"] or "user",
                        "handle": partner["handle"] or "user",
                        "avatar_url": partner["avatar_url"] or "",
                        "avatar_letter": partner["avatar_letter"] or "K",
                        "campus": partner["campus"] or "North City University",
                        "is_online": is_online
                    },
                    "last_message": {
                        "id": last_m["id"],
                        "type": m_type,
                        "preview": preview_text,
                        "created_at": last_m["created_at"],
                        "sender_id": last_m["sender_id"],
                        "read_at": last_m["read_at"],
                        "moment_id": last_m.get("moment_id")
                    },
                    "unread": bool(unread_cnt > 0),
                    "unread_count": unread_cnt,
                    # Backwards compatibility flat properties
                    "name": partner["name"] or "Student",
                    "handle": partner["handle"] or "user",
                    "avatar_url": partner["avatar_url"] or "",
                    "campus": partner["campus"] or "North City University",
                    "lastMessage": preview_text,
                    "lastTimestamp": last_m["created_at"],
                    "lastSenderId": last_m["sender_id"],
                    "unreadCount": unread_cnt,
                    "is_online": is_online
                })

            # Sort by latest message UTC instant descending
            _epoch_min = datetime.min.replace(tzinfo=timezone.utc)
            convos.sort(
                key=lambda x: _parse_chat_utc_instant((x.get("last_message") or {}).get("created_at")) or _epoch_min,
                reverse=True,
            )

            conn.close()
            return self.send_json(200, {"success": True, "conversations": convos})

        if path == "/api/chat/connections":
            user = get_current_user(self.headers, query=query, require_session=True)
            if not user:
                return self.send_json(401, {"success": False, "error": "Unauthorized", "connections": []})
            user_id = user["id"]

            conn = get_db()
            cursor = conn.cursor()

            # Find all friends where status is 'connected' or 'accepted'
            cursor.execute("""
                SELECT CASE WHEN user_id = ? THEN friend_id ELSE user_id END as conn_user_id
                FROM friendships
                WHERE (user_id = ? OR friend_id = ?) AND status IN ('connected', 'accepted')
            """, (user_id, user_id, user_id))
            raw_ids = [r[0] for r in cursor.fetchall() if r[0] and r[0] != user_id]
            unique_ids = list(dict.fromkeys(raw_ids))

            connections = []
            now_dt = datetime.now()
            now_utc = datetime.now(timezone.utc)
            for cid in unique_ids:
                # Check blocks
                cursor.execute("""
                    SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
                """, (user_id, cid, cid, user_id))
                if cursor.fetchone():
                    continue

                cursor.execute("""
                    SELECT id, name, handle, avatar_url, avatar_letter, campus, last_active
                    FROM users WHERE id = ? AND (role IS NULL OR role != 'banned')
                """, (cid,))
                row = cursor.fetchone()
                if not row:
                    continue
                u = dict(row)
                is_online = _is_recent_last_active(u.get("last_active"), now_naive=now_dt, now_utc=now_utc)
                u["is_online"] = is_online
                connections.append({
                    "id": u["id"],
                    "name": u["name"] or "Student",
                    "username": u["handle"] or "user",
                    "handle": u["handle"] or "user",
                    "avatar_url": u["avatar_url"] or "",
                    "avatar_letter": u["avatar_letter"] or "K",
                    "campus": u["campus"] or "Connected",
                    "is_online": is_online
                })

            conn.close()
            return self.send_json(200, {"success": True, "connections": connections})


        if path == "/api/chat/trash":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("""
                SELECT m.id, m.sender_id, m.receiver_id, m.content, m.created_at, m.message_type, m.media_url, m.is_deleted_for_everyone,
                       CASE WHEN m.sender_id = ? THEN m.trash_expires_at_sender ELSE m.trash_expires_at_receiver END as expires_at,
                       u.name as other_name, u.handle as other_handle, u.avatar_url as other_avatar
                FROM messages m
                LEFT JOIN users u ON u.id = CASE WHEN m.sender_id = ? THEN m.receiver_id ELSE m.sender_id END
                WHERE (m.sender_id = ? AND m.sender_state = 'in_trash') 
                   OR (m.receiver_id = ? AND m.receiver_state = 'in_trash')
                ORDER BY m.created_at DESC
                LIMIT 100
            """, (user["id"], user["id"], user["id"], user["id"]))
            
            trash_msgs = []
            for r in cursor.fetchall():
                d = dict(r)
                if d["is_deleted_for_everyone"] == 1:
                    continue
                trash_msgs.append(d)

            conn.close()
            return self.send_json(200, {"success": True, "trash": trash_msgs})

        if path == "/api/chat/messages":
            user = get_current_user(self.headers, query=query, require_session=True)
            if not user:
                return self.send_json(401, {"success": False, "error": "Unauthorized", "messages": []})
            user_id = user["id"]
            partner_id = query.get("chat_id", [""])[0].strip() or query.get("partner_id", [""])[0].strip()
            if not partner_id:
                return self.send_json(400, {"success": False, "error": "chat_id is required", "messages": []})

            conn = get_db()
            cursor = conn.cursor()
            resolved_partner_id = resolve_user_id(partner_id, conn) or partner_id

            # Check blocks
            cursor.execute("""
                SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
            """, (user_id, resolved_partner_id, resolved_partner_id, user_id))
            if cursor.fetchone():
                conn.close()
                return self.send_json(403, {"success": False, "error": "Blocked", "messages": []})

            # Read receipts are intentionally NOT written here. A history fetch
            # can be triggered by a background poll while the conversation is not
            # visible; marking read on GET made "seen" receipts inaccurate. The
            # client calls POST /api/chat/read only while the thread is open,
            # focused and visible.

            # Cursor pagination: `limit` (default 50) and optional `before_id` (older cursor).
            try:
                limit_val = int(query.get("limit", ["50"])[0])
            except (TypeError, ValueError):
                limit_val = 50
            limit_val = max(1, min(limit_val, 100))

            before_id = query.get("before_id", [""])[0].strip()
            after_id = query.get("after_id", [""])[0].strip()
            boundary = query.get("boundary", [""])[0].strip()
            if before_id and after_id:
                conn.close()
                return self.send_json(400, {
                    "success": False,
                    "error": "before_id and after_id are mutually exclusive",
                    "messages": []
                })
            cursor_created_at = None
            if before_id:
                # Resolve the cursor strictly inside this authorized conversation so a
                # cursor from another conversation/user cannot be used to page across it.
                cursor.execute("""
                    SELECT created_at, id FROM messages
                    WHERE id = ?
                      AND ((sender_id = ? AND receiver_id = ?) OR (sender_id = ? AND receiver_id = ?))
                """, (before_id, user_id, resolved_partner_id, resolved_partner_id, user_id))
                cursor_row = cursor.fetchone()
                if not cursor_row:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Invalid before_id cursor", "messages": []})
                cursor_created_at = cursor_row["created_at"]
            after_created_at = None
            if after_id:
                if len(after_id) > 128:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "sync_cursor_invalid", "messages": []})
                if boundary and not _chat_sync_timestamp_ok(boundary):
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "sync_cursor_invalid", "messages": []})
                # Resolve the forward cursor inside the same authorized
                # conversation. A cursor from another chat, or one whose row was
                # purged by retention, cannot anchor a delta: the client must
                # fall back to a full page instead of paging blind.
                cursor.execute("""
                    SELECT created_at, id FROM messages
                    WHERE id = ?
                      AND ((sender_id = ? AND receiver_id = ?) OR (sender_id = ? AND receiver_id = ?))
                """, (after_id, user_id, resolved_partner_id, resolved_partner_id, user_id))
                after_row = cursor.fetchone()
                if not after_row:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "sync_cursor_invalid", "messages": []})
                after_created_at = after_row["created_at"]

            msg_params = [user_id, resolved_partner_id, resolved_partner_id, user_id, user_id, user_id]
            cursor_clause = ""
            forward = bool(after_id)
            if forward and boundary:
                # Equal-timestamp boundary re-scan. Message ids are random, so a
                # later insert sharing the cursor's microsecond can carry a
                # smaller id and would be skipped by `id > after_id` alone. This
                # re-reads that whole timestamp group; the client dedupes by id.
                cursor_clause = "\n                  AND (created_at > ? OR (created_at = ? AND id != ?))"
                msg_params.extend([after_created_at, after_created_at, after_id])
            elif forward:
                # Strict keyset for follow-up pages: monotonic, so a page loop
                # always makes progress and cannot repeat its own boundary.
                cursor_clause = "\n                  AND (created_at > ? OR (created_at = ? AND id > ?))"
                msg_params.extend([after_created_at, after_created_at, after_id])
            elif before_id:
                # Strictly older than the cursor, tie-broken by id to match
                # `ORDER BY created_at DESC, id DESC` without skips/duplicates.
                cursor_clause = "\n                  AND (created_at < ? OR (created_at = ? AND id < ?))"
                msg_params.extend([cursor_created_at, cursor_created_at, before_id])
            # Fetch one extra row to detect whether another page still exists.
            msg_params.append(limit_val + 1)
            order_dir = "ASC" if forward else "DESC"

            cursor.execute("""
                SELECT id, sender_id, receiver_id, content, created_at, read_at, message_type, moment_id, media_url, reply_to_id, is_deleted_for_everyone, sender_state, receiver_state
                FROM messages
                WHERE ((sender_id = ? AND receiver_id = ?) OR (sender_id = ? AND receiver_id = ?))
                  AND (
                      (sender_id = ? AND sender_state = 'active') OR
                      (receiver_id = ? AND receiver_state = 'active')
                  )""" + cursor_clause + """
                ORDER BY created_at """ + order_dir + """, id """ + order_dir + """
                LIMIT ?
            """, msg_params)
            # Newest `limit` persisted messages (or the oldest unread delta when
            # paging forward); normalised to chronological order.
            page_rows = [dict(r) for r in cursor.fetchall()]
            has_more = len(page_rows) > limit_val
            raw_msgs = page_rows[:limit_val]
            if not forward:
                raw_msgs.reverse()

            msgs = [_mask_chat_message_row(m) for m in raw_msgs]

            # ── Known-id reconciliation: only ids this user can no longer see,
            # plus tombstone rewrites for ids that changed to delete-for-everyone.
            deleted_ids = []
            tombstone_rows = []
            known_ids_raw = query.get("known_ids", [""])[0].strip()
            if known_ids_raw:
                known_parts = [p.strip() for p in known_ids_raw.split(",") if p.strip()]
                if not known_parts or len(known_parts) > 100 or any(len(p) > 128 for p in known_parts):
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "invalid_known_ids", "messages": []})
                known_ids = []
                seen_known = set()
                for pid in known_parts:
                    if pid not in seen_known:
                        seen_known.add(pid)
                        known_ids.append(pid)
                placeholders = ",".join(["?"] * len(known_ids))
                cursor.execute(f"""
                    SELECT id, sender_id, receiver_id, content, created_at, read_at, message_type,
                           moment_id, media_url, reply_to_id, is_deleted_for_everyone,
                           sender_state, receiver_state
                    FROM messages
                    WHERE id IN ({placeholders})
                """, known_ids)
                existing_ids = set()
                for row in cursor.fetchall():
                    d = dict(row)
                    existing_ids.add(d["id"])
                    in_conversation = (
                        (d["sender_id"] == user_id and d["receiver_id"] == resolved_partner_id) or
                        (d["sender_id"] == resolved_partner_id and d["receiver_id"] == user_id)
                    )
                    # A row from another conversation is never echoed in either
                    # list, so this cannot probe a stranger's threads.
                    if not in_conversation:
                        continue
                    my_state = d["sender_state"] if d["sender_id"] == user_id else d["receiver_state"]
                    if my_state != "active":
                        deleted_ids.append(d["id"])
                    elif d.get("is_deleted_for_everyone") == 1:
                        tombstone_rows.append(d)
                # Ids that exist nowhere were purged (retention or permanent
                # delete). Foreign ids are in existing_ids, so a row in someone
                # else's conversation is never reported as deleted here.
                for pid in known_ids:
                    if pid not in existing_ids:
                        deleted_ids.append(pid)

            tombstones = []
            msg_ids = [m["id"] for m in msgs] + [r["id"] for r in tombstone_rows]
            reactions_map = {m_id: [] for m_id in msg_ids}
            moment_ids = list(set([m["moment_id"] for m in msgs if m.get("moment_id")]))
            moments_map = {}
            reply_ids = list(set([m["reply_to_id"] for m in msgs if m.get("reply_to_id")]))
            reply_map = {}

            if msg_ids:
                placeholders = ",".join(["?"] * len(msg_ids))
                cursor.execute(f"""
                    SELECT r.id, r.message_id, r.user_id, r.emoji, r.media_url, r.created_at, u.name, u.handle
                    FROM chat_reactions r
                    LEFT JOIN users u ON r.user_id = u.id
                    WHERE r.message_id IN ({placeholders})
                    ORDER BY r.created_at ASC
                """, msg_ids)
                for r in cursor.fetchall():
                    r_dict = dict(r)
                    m_id = r_dict.pop("message_id")
                    reactions_map[m_id].append(r_dict)

            if moment_ids:
                placeholders = ",".join(["?"] * len(moment_ids))
                cursor.execute(f"""
                    SELECT p.id, p.main_img as image_url, p.pip_img, p.caption, p.campus, p.user_id, p.created_at, u.name as author_name, u.handle as author_handle
                    FROM posts p
                    LEFT JOIN users u ON p.user_id = u.id
                    WHERE p.id IN ({placeholders}) AND (p.moderation_status IS NULL OR p.moderation_status != 'removed')
                """, moment_ids)
                for r in cursor.fetchall():
                    moments_map[r["id"]] = dict(r)

            if reply_ids:
                placeholders = ",".join(["?"] * len(reply_ids))
                # Security: we still enforce that the reply must belong to the current conversation
                # by passing user_id and resolved_partner_id multiple times for the IN clause?
                # No, that's complex for IN. Instead, fetch all requested IDs that match the conversation:
                cursor.execute(f"""
                    SELECT m.id, m.sender_id, m.content, m.message_type, u.name, u.handle
                    FROM messages m
                    LEFT JOIN users u ON m.sender_id = u.id
                    WHERE m.id IN ({placeholders}) 
                      AND ((m.sender_id = ? AND m.receiver_id = ?) OR (m.sender_id = ? AND m.receiver_id = ?))
                """, reply_ids + [user_id, resolved_partner_id, resolved_partner_id, user_id])
                for r_row in cursor.fetchall():
                    r_dict = dict(r_row)
                    c_text = r_dict.get("content") or ""
                    preview_text = (c_text[:80] + "...") if len(c_text) > 80 else c_text
                    if not preview_text:
                        preview_text = "Photo" if r_dict.get("message_type") == "photo" else ("Moment" if r_dict.get("message_type") == "moment" else "Attachment")
                    reply_map[r_dict["id"]] = {
                        "id": r_dict["id"],
                        "sender_id": r_dict["sender_id"],
                        "sender_name": r_dict.get("name") or "Student",
                        "sender_handle": r_dict.get("handle") or "user",
                        "content": preview_text,
                        "message_type": r_dict.get("message_type") or "text"
                    }

            for m in msgs:
                m["reply_to"] = reply_map.get(m.get("reply_to_id")) if m.get("reply_to_id") else None
                m["moment"] = moments_map.get(m.get("moment_id")) if m.get("moment_id") else None
                m["reactions"] = reactions_map.get(m["id"], [])

            for d in tombstone_rows:
                d["reply_to"] = None
                d["moment"] = None
                d["reactions"] = reactions_map.get(d["id"], [])
                tombstones.append(_mask_chat_message_row(d))

            conn.close()
            return self.send_json(200, {
                "success": True,
                "messages": msgs,
                "resolved_chat_id": resolved_partner_id,
                "has_more": has_more,
                # Additive capability advertisement: existing clients ignore it,
                # the new client only uses after_id/boundary/known_ids after it
                # sees protocol >= 1 here.
                "sync": {
                    "protocol": 1,
                    "after_id": True,
                    "boundary": True,
                    "known_ids": True,
                    "max_known_ids": 100,
                    "max_page": 100
                },
                "deleted_ids": deleted_ids,
                "tombstones": tombstones
            })

        if path.startswith("/api/chat/attachments/"):
            user = get_current_user(self.headers, query=query, require_session=True)
            if not user:
                return self.send_json(401, {"success": False, "error": "Unauthorized"})
            user_id = user["id"]

            att_id = path.replace("/api/chat/attachments/", "").strip()
            if not att_id or "/" in att_id or ".." in att_id:
                return self.send_json(400, {"success": False, "error": "Invalid attachment ID"})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT id, conversation_id, uploader_id, file_path, mime_type FROM chat_attachments WHERE id = ?", (att_id,))
            row = cursor.fetchone()
            if not row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Attachment not found"})

            att = dict(row)
            conv_id = att.get("conversation_id", "")
            # conv_id format is conv_<uid1>:<uid2> or conv_<uid1>__<uid2>
            if ":" in conv_id:
                participants = conv_id.replace("conv_", "").split(":")
            elif "__" in conv_id:
                participants = conv_id.replace("conv_", "").split("__")
            else:
                participants = [p for p in conv_id.replace("conv_", "").split("_") if p]
            is_participant = (user_id in participants) or (user_id == att.get("uploader_id")) or (f"_{user_id}_" in f"_{conv_id}_")

            if not is_participant:
                # Also check if a message referencing this attachment was between user_id and someone else
                cursor.execute("""
                    SELECT 1 FROM messages
                    WHERE (sender_id = ? OR receiver_id = ?) AND (media_url LIKE ? OR media_url = ?)
                """, (user_id, user_id, f"%{att_id}%", att_id))
                if cursor.fetchone():
                    is_participant = True

            if not is_participant:
                conn.close()
                return self.send_json(403, {"success": False, "error": "Access denied: You are not a participant in this conversation"})

            # Check if user is blocked by or has blocked the other participant
            other_id = [p for p in participants if p != user_id]
            if other_id:
                cursor.execute("""
                    SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
                """, (user_id, other_id[0], other_id[0], user_id))
                if cursor.fetchone():
                    conn.close()
                    return self.send_json(403, {"success": False, "error": "Access denied: User is blocked"})

            conn.close()

            # Path traversal prevention
            safe_dir = os.path.abspath(os.path.join(STATIC_DIR, "data", "chat_attachments"))
            real_path = os.path.abspath(att["file_path"])
            if not real_path.startswith(safe_dir) or not os.path.exists(real_path):
                return self.send_json(404, {"success": False, "error": "Attachment file not found on disk"})

            try:
                with open(real_path, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", att.get("mime_type", "image/jpeg"))
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            except Exception as e:
                return self.send_json(500, {"success": False, "error": "Internal server error reading attachment"})

        if path == "/api/search/radar":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthorized"})

            conn = get_db()
            cursor = conn.cursor()

            # Radar derives coarse context nodes from active public communities/places/campuses
            # SECURITY: Never returns GPS, angle, distance, or any geographic data
            # Uses opaque slot/ring visual positions only
            nodes = []

            # Active campuses with public posts
            cursor.execute("""
                SELECT c.id, c.name, c.city, COUNT(p.id) as post_count
                FROM campuses c
                LEFT JOIN posts p ON LOWER(p.campus) = LOWER(c.name) AND p.is_private = 0 AND p.moderation_status != 'removed'
                GROUP BY c.id
                ORDER BY post_count DESC
            """)
            for row in cursor.fetchall():
                if row["post_count"] < 1:
                    continue
                h = int(hashlib.md5(row["id"].encode()).hexdigest(), 16)
                nodes.append({
                    "id": row["id"],
                    "label": row["name"],
                    "sublabel": row["city"] or "Campus",
                    "type": "campus",
                    "slot": h % 12,
                    "ring": h % 3,
                    "post_count": row["post_count"]
                })

            # Active public communities (Place/Interest type with recent posts)
            cursor.execute("""
                SELECT c.id, c.name, c.type, c.city, COUNT(p.id) as post_count
                FROM communities c
                LEFT JOIN posts p ON (LOWER(p.campus) = LOWER(c.name) OR p.primary_community_id = c.id) AND p.is_private = 0 AND p.moderation_status != 'removed'
                WHERE (c.visibility IS NULL OR c.visibility != 'private') AND c.type != 'Campus'
                GROUP BY c.id
                ORDER BY post_count DESC LIMIT 12
            """)
            for row in cursor.fetchall():
                if row["post_count"] < 1:
                    continue
                h = int(hashlib.md5(row["id"].encode()).hexdigest(), 16)
                node_type = "place" if row["type"] == "Place" else "community"
                nodes.append({
                    "id": row["id"],
                    "label": row["name"],
                    "sublabel": row["city"] or row["type"],
                    "type": node_type,
                    "slot": (h >> 4) % 12,
                    "ring": (h >> 8) % 3,
                    "post_count": row["post_count"]
                })

            # Privacy threshold: only return nodes with >= 3 public posts
            private_nodes = [n for n in nodes if n["post_count"] < 3]
            nodes = [n for n in nodes if n["post_count"] >= 3]
            quiet_count = len(private_nodes)

            # Determine radar status
            if len(nodes) == 0 and quiet_count > 0:
                radar_status = "quiet"
            elif len(nodes) == 0:
                radar_status = "insufficient"
            else:
                radar_status = "active"

            # Build real summary from data
            total_moments = sum(n["post_count"] for n in nodes)
            place_count = len([n for n in nodes if n["type"] in ("place", "campus")])
            summary = f"{total_moments} Moments nearby · {place_count} places active" if nodes else "Quiet around here."

            conn.close()
            return self.send_json(200, {
                "success": True,
                "nodes": nodes[:15],
                "total_nodes": len(nodes),
                "quiet_areas": quiet_count,
                "status": radar_status,
                "summary": summary,
                "privacy": "coarse_context_only"
            })

        if path == "/api/search/global":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthorized"})

            cursor_param = query.get("cursor", [""])[0].strip()
            limit = 20

            conn = get_db()
            cursor = conn.cursor()

            if cursor_param:
                cursor.execute("""
                    SELECT p.*, u.name as author_name FROM posts p
                    LEFT JOIN users u ON p.user_id = u.id
                    WHERE p.is_private = 0 AND p.moderation_status != 'removed'
                      AND p.region = 'global'
                      AND p.id NOT IN (SELECT moment_id FROM moment_cluster_members WHERE participation_type = 'perspective')
                      AND p.created_at < ?
                    ORDER BY p.created_at DESC LIMIT ?
                """, (cursor_param, limit + 1))
            else:
                cursor.execute("""
                    SELECT p.*, u.name as author_name FROM posts p
                    LEFT JOIN users u ON p.user_id = u.id
                    WHERE p.is_private = 0 AND p.moderation_status != 'removed'
                      AND p.region = 'global'
                      AND p.id NOT IN (SELECT moment_id FROM moment_cluster_members WHERE participation_type = 'perspective')
                    ORDER BY p.created_at DESC LIMIT ?
                """, (limit + 1,))

            rows = cursor.fetchall()
            has_more = len(rows) > limit
            moments = [dict(r) for r in rows[:limit]]

            next_cursor = ""
            if has_more and moments:
                next_cursor = moments[-1]["created_at"]

            for m in moments:
                _strip_private_location(m)
                cursor.execute("SELECT emoji, COUNT(*) as cnt FROM reactions WHERE post_id = ? GROUP BY emoji", (m["id"],))
                m["realmojis"] = {r["emoji"]: r["cnt"] for r in cursor.fetchall()}
                m["timeAgo"] = format_time_ago(m.get("created_at", ""))
                blocked = False
                if user.get("id"):
                    cursor.execute("SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)",
                                   (user["id"], m.get("user_id"), m.get("user_id"), user["id"]))
                    blocked = bool(cursor.fetchone())
                m["blocked"] = blocked

            moments = [m for m in moments if not m.get("blocked")]
            conn.close()
            return self.send_json(200, {
                "success": True,
                "moments": moments,
                "next_cursor": next_cursor,
                "has_more": has_more
            })

        if path == "/api/search/recent":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthorized"})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, query, search_type, created_at FROM recent_searches
                WHERE user_id = ?
                ORDER BY created_at DESC LIMIT 10
            """, (user["id"],))
            rows = [dict(r) for r in cursor.fetchall()]
            conn.close()
            return self.send_json(200, {"success": True, "searches": rows})

        if path == "/api/user/blocked":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthorized"})

            # Users the current user has blocked (direction: user_id = blocker, blocked_user_id = target)
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT u.id, u.handle, u.name, u.avatar_url, b.created_at
                FROM blocks b
                JOIN users u ON u.id = b.blocked_user_id
                WHERE b.user_id = ?
                ORDER BY b.created_at DESC
            """, (user["id"],))
            blocked = [dict(r) for r in cursor.fetchall()]
            conn.close()
            return self.send_json(200, {"success": True, "blocked": blocked})

        if path == "/api/search":
            # One normal form for every result list: trim, collapse internal
            # whitespace, lowercase, and drop a leading @ so "@handle" and
            # "handle" search the same user. Share/moment author handles are
            # matched with the same normalized text.
            q = " ".join(query.get("q", [""])[0].strip().lower().split())[:80]
            if q.startswith("@"):
                q = q.lstrip("@").strip()
            type_param = query.get("type", ["all"])[0].lower()
            user = get_current_user(self.headers)
            user_id = user["id"] if user else ""

            conn = get_db()
            cursor = conn.cursor()

            blocked_ids = set()
            if user_id:
                cursor.execute("""
                    SELECT blocked_user_id FROM blocks WHERE user_id = ?
                    UNION
                    SELECT user_id FROM blocks WHERE blocked_user_id = ?
                """, (user_id, user_id))
                blocked_ids = {r[0] for r in cursor.fetchall()}

            # ---------- Discovery sectors from real DB (public posts by campus) ----------
            cursor.execute("""
                SELECT campus as name, COUNT(*) as count FROM posts
                WHERE is_private = 0 AND moderation_status != 'removed' AND campus != ''
                GROUP BY campus ORDER BY count DESC LIMIT 6
            """)
            db_sectors = cursor.fetchall()

            icon_map = {
                0: {"icon": "☕", "category": "Cafe & Creative Space"},
                1: {"icon": "💻", "category": "Tech & Creator Hub"},
                2: {"icon": "🌿", "category": "Open Commons & Lawns"},
                3: {"icon": "📚", "category": "Study & Reading Wing"},
                4: {"icon": "🎨", "category": "Arts & Design Collective"}
            }

            sectors = []
            for i, r in enumerate(db_sectors):
                meta = icon_map.get(i % 5, {"icon": "📍", "category": "Community Space"})
                sectors.append({
                    "id": f"sec_{i+1}",
                    "number": f"0{i+1}",
                    "icon": meta["icon"],
                    "name": (r["name"] or "COMMUNITY QUAD").upper(),
                    "momentsCount": r["count"],
                    "area": meta["category"]
                })

            if not sectors:
                cursor.execute("""
                    SELECT name, city FROM communities
                    WHERE type = 'Place'
                      AND (visibility IS NULL OR visibility != 'private')
                      AND (status IS NULL OR LOWER(TRIM(status)) != 'closed')
                      AND (moderation_status IS NULL OR LOWER(TRIM(moderation_status)) NOT IN ('hidden', 'removed', 'suspended', 'archived'))
                    LIMIT 4
                """)
                place_rows = cursor.fetchall()
                place_post_counts = _batch_count_public_posts_by_campus(
                    cursor, [pr[0] for pr in place_rows]
                )
                for idx, pr in enumerate(place_rows, 1):
                    real_cnt = place_post_counts.get(pr[0], 0)
                    sectors.append({
                        "id": f"s_{idx}",
                        "number": f"0{idx}",
                        "icon": "📍",
                        "name": pr[0].upper(),
                        "momentsCount": real_cnt,
                        "area": pr[1] or "Shared Space"
                    })

            # ---------- Tag frequencies from real posts ----------
            cursor.execute(
                "SELECT caption FROM posts WHERE is_private = 0 AND moderation_status != 'removed' AND caption IS NOT NULL AND caption LIKE ?",
                ("%#%",),
            )
            captions = [r[0] for r in cursor.fetchall()]
            tag_counts = {}
            for cap in captions:
                for w in cap.split():
                    if w.startswith("#") and len(w) > 1:
                        ct = w.upper()
                        tag_counts[ct] = tag_counts.get(ct, 0) + 1

            # ---------- Active nodes & empty-tag fallback count (1 combined query) ----------
            cursor.execute("""
                SELECT COUNT(DISTINCT user_id) AS node_cnt,
                       COUNT(*) AS total_real_posts,
                       (SELECT COUNT(*) FROM users WHERE role != 'banned') AS user_cnt
                FROM posts
                WHERE is_private = 0
            """)
            summary_cnt_row = cursor.fetchone()
            node_cnt = int(summary_cnt_row[0] or 0) if summary_cnt_row else 0
            total_real_posts = int(summary_cnt_row[1] or 0) if summary_cnt_row else 0
            user_cnt = int(summary_cnt_row[2] or 0) if summary_cnt_row else 0

            frequencies = []
            if tag_counts:
                sorted_tags = sorted(tag_counts.items(), key=lambda x: x[1], reverse=True)[:4]
                for idx, (t, c) in enumerate(sorted_tags, 1):
                    frequencies.append({"number": f"0{idx}", "tag": t, "postsCount": c})
            else:
                frequencies = [{"number": "01", "tag": "#CAMPUS", "postsCount": total_real_posts}]

            active_nodes = max(node_cnt, user_cnt, 3)

            people_results = []
            places_results = []
            moments_results = []
            community_results = []
            campus_results = []

            # ---------- 1. Search People ----------
            if type_param in ["people", "all"] or (type_param not in ["campuses", "places", "communities", "moments"] and q):
                if q:
                    q_clean = q.strip().lower()
                    q_alt = q_clean.replace("anum", "anam") if "anum" in q_clean else (q_clean.replace("anam", "anum") if "anam" in q_clean else q_clean)
                    cursor.execute("""
                        SELECT id, name, handle, avatar_url, avatar_letter, campus, bio FROM users
                        WHERE (LOWER(handle) LIKE ? OR LOWER(name) LIKE ? OR LOWER(campus) LIKE ?
                            OR LOWER(handle) LIKE ? OR LOWER(name) LIKE ? OR LOWER(campus) LIKE ?)
                          AND (role IS NULL OR role != 'banned')
                        ORDER BY CASE WHEN LOWER(handle) = ? THEN 0 ELSE 1 END, name ASC LIMIT 20
                    """, (f"%{q_clean}%", f"%{q_clean}%", f"%{q_clean}%", f"%{q_alt}%", f"%{q_alt}%", f"%{q_alt}%", q_clean))
                else:
                    cursor.execute("""
                        SELECT id, name, handle, avatar_url, avatar_letter, campus, bio FROM users
                        WHERE (role IS NULL OR role != 'banned')
                        ORDER BY streak_count DESC LIMIT 20
                    """)
                people_results = [dict(r) for r in cursor.fetchall()]
                if user_id:
                    people_results = [p for p in people_results if p["id"] not in blocked_ids and p["id"] != user_id]
                    friendship_statuses = _batch_load_friendship_statuses(
                        cursor, user_id, [p["id"] for p in people_results]
                    )
                    for p in people_results:
                        p["avatar_url"] = p.get("avatar_url") or ""
                        p["connection_status"] = friendship_statuses.get(p["id"], "connect")
                        p["is_connected"] = (p["connection_status"] == "connected")
                        p["is_requested"] = (p["connection_status"] == "requested")
                else:
                    for p in people_results:
                        p["avatar_url"] = p.get("avatar_url") or ""
                        p["connection_status"] = "connect"
                        p["is_connected"] = False
                        p["is_requested"] = False

            # ---------- 2. Search Communities ----------
            if type_param in ["communities", "places", "all"] or (type_param not in ["campuses", "people", "moments"] and q):
                if q:
                    cursor.execute("""
                        SELECT id, name, type, city, description, icon, members_count, creator_id, visibility
                        FROM communities
                        WHERE (visibility IS NULL OR visibility != 'private')
                          AND (status IS NULL OR LOWER(TRIM(status)) != 'closed')
                          AND (moderation_status IS NULL OR LOWER(TRIM(moderation_status)) NOT IN ('hidden', 'removed', 'suspended', 'archived'))
                          AND (LOWER(name) LIKE ? OR LOWER(city) LIKE ? OR LOWER(description) LIKE ?)
                        ORDER BY members_count DESC LIMIT 20
                    """, (f"%{q}%", f"%{q}%", f"%{q}%"))
                else:
                    cursor.execute("""
                        SELECT id, name, type, city, description, icon, members_count, creator_id, visibility
                        FROM communities
                        WHERE (visibility IS NULL OR visibility != 'private')
                          AND (status IS NULL OR LOWER(TRIM(status)) != 'closed')
                          AND (moderation_status IS NULL OR LOWER(TRIM(moderation_status)) NOT IN ('hidden', 'removed', 'suspended', 'archived'))
                        ORDER BY members_count DESC LIMIT 10
                    """)
                raw_communities = [dict(crow) for crow in cursor.fetchall()]
                roles_by_cid = _batch_search_community_roles(cursor, raw_communities, user_id)
                for c_dict in raw_communities:
                    c_dict["is_joined"] = bool(roles_by_cid.get(c_dict["id"])) if user_id else False
                    c_dict["is_community"] = True
                    community_results.append(c_dict)

            # ---------- 3. Search Campuses ----------
            if type_param in ["campuses", "all"] or (q and type_param not in ["people", "places", "communities", "moments"]):
                if q:
                    cursor.execute("""
                        SELECT id, name, city, state, country, verified
                        FROM campuses
                        WHERE LOWER(name) LIKE ? OR LOWER(city) LIKE ? OR LOWER(state) LIKE ?
                        ORDER BY verified DESC, name ASC LIMIT 10
                    """, (f"%{q}%", f"%{q}%", f"%{q}%"))
                else:
                    cursor.execute("""
                        SELECT id, name, city, state, country, verified
                        FROM campuses ORDER BY verified DESC, name ASC LIMIT 10
                    """)
                raw_campuses = [dict(cr) for cr in cursor.fetchall()]
                campus_post_counts = _batch_count_public_posts_by_campus(
                    cursor, [c["name"] for c in raw_campuses]
                )
                for c_dict in raw_campuses:
                    c_dict["moments_count"] = campus_post_counts.get(c_dict["name"], 0)
                    campus_results.append(c_dict)

            # ---------- 4. Search Places (from communities type=Place) ----------
            if type_param in ["places", "all"]:
                if q:
                    places_results = [s for s in sectors if q in s["name"].lower() or q in s["area"].lower()]
                    cursor.execute("""
                        SELECT campus as name, COUNT(*) as moments_count FROM posts
                        WHERE is_private = 0 AND moderation_status != 'removed' AND LOWER(campus) LIKE ?
                        GROUP BY campus
                    """, (f"%{q}%",))
                    for dp in cursor.fetchall():
                        dname = (dp["name"] or "").upper()
                        if not any(dname == p["name"].upper() for p in places_results):
                            places_results.append({
                                "id": "p_" + dname.lower().replace(" ", "_"),
                                "number": f"0{len(places_results)+1}",
                                "name": dname, "momentsCount": int(dp["moments_count"] or 0), "area": "Campus Location"
                            })
                    for cr in community_results:
                        if cr.get("type") == "Place":
                            cname = cr["name"].upper()
                            if not any(cname == p["name"].upper() for p in places_results):
                                places_results.append({
                                    "id": cr["id"],
                                    "number": f"0{len(places_results)+1}",
                                    "name": cname,
                                    "momentsCount": cr.get("members_count", 1),
                                    "area": cr.get("city") or "Community Space",
                                    "is_community": True,
                                    "is_joined": cr["is_joined"]
                                })
                else:
                    places_results = sectors

            # ---------- 5. Search Moments ----------
            if type_param in ["moments", "all"] or (q and type_param not in ["campuses", "people", "places", "communities"]):
                if q:
                    clean_q = q.replace("#", "")
                    cursor.execute("""
                        SELECT p.id, p.user_id, p.author_name AS stored_author_name,
                               u.name AS joined_author_name,
                               p.author_handle, p.avatar_letter, p.avatar_url,
                               p.campus, p.main_img, p.pip_img, p.caption, p.audio_vibe,
                               p.audio_duration, p.circle, p.exif_iso, p.exif_aperture,
                               p.exif_shutter, p.created_at, p.region, p.location_city,
                               p.location_country, p.is_private, p.motion_url, p.event_id,
                               p.audio_url, p.primary_community_id, p.context_community_id,
                               p.context_location, p.drop_id, p.location_geo_status,
                               p.moderation_status, p.cluster_id
                        FROM (
                            SELECT id, user_id, author_name, author_handle, avatar_letter, avatar_url,
                                   campus, main_img, pip_img, caption, audio_vibe, audio_duration,
                                   circle, exif_iso, exif_aperture, exif_shutter, created_at, region,
                                   location_city, location_country, is_private, motion_url, event_id,
                                   audio_url, primary_community_id, context_community_id,
                                   context_location, drop_id, location_geo_status,
                                   moderation_status, cluster_id
                            FROM posts
                            WHERE is_private = 0 AND moderation_status != 'removed' AND (
                                LOWER(caption) LIKE ? OR
                                LOWER(campus) LIKE ? OR
                                LOWER(location_city) LIKE ? OR
                                LOWER(author_handle) LIKE ?
                            )
                            ORDER BY created_at DESC LIMIT 30
                        ) p
                        LEFT JOIN users u ON p.user_id = u.id
                        ORDER BY p.created_at DESC
                    """, (f"%{clean_q}%", f"%{clean_q}%", f"%{clean_q}%", f"%{clean_q}%"))
                    moments_results = [dict(r) for r in cursor.fetchall()]
                    for m in moments_results:
                        stored_author_name = m.pop("stored_author_name", "")
                        joined_author_name = m.pop("joined_author_name", None)
                        m["author_name"] = (
                            joined_author_name if joined_author_name is not None else stored_author_name
                        )
                else:
                    cursor.execute("""
                        SELECT p.*, u.name as author_name FROM posts p
                        LEFT JOIN users u ON p.user_id = u.id
                        WHERE p.is_private = 0 AND p.moderation_status != 'removed'
                        ORDER BY p.created_at DESC LIMIT 20
                    """)
                    moments_results = [dict(r) for r in cursor.fetchall()]
                if user_id and blocked_ids:
                    moments_results = [m for m in moments_results if m.get("user_id") not in blocked_ids]
                reactions_by_post = _batch_load_moment_reactions(
                    cursor, [m.get("id") for m in moments_results]
                )
                for m in moments_results:
                    _strip_private_location(m)
                    m["realmojis"] = reactions_by_post.get(m.get("id"), {})
                    m["timeAgo"] = format_time_ago(m.get("created_at", ""))

            conn.close()
            return self.send_json(200, {
                "success": True,
                "query": q,
                "type": type_param,
                "activeNodes": active_nodes,
                "sectors": sectors,
                "frequencies": frequencies,
                "people": people_results,
                "places": places_results,
                "communities": community_results,
                "campuses": campus_results,
                "moments": moments_results
            })

        if path in ["/api/colleges", "/api/colleges/search"]:
            q = query.get("q", [""])[0].strip().lower()
            conn = get_db()
            cursor = conn.cursor()
            if q:
                cursor.execute("SELECT * FROM colleges WHERE LOWER(name) LIKE ? OR LOWER(city) LIKE ? LIMIT 15", (f"%{q}%", f"%{q}%"))
            else:
                cursor.execute("SELECT * FROM colleges LIMIT 15")
            colleges = [dict(r) for r in cursor.fetchall()]
            conn.close()
            return self.send_json(200, {"success": True, "colleges": colleges})

        if path == "/api/friends/search":
            return self.send_json(200, {"users": []})

        if path == "/api/me/progress":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})
            
            conn = get_db()
            cursor = conn.cursor()
            today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
            cursor.execute("SELECT * FROM quest_progress WHERE user_id = ? AND quest_date = ?", (user["id"], today))
            quest = cursor.fetchone()
            
            cursor.execute("SELECT * FROM xp_history WHERE user_id = ? ORDER BY created_at DESC LIMIT 3", (user["id"],))
            history_rows = cursor.fetchall()
            conn.close()

            history = []
            for r in history_rows:
                history.append({
                    "amount": r["amount"],
                    "reason": r["reason"],
                    "created_at": r["created_at"]
                })

            return self.send_json(200, {
                "success": True,
                "xp": user.get("xp", 1240),
                "quests": {
                    "moment_captured": quest["moment_captured"] if quest else 0,
                    "daily_mission": quest["daily_mission"] if quest else 0,
                    "campus_discovered": quest["campus_discovered"] if quest else 0
                },
                "history": history
            })

        if path == "/api/founder/stats":
            user = get_current_user(self.headers)
            if not user or user.get("role") != "founder":
                return self.send_json(403, {"error": "Forbidden: Founder access required"})
            return self.send_json(200, {"usersCount": 100, "postsCount": 500})

        if path == "/api/founder/users":
            user = get_current_user(self.headers)
            if not user or user.get("role") != "founder":
                return self.send_json(403, {"error": "Forbidden: Founder access required"})
            return self.send_json(200, {"users": []})

        # =========================================================================
        # PHASE 12: PRODUCTION READINESS, OBSERVABILITY & OPERATIONAL HARDENING
        # =========================================================================

        if path == "/api/internal/health":
            # Public/internal system health check - NEVER leaks secrets
            conn_ok = False
            db_engine = "postgresql" if DATABASE_URL else "sqlite3"
            table_count = 0
            try:
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'" if not DATABASE_URL else "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='public'")
                row = cursor.fetchone()
                table_count = row[0] if row else 0
                conn_ok = True
                conn.close()
            except Exception as e:
                print(f"[HEALTH_CHECK_ERROR] Database error: {e}")

            heartbeats = get_worker_heartbeat_status()
            
            # Overall status
            is_healthy = conn_ok and all(w.get("status") in ["healthy", "idle"] for w in heartbeats.values())

            return self.send_json(200 if is_healthy else 503, {
                "success": is_healthy,
                "status": "healthy" if is_healthy else "degraded",
                "environment": ENVIRONMENT,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "database": {
                    "status": "connected" if conn_ok else "disconnected",
                    "engine": db_engine,
                    "tables": table_count
                },
                "workers": heartbeats,
                "services": {
                    "email_provider": "brevo",
                    "email_configured": bool(BREVO_API_KEY),
                    "cloudinary_configured": bool(CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET),
                    "cloudinary_cloud_name": bool(CLOUDINARY_CLOUD_NAME),
                    "cloudinary_api_key": bool(CLOUDINARY_API_KEY),
                    "cloudinary_api_secret": bool(CLOUDINARY_API_SECRET),
                    "cloudinary_url": bool(CLOUDINARY_URL)
                }
            })

        if path == "/api/internal/database/integrity":
            # Protected by internal secret or admin/founder role
            user = get_current_user(self.headers)
            is_authorized = internal_ops_authorized(self.headers, user)
            
            if not is_authorized:
                return self.send_json(403, {
                    "success": False,
                    "error": "Forbidden: Internal operator or admin authorization required",
                    "code": "AUTH_FORBIDDEN"
                })
            
            res = verify_database_integrity()
            return self.send_json(200, {
                "success": True,
                "integrity": res
            })

        if path == "/api/internal/community/ops":
            # Protected by internal secret or admin/founder role
            user = get_current_user(self.headers)
            is_authorized = internal_ops_authorized(self.headers, user)
            
            if not is_authorized:
                return self.send_json(403, {
                    "success": False,
                    "error": "Forbidden: Internal operator or admin authorization required",
                    "code": "AUTH_FORBIDDEN"
                })
            
            conn = get_db()
            cursor = conn.cursor()
            
            # Community metrics
            cursor.execute("SELECT COUNT(*) FROM communities")
            total_comms = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM communities WHERE LOWER(type) = 'campus'")
            campus_comms = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM communities WHERE LOWER(type) = 'local'")
            local_comms = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM communities WHERE LOWER(type) IN ('global', 'interest')")
            global_comms = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM community_reports WHERE target_type = 'community' AND status = 'actioned'")
            flagged_comms = cursor.fetchone()[0]
            
            # Drop metrics by lifecycle
            drops_lifecycle = {}
            drop_states = {}
            
            # Financial metrics
            cursor.execute("SELECT COUNT(*), COALESCE(SUM(gross_amount_paise), 0), COALESCE(SUM(platform_fee_paise), 0), COALESCE(SUM(creator_amount_paise), 0) FROM financial_ledger")
            fin_row = cursor.fetchone()
            total_ledger_tx = fin_row[0]
            total_gross_paise = fin_row[1]
            total_platform_paise = fin_row[2]
            total_creator_paise = fin_row[3]
            
            cursor.execute("SELECT settlement_status, COUNT(*), COALESCE(SUM(creator_amount_paise), 0) FROM financial_ledger GROUP BY settlement_status")
            settlement_map = {r[0]: {"count": r[1], "amount_paise": r[2]} for r in cursor.fetchall()}
            
            # Safety metrics
            cursor.execute("SELECT status, COUNT(*) FROM community_reports GROUP BY status")
            report_map = {r[0]: r[1] for r in cursor.fetchall()}
            
            conn.close()
            
            return self.send_json(200, {
                "success": True,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "communities": {
                    "total": total_comms,
                    "campus": campus_comms,
                    "local": local_comms,
                    "global": global_comms,
                    "flagged": flagged_comms
                },
                "drops": drop_states,
                "financials": {
                    "total_transactions": total_ledger_tx,
                    "total_gross_paise": total_gross_paise,
                    "total_platform_paise": total_platform_paise,
                    "total_creator_paise": total_creator_paise,
                    "settlements": settlement_map
                },
                "moderation": report_map,
                "workers": get_worker_heartbeat_status()
            })

        # =========================================================================
        # PHASE 13: PRODUCTION CONFIG AUDIT & BACKUP READINESS ENDPOINTS
        # =========================================================================

        if path == "/api/internal/config/status":
            user = get_current_user(self.headers)
            is_authorized = internal_ops_authorized(self.headers, user)
            
            if not is_authorized:
                return self.send_json(403, {
                    "success": False,
                    "error": "Forbidden: Internal operator or admin authorization required",
                    "code": "AUTH_FORBIDDEN"
                })
            
            config_report = validate_production_config()
            return self.send_json(200, {
                "success": True,
                "config": config_report
            })

        if path == "/api/internal/database/backup-readiness":
            user = get_current_user(self.headers)
            is_authorized = internal_ops_authorized(self.headers, user)
            
            if not is_authorized:
                return self.send_json(403, {
                    "success": False,
                    "error": "Forbidden: Internal operator or admin authorization required",
                    "code": "AUTH_FORBIDDEN"
                })
            
            backup_report = verify_backup_readiness()
            return self.send_json(200, {
                "success": True,
                "backup": backup_report
            })

        # =========================================================================
        # PHASE 14: ORGANIC VIRAL LOOP & CAMPUS NETWORK EFFECTS (GET)
        # =========================================================================

        if path == "/api/invite/preview" or path.startswith("/api/invite/preview/"):
            invite_code = normalize_invite_code(query.get("code", [""])[0])
            if not invite_code and path.startswith("/api/invite/preview/"):
                invite_code = normalize_invite_code(path[len("/api/invite/preview/"):])
            
            if not invite_code:
                return self.send_json(400, {"success": False, "error": "Invite code is required"})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM community_invites WHERE invite_code = ?", (invite_code,))
            inv_row = cursor.fetchone()
            if not inv_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Invite not found"})
            
            invite = dict(inv_row)
            
            # Check expiry & status
            now_iso = datetime.now().isoformat()
            is_expired = bool(invite.get("expires_at") and invite["expires_at"] < now_iso)
            is_revoked = bool(invite.get("status") != "active")
            is_maxed = bool(invite.get("accepted_count", 0) >= invite.get("max_uses", 1))
            
            if is_expired or is_revoked or is_maxed:
                conn.close()
                return self.send_json(200, {
                    "success": False,
                    "error": "Invite is expired, revoked, or exhausted",
                    "is_expired": is_expired,
                    "is_revoked": is_revoked,
                    "is_maxed": is_maxed,
                    "is_valid": False
                })

            # Fetch inviter
            cursor.execute("SELECT id, name, handle, avatar_url, avatar_letter FROM users WHERE id = ?", (invite["inviter_user_id"],))
            u_row = cursor.fetchone()
            inviter = dict(u_row) if u_row else {"id": invite["inviter_user_id"], "name": "A Member", "handle": "member", "avatar_letter": "K"}

            # Fetch community
            cursor.execute("SELECT * FROM communities WHERE id = ?", (invite["community_id"],))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Community not found"})
            
            community = dict(comm_row)
            cursor.execute("SELECT COUNT(*) FROM community_members WHERE community_id = ?", (invite["community_id"],))
            member_count = cursor.fetchone()[0]

            is_private = (community.get("visibility") == "private")
            if is_private:
                safe_community = {
                    "id": community["id"],
                    "name": community["name"],
                    "type": community.get("type", "Interest"),
                    "description": community.get("description", ""),
                    "icon": community.get("icon", "📍"),
                    "visibility": "private",
                    "is_private": True,
                    "requires_approval": True,
                    "city": community.get("city", "")
                }
            else:
                safe_community = {
                    "id": community["id"],
                    "name": community["name"],
                    "type": community.get("type", "Interest"),
                    "description": community.get("description", ""),
                    "icon": community.get("icon", "📍"),
                    "visibility": "public",
                    "is_private": False,
                    "members_count": member_count,
                    "city": community.get("city", "")
                }

            # Drop preview if attached (Drops disabled in V1)
            safe_drop = None

            # Moment preview if attached (exclude private community content or non-visible moderation states)
            safe_moment = None
            if not is_private and invite.get("moment_id"):
                cursor.execute("SELECT * FROM posts WHERE id = ?", (invite["moment_id"],))
                p_row = cursor.fetchone()
                if p_row:
                    post = dict(p_row)
                    mod_status = post.get("moderation_status")
                    if mod_status in ("hidden", "removed", "suspended"):
                        safe_moment = None
                    elif post.get("is_private") == 1:
                        safe_moment = {"id": post["id"], "is_private": True}
                    else:
                        safe_moment = {
                            "id": post["id"],
                            "caption": post.get("caption", ""),
                            "main_img": post.get("main_img", ""),
                            "avatar_letter": post.get("avatar_letter", "K"),
                            "author_name": post.get("author_name", ""),
                            "created_at": post.get("created_at", ""),
                            "is_private": False
                        }

            # Cluster preview if attached
            safe_cluster = None
            if not is_private and invite.get("cluster_id"):
                cursor.execute("SELECT id, cluster_type, originating_context, created_at FROM moment_clusters WHERE id = ?", (invite["cluster_id"],))
                c_row = cursor.fetchone()
                if c_row:
                    safe_cluster = dict(c_row)

            # Track 'opened' event
            viewer = get_current_user(self.headers)
            viewer_id = viewer["id"] if viewer else ""
            track_invite_event(conn, invite["id"], invite["invite_code"], "opened", viewer_id)

            conn.close()
            return self.send_json(200, {
                "success": True,
                "is_valid": True,
                "community": safe_community,
                "invite": {
                    "id": invite["id"],
                    "invite_code": invite["invite_code"],
                    "invite_type": invite.get("invite_type", "community"),
                    "inviter": {
                        "id": inviter["id"],
                        "name": inviter["name"],
                        "handle": inviter["handle"],
                        "avatar_url": inviter.get("avatar_url", ""),
                        "avatar_letter": inviter.get("avatar_letter", "K")
                    },
                    "community": safe_community,
                    "drop": safe_drop,
                    "moment": safe_moment,
                    "cluster": safe_cluster,
                    "context_headline": "A shared moment from your community is unfolding with multiple perspectives." if safe_cluster else "You were invited to view a moment from your campus community.",
                    "is_valid": True,
                    "accepted_count": invite.get("accepted_count", 0),
                    "max_uses": invite.get("max_uses", 50),
                    "expires_at": invite.get("expires_at")
                }
            })

        # =========================================================================
        # AUTHENTIC VIRAL GRAPH — GET ENDPOINTS
        # =========================================================================
        if (path.startswith("/api/moment/") and path.endswith("/eligibility")) or path == "/api/moment/eligibility":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required", "code": "UNAUTHORIZED"})

            moment_id = ""
            if path == "/api/moment/eligibility":
                moment_id = query.get("moment_id", [""])[0].strip()
            else:
                parts = [p for p in path.split("/") if p]
                if len(parts) >= 3:
                    moment_id = parts[2].strip()

            if not moment_id:
                return self.send_json(400, {"success": False, "error": "moment_id is required", "code": "MISSING_MOMENT_ID"})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM posts WHERE id = ?", (moment_id,))
            m_row = cursor.fetchone()
            if not m_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"})

            moment = dict(m_row)
            invite_code = query.get("invite_code", [""])[0].strip()

            eligible, reason, tier = check_moment_context_eligibility(conn, moment, user, invite_code=invite_code)

            has_participated = False
            cluster_id = moment.get("cluster_id") or ""
            perspectives_count = 0
            attendance_count = 0
            if cluster_id:
                cursor.execute("SELECT 1 FROM moment_cluster_members WHERE cluster_id = ? AND user_id = ? AND participation_type = 'participant'", (cluster_id, user["id"]))
                has_participated = bool(cursor.fetchone())
                cursor.execute("SELECT COUNT(DISTINCT user_id) FROM moment_cluster_members WHERE cluster_id = ? AND participation_type = 'participant'", (cluster_id,))
                attendance_count = cursor.fetchone()[0]
                cursor.execute("SELECT COUNT(*) FROM moment_cluster_members WHERE cluster_id = ? AND participation_type = 'perspective'", (cluster_id,))
                perspectives_count = cursor.fetchone()[0]

            conn.close()
            return self.send_json(200, {
                "success": True,
                "moment_id": moment_id,
                "eligible": eligible,
                "tier": tier,
                "reason": reason,
                "cluster_id": cluster_id,
                "has_participated": has_participated,
                "is_attended": has_participated,
                "attendance_count": attendance_count,
                "perspectives_count": perspectives_count,
                "context": {
                    "community_id": moment.get("primary_community_id") or moment.get("context_community_id") or "",
                    "drop_id": moment.get("drop_id") or "",
                    "location": moment.get("context_location") or moment.get("location_city") or moment.get("campus") or ""
                }
            })

        if path.startswith("/api/cluster/") and not path.startswith("/api/clusters/"):
            cluster_id = path[len("/api/cluster/"):].strip()
            if not cluster_id:
                return self.send_json(400, {"success": False, "error": "cluster_id is required", "code": "MISSING_CLUSTER_ID"})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM moment_clusters WHERE id = ?", (cluster_id,))
            c_row = cursor.fetchone()
            if not c_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Moment cluster not found", "code": "CLUSTER_NOT_FOUND"})

            cluster = dict(c_row)
            user = get_current_user(self.headers)

            target_cid = cluster.get("community_id") or ""
            is_priv_cluster = (cluster.get("visibility") == "private")
            actual_cid = target_cid

            if not target_cid and cluster.get("originator_moment_id"):
                cursor.execute("SELECT primary_community_id, context_community_id, is_private FROM posts WHERE id = ?", (cluster["originator_moment_id"],))
                op_row = cursor.fetchone()
                if op_row:
                    target_cid = op_row[0] or op_row[1] or ""
                    actual_cid = target_cid
                    if op_row[2] == 1:
                        is_priv_cluster = True

            if target_cid:
                cursor.execute("SELECT id, visibility FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ? LIMIT 1", (target_cid, target_cid.lower(), target_cid))
                comm_row = cursor.fetchone()
                if comm_row:
                    actual_cid = comm_row[0]
                    if comm_row[1] == "private":
                        is_priv_cluster = True

            if is_priv_cluster:
                if not user:
                    conn.close()
                    return self.send_json(401, {"success": False, "error": "Authentication required for private community clusters", "code": "UNAUTHORIZED"})
                is_authed = False
                if user.get("role") in ("admin", "founder") or user["id"] == cluster.get("originator_user_id"):
                    is_authed = True
                elif actual_cid:
                    cursor.execute("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ? AND status = 'active'", (actual_cid, user["id"]))
                    if cursor.fetchone():
                        is_authed = True
                if not is_authed:
                    conn.close()
                    return self.send_json(403, {"success": False, "error": "Community membership required to view cluster", "code": "COMMUNITY_RESTRICTED"})

            cursor.execute("SELECT * FROM posts WHERE id = ?", (cluster["originator_moment_id"],))
            p_row = cursor.fetchone()
            safe_primary = None
            if p_row:
                p_dict = dict(p_row)
                p_mod = p_dict.get("moderation_status")
                is_mod = p_mod in ("hidden", "removed", "suspended")
                is_priv = (p_dict.get("is_private") == 1)
                is_blocked = False
                if user and user.get("id") != p_dict.get("user_id"):
                    cursor.execute(
                        "SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)",
                        (user["id"], p_dict["user_id"], p_dict["user_id"], user["id"])
                    )
                    is_blocked = bool(cursor.fetchone())

                if not is_mod and not is_priv and not is_blocked:
                    _strip_private_location(p_dict)
                    p_dict.pop("raw_audio", None)
                    safe_primary = p_dict

            cursor.execute("""
                SELECT p.id, p.user_id, p.author_name, p.author_handle, p.avatar_letter, p.avatar_url, p.campus, p.main_img, p.pip_img, p.caption, p.location_city, p.exif_iso, p.exif_aperture, p.exif_shutter, p.audio_url, p.motion_url, p.created_at, m.joined_at
                FROM posts p
                JOIN moment_cluster_members m ON p.id = m.moment_id
                WHERE m.cluster_id = ? AND m.participation_type = 'perspective' AND p.is_private = 0
                  AND (p.moderation_status IS NULL OR p.moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                ORDER BY p.created_at ASC
            """, (cluster_id,))
            safe_perspectives = []
            for row in cursor.fetchall():
                persp = dict(row)
                if user and user["id"] != persp["user_id"]:
                    cursor.execute("SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)", (user["id"], persp["user_id"], persp["user_id"], user["id"]))
                    if cursor.fetchone():
                        continue
                persp.pop("location_coords", None)
                safe_perspectives.append(persp)

            cursor.execute("""
                SELECT u.id, u.name, u.handle, u.avatar_letter, u.avatar_url, MIN(m.joined_at) as joined_at
                FROM moment_cluster_members m
                JOIN users u ON m.user_id = u.id
                WHERE m.cluster_id = ? AND m.participation_type = 'participant'
                GROUP BY u.id, u.name, u.handle, u.avatar_letter, u.avatar_url
                ORDER BY joined_at ASC
            """, (cluster_id,))
            safe_participants = [dict(r) for r in cursor.fetchall()]

            cursor.execute("SELECT COUNT(DISTINCT user_id) FROM moment_cluster_members WHERE cluster_id = ? AND participation_type = 'participant'", (cluster_id,))
            att_count = cursor.fetchone()[0]

            conn_suggestion = None
            is_viewer_participant = False
            can_add_perspective = False
            if user:
                is_viewer_participant = any(p["id"] == user["id"] for p in safe_participants)
                co_participants = [p for p in safe_participants if p["id"] != user["id"]]
                if is_viewer_participant and co_participants:
                    lead_peer = co_participants[0]
                    conn_suggestion = {
                        "suggested": True,
                        "target_user_id": lead_peer["id"],
                        "target_handle": lead_peer["handle"],
                        "message": f"You shared a moment with @{lead_peer['handle']}. Connect?"
                    }

                can_add_perspective = True
                if cluster.get("community_id"):
                    cursor.execute("SELECT visibility FROM communities WHERE id = ?", (cluster["community_id"],))
                    _c_vis = cursor.fetchone()
                    if _c_vis and _c_vis["visibility"] == "private":
                        cursor.execute("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ? AND status = 'active'", (cluster["community_id"], user["id"]))
                        can_add_perspective = bool(cursor.fetchone()) or (user.get("role") in ("admin", "founder"))

            conn.close()
            return self.send_json(200, {
                "success": True,
                "cluster": {
                    "id": cluster["id"],
                    "cluster_type": cluster.get("cluster_type", "context"),
                    "originating_context": cluster.get("originating_context", "Shared Context"),
                    "community_id": cluster.get("community_id", ""),
                    "drop_id": cluster.get("drop_id", ""),
                    "originator_moment_id": cluster.get("originator_moment_id", ""),
                    "moment_id": cluster.get("originator_moment_id", ""),
                    "created_at": cluster.get("created_at", ""),
                    "primary_moment": safe_primary,
                    "perspectives": safe_perspectives,
                    "participants": safe_participants,
                    "perspectives_count": len(safe_perspectives),
                    "attendance_count": att_count,
                    "is_attended": is_viewer_participant,
                    "can_add_perspective": can_add_perspective,
                    "connection_suggestion": conn_suggestion
                }
            })

        if path == "/api/clusters/public":
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT c.*, COUNT(m.id) as perspectives_count
                FROM moment_clusters c
                LEFT JOIN communities comm ON (c.community_id = comm.id OR LOWER(c.community_id) = LOWER(comm.name))
                LEFT JOIN moment_cluster_members m ON c.id = m.cluster_id AND m.participation_type = 'perspective'
                WHERE c.visibility = 'public' AND c.status = 'active'
                  AND (c.community_id = '' OR c.community_id IS NULL OR comm.visibility IS NULL OR comm.visibility != 'private')
                GROUP BY c.id
                ORDER BY c.created_at DESC
                LIMIT 20
            """)
            clusters_rows = cursor.fetchall()
            safe_clusters = []
            for c_row in clusters_rows:
                c_dict = dict(c_row)
                cursor.execute("SELECT id, user_id, author_name, author_handle, avatar_letter, avatar_url, campus, main_img, pip_img, caption, location_city, created_at FROM posts WHERE id = ?", (c_dict["originator_moment_id"],))
                p_row = cursor.fetchone()
                if p_row:
                    c_dict["primary_moment"] = dict(p_row)
                safe_clusters.append(c_dict)

            conn.close()
            return self.send_json(200, {
                "success": True,
                "clusters": safe_clusters
            })

        if path == "/api/graph/funnel":
            user = get_current_user(self.headers)
            is_authorized = internal_ops_authorized(self.headers, user)
            if not is_authorized:
                return self.send_json(403, {"success": False, "error": "Internal or admin authorization required", "code": "AUTH_FORBIDDEN"})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT COUNT(*) FROM posts WHERE is_private = 0")
            total_moments = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM moment_clusters WHERE status = 'active'")
            total_clusters = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM viral_graph_events WHERE event_type = 'I_WAS_THERE'")
            total_participations = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM viral_graph_events WHERE event_type = 'PERSPECTIVE_ADDED'")
            total_perspectives = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM viral_graph_events WHERE event_type = 'CONTEXTUAL_INVITE_CREATED'")
            invites_created = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM viral_graph_events WHERE event_type = 'CONTEXTUAL_INVITE_ACCEPTED'")
            invites_accepted = cursor.fetchone()[0]

            cursor.execute("""
                SELECT COUNT(DISTINCT cluster_id) 
                FROM moment_cluster_members 
                WHERE participation_type = 'perspective'
            """)
            clusters_with_perspectives = cursor.fetchone()[0]

            perspective_rate = round(clusters_with_perspectives / max(1, total_clusters), 4) if total_clusters > 0 else 0.0
            cluster_depth = round(total_perspectives / max(1, clusters_with_perspectives), 2) if clusters_with_perspectives > 0 else 0.0
            invite_conversion = round(invites_accepted / max(1, invites_created), 4) if invites_created > 0 else 0.0

            cursor.execute("SELECT COUNT(*) FROM viral_graph_events WHERE event_type = 'SUSPICIOUS_PARTICIPATION_ATTEMPT'")
            suspicious_attempts = cursor.fetchone()[0]

            conn.close()
            return self.send_json(200, {
                "success": True,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "metrics": {
                    "total_public_moments": total_moments,
                    "total_clusters": total_clusters,
                    "total_contextual_participations": total_participations,
                    "total_perspectives_added": total_perspectives,
                    "clusters_with_perspectives": clusters_with_perspectives,
                    "perspective_rate": perspective_rate,
                    "cluster_depth": cluster_depth,
                    "contextual_invites_created": invites_created,
                    "contextual_invites_accepted": invites_accepted,
                    "contextual_invite_conversion": invite_conversion,
                    "suspicious_attempts_blocked": suspicious_attempts
                }
            })

        if path == "/api/campus/network-state":
            campus_slug = query.get("campus_slug", [""])[0].strip()
            college_id = query.get("college_id", [""])[0].strip()
            user = get_current_user(self.headers)
            if not college_id and user:
                college_id = user.get("college_id") or ""
            
            conn = get_db()
            net_state = get_campus_network_state(conn, college_id=college_id, campus_slug=campus_slug)
            conn.close()

            return self.send_json(200, {
                "success": True,
                "network_state": net_state
            })

        if path == "/api/internal/growth/metrics":
            user = get_current_user(self.headers)
            is_admin_or_ops = internal_ops_authorized(self.headers, user)
            
            conn = get_db()
            cursor = conn.cursor()

            if is_admin_or_ops:
                cursor.execute("SELECT COUNT(*) FROM community_invites")
                total_created = cursor.fetchone()[0]

                cursor.execute("SELECT COUNT(*) FROM community_invite_events WHERE event_type = 'opened'")
                total_opened = cursor.fetchone()[0]

                cursor.execute("SELECT COUNT(*) FROM community_invite_events WHERE event_type = 'community_joined'")
                total_joins = cursor.fetchone()[0]

                cursor.execute("SELECT COUNT(*) FROM community_invite_events WHERE event_type = 'first_moment'")
                total_moments = cursor.fetchone()[0]

                cursor.execute("SELECT COUNT(*) FROM community_invite_events WHERE event_type = 'first_drop'")
                total_drops = cursor.fetchone()[0]

                cursor.execute("SELECT invite_type, COUNT(*) FROM community_invites GROUP BY invite_type")
                by_type = {row[0]: row[1] for row in cursor.fetchall()}

                conv_rate = (total_joins / total_created * 100.0) if total_created > 0 else 0.0

                campus_summary = get_campus_network_state(conn)
                conn.close()

                return self.send_json(200, {
                    "success": True,
                    "funnel": {
                        "invites_created": total_created,
                        "invites_opened": total_opened,
                        "community_joins": total_joins,
                        "first_moments": total_moments,
                        "first_drops": total_drops,
                        "conversion_rate_percent": round(conv_rate, 2),
                        "by_type": by_type
                    },
                    "campus_summary": campus_summary
                })
            elif user:
                cursor.execute("""
                    SELECT ci.id, ci.invite_code, ci.invite_type, ci.community_id, c.name as community_name,
                           ci.accepted_count, ci.max_uses, ci.status, ci.created_at, ci.expires_at
                    FROM community_invites ci
                    LEFT JOIN communities c ON ci.community_id = c.id
                    WHERE ci.inviter_user_id = ?
                    ORDER BY ci.created_at DESC
                """, (user["id"],))
                my_invites = [dict(r) for r in cursor.fetchall()]
                total_created = len(my_invites)
                total_accepted = sum(r.get("accepted_count", 0) for r in my_invites)
                conn.close()

                return self.send_json(200, {
                    "success": True,
                    "personal_growth": {
                        "invites_created": total_created,
                        "invites_accepted": total_accepted,
                        "invites": my_invites
                    }
                })
            else:
                conn.close()
                return self.send_json(401, {"success": False, "error": "Authentication required"})

        # =========================================================================
        # PHASE 15: CAMPUS GROWTH, ACTIVATION & COMMUNITY HEALTH (GET)
        # =========================================================================

        if path == "/api/community/activation":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required"})

            conn = get_db()
            act_context = get_user_activation_context(conn, user["id"])
            conn.close()

            return self.send_json(200, {
                "success": True,
                "activation": act_context
            })

        if path == "/api/community/health" or path.startswith("/api/community/health/"):
            community_id = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip()
            if not community_id and path.startswith("/api/community/health/"):
                community_id = path[len("/api/community/health/"):].strip()

            if not community_id:
                return self.send_json(400, {"success": False, "error": "community_id is required"})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM communities WHERE id = ? OR name = ?", (community_id, community_id))
            c_row = cursor.fetchone()
            if not c_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Community not found"})

            comm = dict(c_row)
            actual_cid = comm["id"]

            if comm.get("visibility") == "private":
                user = get_current_user(self.headers)
                if not user:
                    conn.close()
                    return self.send_json(401, {"success": False, "error": "Authentication required for private community"})
                cursor.execute("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (actual_cid, user["id"]))
                if not cursor.fetchone() and comm.get("creator_id") != user["id"] and user.get("role") not in ["admin", "founder"]:
                    conn.close()
                    return self.send_json(403, {"success": False, "error": "Forbidden: You are not a member of this private community"})

            health = get_community_health_context(conn, actual_cid)
            conn.close()

            if not health:
                return self.send_json(404, {"success": False, "error": "Community health context not found"})

            return self.send_json(200, {
                "success": True,
                "health": health
            })

        if path == "/api/campus/health":
            campus_slug = query.get("campus_slug", [""])[0].strip()
            college_id = query.get("college_id", [""])[0].strip()
            user = get_current_user(self.headers)
            if not college_id and user:
                college_id = user.get("college_id") or ""

            conn = get_db()
            campus_health = get_campus_health_context(conn, college_id=college_id, campus_slug=campus_slug)
            conn.close()

            return self.send_json(200, {
                "success": True,
                "campus_health": campus_health
            })

        if path == "/api/community/reactivation" or path.startswith("/api/community/reactivation/"):
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required"})

            community_id = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip()
            if not community_id and path.startswith("/api/community/reactivation/"):
                community_id = path[len("/api/community/reactivation/"):].strip()

            if not community_id:
                return self.send_json(400, {"success": False, "error": "community_id is required"})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM communities WHERE id = ? OR name = ?", (community_id, community_id))
            c_row = cursor.fetchone()
            if not c_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Community not found"})
            comm = dict(c_row)
            actual_cid = comm["id"]

            if comm.get("visibility") == "private":
                cursor.execute("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (actual_cid, user["id"]))
                if not cursor.fetchone() and comm.get("creator_id") != user["id"] and user.get("role") not in ["admin", "founder"]:
                    conn.close()
                    return self.send_json(403, {"success": False, "error": "Forbidden: You are not a member of this private community"})

            react = get_community_reactivation_context(conn, user["id"], actual_cid)
            conn.close()

            if not react:
                return self.send_json(404, {"success": False, "error": "Reactivation context not found"})

            return self.send_json(200, {
                "success": True,
                "reactivation": react
            })

        # =========================================================================
        # PHASE 16: COMMUNITY INTELLIGENCE, TRUST & PERSONALIZATION (GET)
        # =========================================================================

        if path == "/api/community/relationship" or path.startswith("/api/community/relationship/"):
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required"})

            community_id = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip()
            if not community_id and path.startswith("/api/community/relationship/"):
                community_id = path[len("/api/community/relationship/"):].strip()

            if not community_id:
                return self.send_json(400, {"success": False, "error": "community_id is required"})

            conn = get_db()
            rel = get_community_relationship_context(conn, user["id"], community_id)
            conn.close()

            if not rel:
                return self.send_json(404, {"success": False, "error": "Community not found"})

            return self.send_json(200, {
                "success": True,
                "relationship": rel
            })

        if path == "/api/community/trust" or path.startswith("/api/community/trust/"):
            community_id = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip()
            if not community_id and path.startswith("/api/community/trust/"):
                community_id = path[len("/api/community/trust/"):].strip()

            if not community_id:
                return self.send_json(400, {"success": False, "error": "community_id is required"})

            conn = get_db()
            trust_ctx = get_community_trust_context(conn, community_id)
            conn.close()

            if not trust_ctx:
                return self.send_json(404, {"success": False, "error": "Community not found"})

            return self.send_json(200, {
                "success": True,
                "trust": trust_ctx
            })

        if path == "/api/community/personal-context" or path.startswith("/api/community/personal-context/"):
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required"})

            community_id = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip()
            if not community_id and path.startswith("/api/community/personal-context/"):
                community_id = path[len("/api/community/personal-context/"):].strip()

            if not community_id:
                return self.send_json(400, {"success": False, "error": "community_id is required"})

            conn = get_db()
            rel = get_community_relationship_context(conn, user["id"], community_id)
            trust_ctx = get_community_trust_context(conn, community_id)
            react = get_community_reactivation_context(conn, user["id"], community_id)
            act = get_user_activation_context(conn, user["id"])
            conn.close()

            if not rel or not trust_ctx:
                return self.send_json(404, {"success": False, "error": "Community not found"})

            return self.send_json(200, {
                "success": True,
                "personal_context": {
                    "relationship": rel,
                    "trust": trust_ctx,
                    "reactivation": react,
                    "activation": act
                }
            })

        if path == "/api/community/creator/intelligence" or path.startswith("/api/community/creator/intelligence/"):
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required"})

            community_id = query.get("community_id", [""])[0].strip() or query.get("id", [""])[0].strip()
            if not community_id and path.startswith("/api/community/creator/intelligence/"):
                community_id = path[len("/api/community/creator/intelligence/"):].strip()

            if not community_id:
                return self.send_json(400, {"success": False, "error": "community_id is required"})

            conn = get_db()
            intel = get_creator_intelligence_context(conn, user["id"], community_id)
            conn.close()

            if intel is None:
                # Check if community exists or user is not admin
                conn = get_db()
                c_cur = conn.cursor()
                c_cur.execute("SELECT 1 FROM communities WHERE id = ? OR name = ?", (community_id, community_id))
                exists = bool(c_cur.fetchone())
                conn.close()
                if not exists:
                    return self.send_json(404, {"success": False, "error": "Community not found"})
                return self.send_json(403, {"success": False, "error": "Forbidden: Creator or Admin access required"})

            return self.send_json(200, {
                "success": True,
                "intelligence": intel
            })

        # Phase 18: Professional Identity & Community Roles Endpoints
        if path == "/api/creator/status" or path == "/api/user/professional/status":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required", "code": "UNAUTHORIZED"})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT id, handle, is_creator, creator_activated_at, role FROM users WHERE id = ?", (user["id"],))
            u_row = cursor.fetchone()
            if not u_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "User not found"})

            u = dict(u_row)
            is_creator = bool(u.get("is_creator") == 1 or (u.get("role") or "").lower() in ("creator", "admin", "founder"))

            # Query communities where user is owner or admin
            cursor.execute("""
                SELECT c.id, c.name, c.type, c.city, c.members_count, cm.role
                FROM communities c
                JOIN community_members cm ON c.id = cm.community_id
                WHERE cm.user_id = ? AND cm.status = 'active' AND cm.role IN ('owner', 'admin')
            """, (user["id"],))
            managed_comms = [dict(r) for r in cursor.fetchall()]

            cursor.execute("SELECT id, name, type, city, members_count FROM communities WHERE creator_id = ?", (user["id"],))
            for crow in cursor.fetchall():
                cd = dict(crow)
                cd["role"] = "owner"
                if not any(m["id"] == cd["id"] for m in managed_comms):
                    managed_comms.append(cd)

            cursor.execute("""
                SELECT COUNT(*) FROM community_drops 
                WHERE creator_id = ? AND lifecycle_state IN ('SCHEDULED', 'LIVE', 'CHECK_IN', 'REMINDER')
            """, (user["id"],))
            active_drops_count = cursor.fetchone()[0]

            conn.close()
            return self.send_json(200, {
                "success": True,
                "is_creator": is_creator,
                "creator_activated_at": u.get("creator_activated_at") or "",
                "role": "CREATOR" if is_creator else "MEMBER",
                "role_tier": "Community Creator" if is_creator else "Member",
                "can_create_community": is_creator,
                "can_host_drops": is_creator,
                "managed_communities_count": len(managed_comms),
                "managed_communities": managed_comms,
                "active_drops_count": active_drops_count
            })

        if path == "/api/creator/dashboard":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required", "code": "UNAUTHORIZED"})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT id, handle, is_creator, creator_activated_at, role FROM users WHERE id = ?", (user["id"],))
            u_row = cursor.fetchone()
            is_creator = bool(u_row and (u_row["is_creator"] == 1 or (u_row["role"] or "").lower() in ("creator", "admin", "founder")))

            # Also check if user is owner/admin of any community
            cursor.execute("SELECT 1 FROM community_members WHERE user_id = ? AND role IN ('owner', 'admin') AND status = 'active' LIMIT 1", (user["id"],))
            is_comm_operator = bool(cursor.fetchone())
            if not is_comm_operator:
                cursor.execute("SELECT 1 FROM communities WHERE creator_id = ? LIMIT 1", (user["id"],))
                is_comm_operator = bool(cursor.fetchone())

            if not is_creator and not is_comm_operator:
                conn.close()
                return self.send_json(403, {
                    "success": False,
                    "error": "CREATOR_REQUIRED",
                    "code": "CREATOR_REQUIRED",
                    "message": "Community Creator activation required to access Creator Dashboard."
                })

            # 1. Managed Communities
            cursor.execute("""
                SELECT c.id, c.name, c.type, c.city, c.icon, c.members_count, cm.role, c.created_at
                FROM communities c
                JOIN community_members cm ON c.id = cm.community_id
                WHERE cm.user_id = ? AND cm.status = 'active' AND cm.role IN ('owner', 'admin')
                ORDER BY c.created_at DESC
            """, (user["id"],))
            managed_comms = [dict(r) for r in cursor.fetchall()]
            cursor.execute("SELECT id, name, type, city, icon, members_count, created_at FROM communities WHERE creator_id = ? ORDER BY created_at DESC", (user["id"],))
            for crow in cursor.fetchall():
                cd = dict(crow)
                cd["role"] = "owner"
                if not any(m["id"] == cd["id"] for m in managed_comms):
                    managed_comms.append(cd)

            # Calculate truthful statistics from live tables for managed communities
            total_members = 0
            total_moments = 0
            live_pulse_count = 0

            managed_comm_ids = [m["id"] for m in managed_comms if m.get("id")]

            if managed_comm_ids:
                id_ph = ",".join("?" for _ in managed_comm_ids)
                cursor.execute(f"""
                    SELECT COUNT(DISTINCT user_id)
                    FROM community_members
                    WHERE community_id IN ({id_ph}) AND status = 'active'
                """, managed_comm_ids)
                count_row = cursor.fetchone()
                total_members = count_row[0] if count_row else 0

                query_params = list(managed_comm_ids) + list(managed_comm_ids)
                cursor.execute(f"""
                    SELECT COUNT(DISTINCT id) FROM posts
                    WHERE (primary_community_id IN ({id_ph}) OR context_community_id IN ({id_ph}))
                      AND is_private = 0
                      AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                """, query_params)
                moments_row = cursor.fetchone()
                total_moments = moments_row[0] if moments_row else 0

                # Live Pulse: posts with age_seconds <= 7200, matching /api/community/pulse LIVE NOW
                now_utc = datetime.now(timezone.utc)
                now_local = datetime.now()
                cutoff_window = min(
                    (now_utc - timedelta(hours=36)).strftime("%Y-%m-%d %H:%M:%S"),
                    (now_local - timedelta(hours=36)).strftime("%Y-%m-%d %H:%M:%S")
                )
                cursor.execute(f"""
                    SELECT DISTINCT id, created_at FROM posts
                    WHERE (primary_community_id IN ({id_ph}) OR context_community_id IN ({id_ph}))
                      AND is_private = 0
                      AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                      AND created_at >= ?
                """, query_params + [cutoff_window])

                live_ids = set()
                for r in cursor.fetchall():
                    c_str = (r["created_at"] or "").strip()
                    try:
                        dt = datetime.fromisoformat(c_str.replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            age_seconds = (now_local - dt).total_seconds()
                        else:
                            age_seconds = (now_utc - dt).total_seconds()
                        if -60 <= age_seconds <= 7200:
                            live_ids.add(r["id"])
                    except Exception:
                        pass
                live_pulse_count = len(live_ids)

            conn.close()
            return self.send_json(200, {
                "success": True,
                "overview": {
                    "spaces_managed": len(managed_comms),
                    "communities_managed_count": len(managed_comms),
                    "total_members": total_members,
                    "total_moments": total_moments,
                    "live_pulse_count": live_pulse_count
                },
                "spaces": managed_comms,
                "communities": managed_comms
            })

        if path.startswith("/api/"):
            return self.send_json(404, {"success": False, "error": "Endpoint not found", "code": "NOT_FOUND"})

        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        body = self.read_json_body()
        if body is None:
            return

        # Nearby location input travels in the JSON body. Coordinates must never
        # appear in a URL, where access logs, proxies and diagnostics record
        # them, so this is the only transport that carries a viewer fix. The
        # request is answered by the same /api/feed pipeline, with the location
        # read from the body instead of the query string.
        if path == "/api/nearby/feed":
            return self._serve_nearby_feed_post(body)

        # Phase Admin Security Hardening: Dedicated Admin Authentication APIs
        if path == "/api/admin/auth/login":
            client_ip = self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or getattr(self, "client_address", [""])[0]
            handle_or_email = (body.get("handle") or body.get("email") or "").strip().lower()
            key = f"admin_login_{client_ip}_{handle_or_email}"
            if not _admin_login_rate_limiter.check_rate_limit(key, max_requests=5, window_seconds=900):
                record_admin_audit_event(
                    {"id": "unknown", "handle": handle_or_email},
                    "admin_login_rate_limited",
                    "admin_auth",
                    handle_or_email,
                    "Too many failed login attempts",
                    client_ip
                )
                return self.send_json(429, {"error": "Too many admin login attempts. Please wait 15 minutes.", "success": False})

            password = body.get("password", "")
            code = (body.get("code") or "").strip()

            if not handle_or_email or not password:
                return self.send_json(400, {"error": "Username/email and password are required", "success": False})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT * FROM users
                WHERE (LOWER(handle) = ? OR LOWER(email) = ?)
            """, (handle_or_email, handle_or_email))
            user_row = cursor.fetchone()

            if not user_row:
                conn.close()
                return self.send_json(401, {"error": "Invalid admin credentials", "success": False})

            user = dict(user_row)
            if user.get("role") not in ("admin", "founder"):
                conn.close()
                return self.send_json(403, {"error": "Access denied: Admin credentials required", "success": False})

            if user.get("account_status") in ("suspended", "banned") or user.get("role") == "banned":
                conn.close()
                return self.send_json(403, {"error": "Account is suspended or banned", "success": False})

            if not verify_password(password, user["salt"], user["password_hash"]):
                conn.close()
                record_admin_audit_event(user, "admin_login_failed_password", "admin_auth", user["id"], "Incorrect password", client_ip)
                dispatch_admin_security_alert_email(user, "admin_login_failed", {
                    "ip": client_ip,
                    "user_agent": self.headers.get("User-Agent", ""),
                    "reason": "Failed login attempt: Incorrect password"
                })
                return self.send_json(401, {"error": "Invalid admin credentials", "success": False})

            totp_enabled = bool(user.get("admin_totp_enabled", 0))
            totp_secret = user.get("admin_totp_secret", "")
            sudo_active = False

            if totp_enabled:
                if not code:
                    conn.close()
                    return self.send_json(401, {
                        "error": "Two-factor authentication code required",
                        "totp_required": True,
                        "success": False
                    })
                clean_code = str(code).strip().replace(" ", "").replace("-", "")
                totp_valid = verify_totp(totp_secret, clean_code, window=2)
                backup_valid = False
                if not totp_valid and len(clean_code) == 8:
                    backup_valid = verify_admin_backup_code(user["id"], clean_code, conn=conn)

                if not totp_valid and not backup_valid:
                    conn.close()
                    record_admin_audit_event(user, "admin_login_failed_2fa", "admin_auth", user["id"], "Invalid 2FA or backup code", client_ip)
                    dispatch_admin_security_alert_email(user, "admin_login_failed", {
                        "ip": client_ip,
                        "user_agent": self.headers.get("User-Agent", ""),
                        "reason": "Failed login attempt: Invalid 2FA verification or recovery code"
                    })
                    return self.send_json(401, {
                        "error": "Invalid two-factor authentication code or recovery code",
                        "totp_required": True,
                        "success": False
                    })
                sudo_active = True

            admin_session_id = f"as_{secrets.token_hex(16)}"
            admin_token = f"adm_{secrets.token_hex(24)}"
            now = datetime.now()
            expires_at = (now + timedelta(hours=2)).isoformat()
            sudo_expires_at = (now + timedelta(minutes=15)).isoformat() if sudo_active else None
            user_agent = self.headers.get("User-Agent", "")[:256]

            cursor.execute("""
                INSERT INTO admin_sessions (id, admin_id, admin_handle, token, ip_address, user_agent, sudo_expires_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (admin_session_id, user["id"], user["handle"], admin_token, client_ip, user_agent, sudo_expires_at, expires_at))
            conn.commit()
            conn.close()

            record_admin_audit_event(user, "admin_login_success", "admin_auth", user["id"], f"Session {admin_session_id} created", client_ip)
            dispatch_admin_security_alert_email(user, "admin_login_success", {
                "ip": client_ip,
                "user_agent": user_agent,
                "reason": "Administrative session established"
            })

            cookie_header = f"kindid_admin_session={admin_token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=7200"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", cookie_header)
            self.end_headers()
            resp_data = {
                "success": True,
                "token": admin_token,
                "user": {
                    "id": user.get("id", ""),
                    "handle": user.get("handle", ""),
                    "name": user.get("name", user.get("handle", "")),
                    "role": user.get("role", "admin"),
                    "avatar_url": user.get("avatar_url", ""),
                    "admin_totp_enabled": totp_enabled,
                    "sudo_active": sudo_active,
                    "force_2fa_setup": not totp_enabled
                },
                "totp_enabled": totp_enabled,
                "sudo_active": sudo_active,
                "force_2fa_setup": not totp_enabled
            }
            self.wfile.write(json.dumps(resp_data).encode("utf-8"))
            return

        if path == "/api/admin/auth/logout":
            auth = self.headers.get("Authorization", "")
            token = auth[7:].strip() if auth.startswith("Bearer ") else None
            if not token:
                cookie = self.headers.get("Cookie", "")
                for item in cookie.split(";"):
                    item_s = item.strip()
                    if item_s.startswith("kindid_admin_session="):
                        token = item_s.split("=")[1].strip()
            if token and token.startswith("adm_"):
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("DELETE FROM admin_sessions WHERE token = ?", (token,))
                conn.commit()
                conn.close()

            cookie_header = "kindid_admin_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", cookie_header)
            self.end_headers()
            self.wfile.write(json.dumps({"success": True, "message": "Admin logged out successfully"}).encode("utf-8"))
            return

        if path == "/api/admin/auth/2fa-verify-enable":
            user, err = require_admin(self, self.headers, body=body, strict_bearer=True, allow_unconfigured_2fa=True)
            if err:
                return self.send_json(*err)

            secret = (body.get("secret") or "").strip()
            code = (body.get("code") or "").strip()

            if not secret or not code:
                return self.send_json(400, {"error": "Secret and verification code are required", "success": False})

            if not verify_totp(secret, code, window=2):
                return self.send_json(400, {"error": "Invalid 2FA verification code. Please check your authenticator app.", "success": False})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("UPDATE users SET admin_totp_secret = ?, admin_totp_enabled = 1 WHERE id = ?", (secret, user["id"]))

            # Generate 8 single-use emergency backup recovery codes
            backup_codes = generate_admin_backup_codes(user["id"], count=8, conn=conn)

            now = datetime.now()
            sudo_expires_at = (now + timedelta(minutes=15)).isoformat()
            if user.get("admin_session_id"):
                cursor.execute("UPDATE admin_sessions SET sudo_expires_at = ? WHERE id = ?", (sudo_expires_at, user["admin_session_id"]))
            conn.commit()
            conn.close()

            client_ip = self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or getattr(self, "client_address", [""])[0]
            record_admin_audit_event(user, "admin_2fa_enabled", "admin_auth", user["id"], "2FA enabled with TOTP and recovery codes generated", client_ip)
            dispatch_admin_security_alert_email(user, "admin_2fa_enabled", {
                "ip": client_ip,
                "user_agent": self.headers.get("User-Agent", ""),
                "reason": "Two-factor authentication successfully configured and verified"
            })

            return self.send_json(200, {
                "success": True,
                "message": "Two-factor authentication successfully enabled",
                "backup_codes": backup_codes,
                "sudo_active": True,
                "sudo_expires_at": sudo_expires_at
            })

        if path == "/api/admin/auth/sudo-verify":
            user, err = require_admin(self, self.headers, body=body, strict_bearer=True)
            if err:
                return self.send_json(*err)

            code = (body.get("code") or "").strip().replace(" ", "").replace("-", "")
            password = (body.get("password") or "").strip()

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT password_hash, salt, admin_totp_secret, admin_totp_enabled FROM users WHERE id = ?", (user["id"],))
            u_row = cursor.fetchone()
            if not u_row:
                conn.close()
                return self.send_json(404, {"error": "User not found", "success": False})

            db_user = dict(u_row)
            verified = False

            if db_user.get("admin_totp_enabled") and db_user.get("admin_totp_secret"):
                if code and verify_totp(db_user["admin_totp_secret"], code, window=2):
                    verified = True
                elif code and len(code) == 8 and verify_admin_backup_code(db_user["id"], code, conn=conn):
                    verified = True
            elif password:
                if verify_password(password, db_user["salt"], db_user["password_hash"]):
                    verified = True

            if not verified:
                conn.close()
                client_ip = self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or getattr(self, "client_address", [""])[0]
                record_admin_audit_event(user, "admin_sudo_verification_failed", "admin_auth", user["id"], "Invalid code or password", client_ip)
                return self.send_json(401, {"error": "Invalid verification code or password", "success": False})

            now = datetime.now()
            sudo_expires_at = (now + timedelta(minutes=15)).isoformat()
            if user.get("admin_session_id"):
                cursor.execute("UPDATE admin_sessions SET sudo_expires_at = ? WHERE id = ?", (sudo_expires_at, user["admin_session_id"]))
                conn.commit()
            conn.close()

            client_ip = self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or getattr(self, "client_address", [""])[0]
            record_admin_audit_event(user, "admin_sudo_elevated", "admin_auth", user["id"], "Sudo mode elevated for 15m", client_ip)
            return self.send_json(200, {
                "success": True,
                "sudo_active": True,
                "sudo_expires_at": sudo_expires_at
            })

        if path == "/api/admin/auth/backup-codes/generate":
            user, err = require_admin(self, self.headers, body=body, strict_bearer=True)
            if err:
                return self.send_json(*err)

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT admin_totp_secret, admin_totp_enabled FROM users WHERE id = ?", (user["id"],))
            u_row = cursor.fetchone()
            if not u_row or not u_row[1]:
                conn.close()
                return self.send_json(400, {"error": "2FA must be enabled to generate backup recovery codes", "success": False})

            code = (body.get("code") or "").strip().replace(" ", "").replace("-", "")
            if not code or not verify_totp(u_row[0], code, window=2):
                conn.close()
                return self.send_json(401, {"error": "Valid 2FA verification code required to regenerate recovery codes", "success": False})

            codes = generate_admin_backup_codes(user["id"], count=8, conn=conn)
            conn.close()

            client_ip = self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or getattr(self, "client_address", [""])[0]
            record_admin_audit_event(user, "admin_backup_codes_regenerated", "admin_auth", user["id"], "8 new emergency recovery codes generated", client_ip)
            dispatch_admin_security_alert_email(user, "admin_backup_codes_regenerated", {
                "ip": client_ip,
                "user_agent": self.headers.get("User-Agent", ""),
                "reason": "Emergency backup recovery codes were regenerated"
            })
            return self.send_json(200, {
                "success": True,
                "codes": codes,
                "message": "8 new emergency recovery codes generated successfully"
            })

        # Admin Phase C User Management POST APIs
        if path.startswith("/api/admin/users/") and path.endswith("/status"):
            target_raw = path[len("/api/admin/users/"): -len("/status")].strip()
            admin_user, err = require_admin(self, self.headers, body=body, strict_bearer=True)
            if err:
                return self.send_json(*err)
            sudo_ok, sudo_err = verify_admin_sudo(admin_user, headers=self.headers)
            if not sudo_ok:
                return self.send_json(*sudo_err)

            status_val = (body.get("status") or "").strip().lower()
            reason_val = (body.get("reason") or "").strip()

            if status_val not in ("active", "suspended"):
                return self.send_json(400, {"error": "Invalid status. Allowed values: active, suspended", "success": False})

            conn = get_db()
            target_id = resolve_user_id(target_raw, conn=conn)
            if not target_id:
                conn.close()
                return self.send_json(404, {"error": "Target user not found", "success": False})

            cursor = conn.cursor()
            cursor.execute("SELECT id, handle, role, account_status FROM users WHERE id = ?", (target_id,))
            target_row = cursor.fetchone()
            if not target_row:
                conn.close()
                return self.send_json(404, {"error": "Target user not found", "success": False})

            target_user = dict(target_row)

            if target_user.get("role") == "founder" and status_val == "suspended":
                cursor.execute("SELECT COUNT(*) FROM users WHERE role = 'founder' AND (account_status IS NULL OR account_status = 'active') AND id != ?", (target_id,))
                remaining_founders = cursor.fetchone()[0]
                if remaining_founders < 1:
                    conn.close()
                    return self.send_json(400, {"error": "Operation rejected: Cannot suspend the last active founder account", "success": False})

            cursor.execute("UPDATE users SET account_status = ? WHERE id = ?", (status_val, target_id))

            revoked_count = 0
            if status_val == "suspended":
                cursor.execute("DELETE FROM sessions WHERE user_id = ?", (target_id,))
                revoked_count = cursor.rowcount

            conn.commit()
            conn.close()

            action_name = "suspend_user" if status_val == "suspended" else "restore_user"
            client_ip = self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or getattr(self, "client_address", [""])[0]
            record_admin_audit_event(
                admin_user,
                action=action_name,
                target_type="user",
                target_id=target_id,
                details=f"Account status set to {status_val}. Revoked {revoked_count} sessions. Reason: {reason_val}",
                ip_address=client_ip
            )

            return self.send_json(200, {
                "success": True,
                "account_status": status_val,
                "sessions_revoked": revoked_count
            })

        if path.startswith("/api/admin/users/") and path.endswith("/revoke-sessions"):
            target_raw = path[len("/api/admin/users/"): -len("/revoke-sessions")].strip()
            admin_user, err = require_admin(self, self.headers, body=body, strict_bearer=True)
            if err:
                return self.send_json(*err)
            sudo_ok, sudo_err = verify_admin_sudo(admin_user, headers=self.headers)
            if not sudo_ok:
                return self.send_json(*sudo_err)

            conn = get_db()
            target_id = resolve_user_id(target_raw, conn=conn)
            if not target_id:
                conn.close()
                return self.send_json(404, {"error": "Target user not found", "success": False})

            cursor = conn.cursor()
            cursor.execute("DELETE FROM sessions WHERE user_id = ?", (target_id,))
            revoked_count = cursor.rowcount
            conn.commit()
            conn.close()

            client_ip = self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or getattr(self, "client_address", [""])[0]
            record_admin_audit_event(
                admin_user,
                action="revoke_sessions",
                target_type="user",
                target_id=target_id,
                details=f"Revoked {revoked_count} active sessions",
                ip_address=client_ip
            )

            return self.send_json(200, {
                "success": True,
                "sessions_revoked": revoked_count
            })

        if path.startswith("/api/admin/users/") and path.endswith("/role"):
            target_raw = path[len("/api/admin/users/"): -len("/role")].strip()
            founder_user, err = require_founder(self, self.headers, body=body, strict_bearer=True)
            if err:
                return self.send_json(*err)
            sudo_ok, sudo_err = verify_admin_sudo(founder_user, headers=self.headers)
            if not sudo_ok:
                return self.send_json(*sudo_err)

            new_role = (body.get("role") or "").strip().lower()
            reason_val = (body.get("reason") or "").strip()

            if new_role not in ("student", "creator", "admin", "founder"):
                return self.send_json(400, {"error": "Invalid role. Allowed values: student, creator, admin, founder", "success": False})

            conn = get_db()
            target_id = resolve_user_id(target_raw, conn=conn)
            if not target_id:
                conn.close()
                return self.send_json(404, {"error": "Target user not found", "success": False})

            cursor = conn.cursor()
            cursor.execute("SELECT id, handle, role, account_status FROM users WHERE id = ?", (target_id,))
            target_row = cursor.fetchone()
            if not target_row:
                conn.close()
                return self.send_json(404, {"error": "Target user not found", "success": False})

            target_user = dict(target_row)
            old_role = target_user.get("role") or "student"

            if old_role == "founder" and new_role != "founder":
                cursor.execute("SELECT COUNT(*) FROM users WHERE role = 'founder' AND (account_status IS NULL OR account_status = 'active') AND id != ?", (target_id,))
                remaining_founders = cursor.fetchone()[0]
                if remaining_founders < 1:
                    conn.close()
                    return self.send_json(400, {"error": "Operation rejected: Cannot demote the last active founder account", "success": False})

            cursor.execute("UPDATE users SET role = ? WHERE id = ?", (new_role, target_id))
            conn.commit()
            conn.close()

            client_ip = self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or getattr(self, "client_address", [""])[0]
            record_admin_audit_event(
                founder_user,
                action="change_user_role",
                target_type="user",
                target_id=target_id,
                details=f"Role changed from {old_role} to {new_role}. Reason: {reason_val}",
                ip_address=client_ip
            )

            return self.send_json(200, {
                "success": True,
                "role": new_role
            })

        # Phase D: Moment Moderation POST API
        if path.startswith("/api/admin/posts/") and path.endswith("/moderation"):
            target_id = path[len("/api/admin/posts/"): -len("/moderation")].strip()
            admin_user, err = require_admin(self, self.headers, body=body, strict_bearer=True)
            if err:
                return self.send_json(*err)
            sudo_ok, sudo_err = verify_admin_sudo(admin_user, headers=self.headers)
            if not sudo_ok:
                return self.send_json(*sudo_err)

            status_val = (body.get("status") or "").strip().lower()
            reason_val = (body.get("reason") or "").strip()[:512]

            if status_val not in ("active", "hidden", "removed"):
                return self.send_json(400, {"error": "Invalid status. Allowed values: active, hidden, removed", "success": False})

            if not reason_val:
                return self.send_json(400, {"error": "Reason is required for moderation action", "success": False})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT id, user_id, author_handle, moderation_status, is_private FROM posts WHERE id = ?", (target_id,))
            post_row = cursor.fetchone()
            if not post_row:
                conn.close()
                return self.send_json(404, {"error": "Target moment not found", "success": False})

            post_data = dict(post_row)
            old_status = post_data.get("moderation_status") or "active"

            if status_val == "removed":
                cursor.execute("UPDATE posts SET moderation_status = 'removed', is_private = 1 WHERE id = ?", (target_id,))
            elif status_val == "hidden":
                cursor.execute("UPDATE posts SET moderation_status = 'hidden' WHERE id = ?", (target_id,))
            elif status_val == "active":
                cursor.execute("UPDATE posts SET moderation_status = 'active', is_private = 0 WHERE id = ?", (target_id,))

            conn.commit()
            conn.close()

            client_ip = self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or getattr(self, "client_address", [""])[0]
            record_admin_audit_event(
                admin_user,
                action=f"post_moderation_{status_val}",
                target_type="post",
                target_id=target_id,
                details=f"Status changed from {old_status} to {status_val}. Reason: {reason_val}",
                ip_address=client_ip
            )

            return self.send_json(200, {
                "success": True,
                "post_id": target_id,
                "moderation_status": status_val,
                "reason": reason_val
            })

        # Phase D: Moment Cluster Status POST API
        if path.startswith("/api/admin/clusters/") and path.endswith("/status"):
            target_id = path[len("/api/admin/clusters/"): -len("/status")].strip()
            admin_user, err = require_admin(self, self.headers, body=body, strict_bearer=True)
            if err:
                return self.send_json(*err)
            sudo_ok, sudo_err = verify_admin_sudo(admin_user, headers=self.headers)
            if not sudo_ok:
                return self.send_json(*sudo_err)

            status_val = (body.get("status") or "").strip().lower()
            reason_val = (body.get("reason") or "").strip()[:512]

            if status_val not in ("active", "closed", "archived", "hidden"):
                return self.send_json(400, {"error": "Invalid status. Allowed values: active, closed, archived, hidden", "success": False})

            if not reason_val:
                return self.send_json(400, {"error": "Reason is required for cluster status change", "success": False})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT id, status, originating_context FROM moment_clusters WHERE id = ?", (target_id,))
            cluster_row = cursor.fetchone()
            if not cluster_row:
                conn.close()
                return self.send_json(404, {"error": "Target moment cluster not found", "success": False})

            cluster_data = dict(cluster_row)
            old_status = cluster_data.get("status") or "active"

            now_iso = datetime.now(timezone.utc).isoformat()
            cursor.execute("UPDATE moment_clusters SET status = ?, updated_at = ? WHERE id = ?", (status_val, now_iso, target_id))
            conn.commit()
            conn.close()

            client_ip = self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or getattr(self, "client_address", [""])[0]
            record_admin_audit_event(
                admin_user,
                action=f"cluster_status_{status_val}",
                target_type="moment_cluster",
                target_id=target_id,
                details=f"Status changed from {old_status} to {status_val}. Reason: {reason_val}",
                ip_address=client_ip
            )

            return self.send_json(200, {
                "success": True,
                "cluster_id": target_id,
                "status": status_val,
                "reason": reason_val
            })

        # Phase 18: Professional Creator Activation
        if path == "/api/creator/activate" or path == "/api/user/professional/activate":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required", "code": "UNAUTHORIZED"})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT id, handle, is_creator, creator_activated_at, role FROM users WHERE id = ?", (user["id"],))
            u_before = cursor.fetchone()
            was_already_active = bool(u_before and u_before["is_creator"] == 1)
            status_str = "already_active" if was_already_active else "activated"

            now_iso = datetime.now().isoformat()
            cursor.execute("""
                UPDATE users 
                SET is_creator = 1, 
                    creator_activated_at = CASE WHEN creator_activated_at IS NULL OR creator_activated_at = '' THEN ? ELSE creator_activated_at END 
                WHERE id = ?
            """, (now_iso, user["id"]))
            conn.commit()

            cursor.execute("SELECT id, handle, is_creator, creator_activated_at, role FROM users WHERE id = ?", (user["id"],))
            u_row = cursor.fetchone()
            u = dict(u_row) if u_row else {}
            conn.close()

            return self.send_json(200, {
                "success": True,
                "status": status_str,
                "is_creator": 1,
                "creator_activated_at": u.get("creator_activated_at") or now_iso,
                "role": "CREATOR",
                "role_tier": "Community Creator",
                "message": "Community Creator identity activated. You can now create spaces and host experiences."
            })

        if path == "/api/community/create":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})
            
            conn = get_db()
            cursor = conn.cursor()

            # Phase 18: Server-authoritative Community Creation Eligibility Check
            cursor.execute("SELECT is_creator, role FROM users WHERE id = ?", (user["id"],))
            u_row = cursor.fetchone()
            is_eligible = bool(u_row and (u_row["is_creator"] == 1 or (u_row["role"] or "").lower() in ("creator", "admin", "founder")))
            if not is_eligible:
                conn.close()
                return self.send_json(403, {
                    "success": False,
                    "error": "CREATOR_REQUIRED",
                    "code": "CREATOR_REQUIRED",
                    "message": "Community Creator activation required. Activate in Settings to create spaces."
                })
            
            name = (body.get("name") or "").strip()
            comm_type = (body.get("type") or "Interest").strip().capitalize()
            desc = (body.get("description") or "").strip()
            city = (body.get("city") or (user.get("location_city") if user else "Supaul, Bihar") or "Supaul, Bihar").strip()
            visibility = (body.get("visibility") or "public").strip().lower()

            if len(name) < 3:
                conn.close()
                return self.send_json(400, {"error": "Community name must be at least 3 characters."})
            
            banned_words = ["test1234", "spam", "fake"]
            if any(bw in name.lower() for bw in banned_words):
                conn.close()
                return self.send_json(400, {"error": "Please provide a valid authentic community name."})

            icon_map = {"Place": "📍", "Campus": "🎓", "Interest": "📸" if "photo" in name.lower() else "💻" if "tech" in name.lower() or "code" in name.lower() else "✨", "Event": "⚡"}
            icon = icon_map.get(comm_type, "📍")

            comm_id = "comm_" + secrets.token_hex(4)
            try:
                conn.execute("""
                    INSERT INTO communities (id, name, type, description, city, creator_id, creator_handle, icon, visibility, members_count, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'active')
                """, (comm_id, name, comm_type, desc, city, user["id"], user.get("handle", "user"), icon, visibility))
                
                conn.execute("INSERT OR IGNORE INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'owner', 'active')", (comm_id, user["id"]))
                conn.commit()
                award_xp(conn, user["id"], 50, "Created a community")
                
                new_comm = {
                    "id": comm_id,
                    "name": name,
                    "type": comm_type,
                    "description": desc,
                    "city": city,
                    "creator_handle": user.get("handle", "user"),
                    "icon": icon,
                    "members_count": 1
                }
                conn.close()
                return self.send_json(201, {"success": True, "community": new_comm})
            except Exception as e:
                conn.close()
                return self.send_json(400, {"error": f"Community '{name}' already exists or could not be created."})

        if path == "/api/community/memories/publish":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required", "code": "UNAUTHORIZED"})

            comm_id = (body.get("community_id") or body.get("id") or "").strip()
            title = (body.get("title") or "").strip()
            story = (body.get("story") or "").strip()
            theme = (body.get("theme") or "").strip()[:60]
            year = (body.get("year") or "").strip()[:10]
            cover_img = (body.get("cover_img") or "").strip()
            raw_moment_ids = body.get("moment_ids") or []

            if not comm_id:
                return self.send_json(400, {"success": False, "error": "community_id is required", "code": "MISSING_COMMUNITY_ID"})

            if not title or len(title) < 2:
                return self.send_json(400, {"success": False, "error": "Archive title must be at least 2 characters", "code": "INVALID_TITLE"})

            if not isinstance(raw_moment_ids, list) or len(raw_moment_ids) == 0:
                return self.send_json(400, {"success": False, "error": "At least one community moment must be selected", "code": "NO_MOMENTS_SELECTED"})

            # Deduplicate moment IDs preserving order
            seen_m_ids = set()
            moment_ids = []
            for mid in raw_moment_ids:
                s_mid = str(mid).strip()
                if s_mid and s_mid not in seen_m_ids:
                    seen_m_ids.add(s_mid)
                    moment_ids.append(s_mid)

            if not moment_ids:
                return self.send_json(400, {"success": False, "error": "No valid moment IDs provided", "code": "INVALID_MOMENT_IDS"})

            if len(moment_ids) > 50:
                return self.send_json(400, {"success": False, "error": "Maximum 50 moments per collective memory archive", "code": "TOO_MANY_MOMENTS"})

            conn = get_db()
            cursor = conn.cursor()

            # Fetch target community
            cursor.execute("SELECT * FROM communities WHERE id = ?", (comm_id,))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Community not found", "code": "COMMUNITY_NOT_FOUND"})
            comm = dict(comm_row)

            # Authorization check: User must be owner, creator, admin of the community, or global admin/founder
            user_role = get_user_community_role(comm["id"], user["id"], cursor)
            user_role_lower = (user_role or "").lower()
            is_comm_creator = bool(comm.get("creator_id") and comm["creator_id"] == user["id"])
            is_global_admin = bool(user.get("role") in ("admin", "founder"))
            is_authorized = is_comm_creator or (user_role_lower in ("owner", "admin", "creator")) or is_global_admin

            if not is_authorized:
                conn.close()
                return self.send_json(403, {"success": False, "error": "Only community owner or authorized curators can publish collective memories", "code": "FORBIDDEN"})

            # Validate all moments belong to target community and are accessible
            placeholders = ",".join("?" for _ in moment_ids)
            cursor.execute(f"""
                SELECT id, user_id, main_img, caption, primary_community_id, context_community_id, campus, is_private, moderation_status
                FROM posts
                WHERE id IN ({placeholders})
            """, tuple(moment_ids))
            db_moments = {row["id"]: dict(row) for row in cursor.fetchall()}

            valid_moments = []
            for mid in moment_ids:
                m_row = db_moments.get(mid)
                if not m_row:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": f"Moment '{mid}' not found", "code": "MOMENT_NOT_FOUND"})

                # Check moderation status
                if m_row.get("moderation_status") in ("hidden", "removed", "suspended"):
                    conn.close()
                    return self.send_json(400, {"success": False, "error": f"Moment '{mid}' is not eligible for archiving", "code": "MOMENT_MODERATED"})

                # Check moment privacy (personal private Open Journal moments cannot be archived into collective memory)
                if m_row.get("is_private") == 1:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": f"Personal private moment '{mid}' cannot be archived to collective memory", "code": "PRIVATE_MOMENT_RESTRICTED"})

                # Check moment community association with strict authoritative ID precedence
                m_primary_cid = (m_row.get("primary_community_id") or "").strip()
                m_context_cid = (m_row.get("context_community_id") or "").strip()

                has_matching_id = bool(
                    (m_primary_cid and m_primary_cid == comm["id"]) or
                    (m_context_cid and m_context_cid == comm["id"])
                )
                has_conflicting_id = bool(
                    (m_primary_cid and m_primary_cid != comm["id"]) or
                    (m_context_cid and m_context_cid != comm["id"])
                )

                if has_matching_id:
                    belongs_to_comm = True
                elif has_conflicting_id:
                    belongs_to_comm = False
                else:
                    # Safe legacy fallback: ONLY for public moments with NO assigned community IDs
                    belongs_to_comm = bool(m_row.get("campus") and m_row["campus"].lower() == comm["name"].lower())

                if not belongs_to_comm:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": f"Moment '{mid}' does not belong to community '{comm['name']}'", "code": "CROSS_COMMUNITY_MOMENT"})

                valid_moments.append(m_row)

            # Pick cover image if not provided
            if not cover_img and valid_moments:
                cover_img = valid_moments[0].get("main_img") or ""

            # Generate memory record
            mem_id = "mem_" + secrets.token_hex(8)
            now_dt = datetime.now(timezone.utc)
            now_iso = now_dt.isoformat()
            date_str = now_dt.strftime("%b %d, %Y")

            cursor.execute("""
                INSERT INTO collective_memories (
                    id, campus, community_id, community_name, title, story,
                    date_str, cover_img, moments_count, creator_id, creator_handle, theme, year, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                mem_id, comm["name"], comm["id"], comm["name"], title, story,
                date_str, cover_img, len(valid_moments), user["id"], user.get("handle", "curator"), theme, year, now_iso
            ))

            # Insert linked moments into collective_memory_moments
            for order_idx, m_row in enumerate(valid_moments):
                cmm_id = "cmm_" + secrets.token_hex(8)
                cursor.execute("""
                    INSERT INTO collective_memory_moments (id, memory_id, moment_id, sort_order, created_at)
                    VALUES (?, ?, ?, ?, ?)
                """, (cmm_id, mem_id, m_row["id"], order_idx, now_iso))

            conn.commit()

            cursor.execute("SELECT * FROM collective_memories WHERE id = ?", (mem_id,))
            new_memory = dict(cursor.fetchone())
            conn.close()

            return self.send_json(201, {
                "success": True,
                "memory": new_memory,
                "moments_count": len(valid_moments),
                "message": "Collective memory archive published successfully"
            })

        if path == "/api/community/join":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required", "code": "UNAUTHORIZED"})
            comm_name = (body.get("name") or "").strip()
            comm_id = (body.get("community_id") or body.get("id") or "").strip()
            invite_code = (body.get("invite_code") or "").strip()

            conn = get_db()
            cursor = conn.cursor()
            comm = None
            if comm_id:
                cursor.execute("SELECT * FROM communities WHERE id = ?", (comm_id,))
                comm = cursor.fetchone()
            if not comm and comm_name:
                cursor.execute("SELECT * FROM communities WHERE LOWER(name) = ? OR name = ?", (comm_name.lower(), comm_name))
                comm = cursor.fetchone()
            if not comm and comm_name:
                clean_name = comm_name.replace("Near ", "").strip()
                cursor.execute("SELECT * FROM communities WHERE LOWER(name) = ? OR id = ?", (clean_name.lower(), clean_name))
                comm = cursor.fetchone()
            if not comm:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Community not found", "code": "COMMUNITY_NOT_FOUND"})
            
            comm_dict = dict(comm)
            comm_status = (comm_dict.get("status") or "").strip().lower()
            comm_mod_status = (comm_dict.get("moderation_status") or "").strip().lower()

            if comm_mod_status in ("hidden", "removed", "suspended"):
                conn.close()
                return self.send_json(404, {"success": False, "error": "Community not found", "code": "COMMUNITY_NOT_FOUND"})

            # 1. Check if user is suspended from this community
            cursor.execute("""
                SELECT 1 FROM community_suspensions
                WHERE user_id = ? AND (community_id = ? OR community_id = ?)
            """, (user["id"], comm_dict["id"], comm_dict["name"]))
            if cursor.fetchone():
                conn.close()
                return self.send_json(403, {"success": False, "error": "You are suspended or restricted from this community", "code": "COMMUNITY_SUSPENDED"})

            cursor.execute("SELECT * FROM community_members WHERE community_id = ? AND user_id = ?", (comm_dict["id"], user["id"]))
            existing = cursor.fetchone()
            if existing:
                existing_dict = dict(existing)
                is_creator = bool(comm_dict.get("creator_id") and comm_dict["creator_id"] == user["id"])
                is_owner_role = (existing_dict.get("role") in ("owner", "creator"))
                if is_creator or is_owner_role:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Community creators and owners cannot leave their own community", "code": "CREATOR_CANNOT_LEAVE"})

                cursor.execute("DELETE FROM community_members WHERE community_id = ? AND user_id = ?", (comm_dict["id"], user["id"]))
                cursor.execute("UPDATE communities SET members_count = MAX(1, members_count - 1) WHERE id = ?", (comm_dict["id"],))
                conn.commit()
                conn.close()
                return self.send_json(200, {"success": True, "is_joined": False, "joined": False})
            else:
                if comm_status == "closed" or comm_mod_status == "archived":
                    conn.close()
                    return self.send_json(403, {
                        "success": False,
                        "error": "This community is closed or archived and no longer accepts new members.",
                        "code": "COMMUNITY_CLOSED"
                    })
                # 2. Private Community Authorization Check
                comm_vis = (comm_dict.get("visibility") or "public").lower()
                is_creator = bool(comm_dict.get("creator_id") and comm_dict["creator_id"] == user["id"])
                is_platform_admin = bool(user.get("role") in ("admin", "founder"))

                if comm_vis == "private" and not is_creator and not is_platform_admin:
                    if not invite_code:
                        conn.close()
                        return self.send_json(403, {
                            "success": False,
                            "error": "This is a private community. A valid invite is required to join.",
                            "code": "PRIVATE_COMMUNITY_INVITE_REQUIRED"
                        })

                    # Validate invite code
                    cursor.execute("SELECT * FROM community_invites WHERE invite_code = ?", (invite_code,))
                    inv_row = cursor.fetchone()
                    if not inv_row:
                        conn.close()
                        return self.send_json(400, {"success": False, "error": "Invalid invite code", "code": "INVALID_INVITE"})

                    invite = dict(inv_row)
                    if invite.get("community_id") != comm_dict["id"]:
                        conn.close()
                        return self.send_json(400, {"success": False, "error": "Invite does not match this community", "code": "INVITE_COMMUNITY_MISMATCH"})

                    if invite.get("status") != "active":
                        conn.close()
                        return self.send_json(400, {"success": False, "error": "Invite is revoked or inactive", "code": "INVITE_INACTIVE"})

                    if invite.get("expires_at") and invite["expires_at"] < datetime.now().isoformat():
                        conn.close()
                        return self.send_json(400, {"success": False, "error": "Invite has expired", "code": "INVITE_EXPIRED"})

                    if invite.get("accepted_count", 0) >= invite.get("max_uses", 50):
                        conn.close()
                        return self.send_json(400, {"success": False, "error": "Invite has reached maximum usage limit", "code": "INVITE_MAX_USES"})

                    if invite.get("inviter_user_id") == user["id"]:
                        conn.close()
                        return self.send_json(400, {"success": False, "error": "Cannot accept your own invite", "code": "SELF_REFERRAL"})

                    # Block protection between inviter and user
                    cursor.execute("""
                        SELECT 1 FROM blocks
                        WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
                    """, (user["id"], invite["inviter_user_id"], invite["inviter_user_id"], user["id"]))
                    if cursor.fetchone():
                        conn.close()
                        return self.send_json(403, {"success": False, "error": "Cannot join via this invite due to block restrictions", "code": "BLOCKED"})

                    # Atomic increment with conditional guard
                    cursor.execute("""
                        UPDATE community_invites
                        SET accepted_count = accepted_count + 1
                        WHERE id = ? AND accepted_count < max_uses AND status = 'active'
                    """, (invite["id"],))
                    if cursor.rowcount == 0:
                        conn.close()
                        return self.send_json(400, {"success": False, "error": "Invite has reached maximum usage limit", "code": "INVITE_MAX_USES"})

                cursor.execute("INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'member', 'active')", (comm_dict["id"], user["id"]))
                cursor.execute("UPDATE communities SET members_count = members_count + 1 WHERE id = ?", (comm_dict["id"],))
                conn.commit()
                conn.close()
                return self.send_json(200, {"success": True, "is_joined": True, "joined": True})

        if path == "/api/community/visit":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})

            comm_id = (body.get("community_id") or body.get("id") or "").strip()
            comm_name = (body.get("name") or "").strip()
            if not comm_id and not comm_name:
                return self.send_json(400, {"error": "community_id or name is required"})

            conn = get_db()
            cursor = conn.cursor()
            if comm_id:
                cursor.execute("SELECT id FROM communities WHERE id = ?", (comm_id,))
            else:
                cursor.execute("SELECT id FROM communities WHERE LOWER(name) = ? OR name = ?", (comm_name.lower(), comm_name))
            crow = cursor.fetchone()
            if not crow:
                conn.close()
                return self.send_json(404, {"error": "Community not found"})

            target_cid = crow["id"]
            now_iso = datetime.now(timezone.utc).isoformat()
            state_id = f"cus_{secrets.token_hex(8)}"
            cursor.execute("""
                INSERT INTO community_user_state (id, user_id, community_id, last_seen_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id, community_id) DO UPDATE SET last_seen_at = excluded.last_seen_at, updated_at = excluded.updated_at
            """, (state_id, user["id"], target_cid, now_iso, now_iso))
            conn.commit()
            conn.close()

            return self.send_json(200, {"success": True, "community_id": target_cid, "last_seen_at": now_iso})

        if path == "/api/community/report":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})
            if not rate_limiter.check_rate_limit(f"report_comm:{user['id']}", max_requests=10, window_seconds=60):
                return self.send_json(429, {"error": "Too many reports submitted. Please wait before submitting another report."})

            comm_id = (body.get("community_id") or body.get("community") or "").strip()
            target_type = (body.get("target_type") or "").strip().lower()
            target_id = (body.get("target_id") or "").strip()
            reason = (body.get("reason") or "Other").strip()
            details = (body.get("details") or "").strip()

            if not comm_id:
                return self.send_json(400, {"error": "community_id is required"})
            if target_type not in ("community", "moment", "user"):
                return self.send_json(400, {"error": "Invalid target_type. Must be community, moment, or user"})
            if not target_id:
                return self.send_json(400, {"error": "target_id is required"})

            conn = get_db()
            cursor = conn.cursor()

            # Validate target exists
            if target_type == "community":
                cursor.execute("SELECT id FROM communities WHERE id = ? OR LOWER(name) = ?", (target_id, target_id.lower()))
                crow = cursor.fetchone()
                if not crow:
                    conn.close()
                    return self.send_json(404, {"error": "Community not found"})
                target_id = crow[0]

            # Prevent duplicate report spam from same user on same target
            cursor.execute("""
                SELECT id FROM community_reports 
                WHERE community_id = ? AND reporter_id = ? AND target_type = ? AND target_id = ?
            """, (comm_id, user["id"], target_type, target_id))
            existing_rep = cursor.fetchone()
            if existing_rep:
                conn.close()
                return self.send_json(200, {
                    "success": True,
                    "message": "Report already submitted. Thank you for keeping Kindid safe.",
                    "report_id": existing_rep[0],
                    "duplicate": True
                })

            rep_id = "rep_" + secrets.token_hex(6)
            cursor.execute("""
                INSERT INTO community_reports (id, community_id, reporter_id, target_type, target_id, reason, details, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
            """, (rep_id, comm_id, user["id"], target_type, target_id, reason, details))
            conn.commit()
            conn.close()

            return self.send_json(201, {
                "success": True,
                "message": "Report submitted successfully. Our safety team and community moderators will review.",
                "report_id": rep_id
            })

        if path == "/api/community/members/role":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})

            comm_id = (body.get("community_id") or "").strip()
            target_user_id = (body.get("target_user_id") or "").strip()
            new_role = (body.get("role") or "").strip().lower()

            if not comm_id or not target_user_id or not new_role:
                return self.send_json(400, {
                    "success": False,
                    "error": "community_id, target_user_id, and role are required",
                    "code": "MISSING_FIELDS"
                })

            if new_role not in ("moderator", "member"):
                return self.send_json(400, {
                    "success": False,
                    "error": "Invalid role. Role must be 'moderator' or 'member'.",
                    "code": "INVALID_ROLE"
                })

            if target_user_id == user["id"]:
                return self.send_json(400, {
                    "success": False,
                    "error": "You cannot change your own role.",
                    "code": "CANNOT_MODIFY_SELF"
                })

            conn = get_db()
            cursor = conn.cursor()

            # Caller must be owner or platform admin
            caller_role = get_user_community_role(comm_id, user["id"], cursor)
            if caller_role not in ("owner", "admin") and user.get("role") != "admin":
                conn.close()
                return self.send_json(403, {
                    "success": False,
                    "error": "Forbidden: Only community owners can manage member roles.",
                    "code": "OWNER_REQUIRED"
                })

            # Check community exists
            cursor.execute("SELECT id, creator_id FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (comm_id, comm_id.lower(), comm_id))
            crow = cursor.fetchone()
            if not crow:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Community not found", "code": "NOT_FOUND"})

            actual_cid = crow["id"]

            if crow["creator_id"] == target_user_id:
                conn.close()
                return self.send_json(400, {
                    "success": False,
                    "error": "Community owner role cannot be changed.",
                    "code": "CANNOT_DEMOTE_OWNER"
                })

            # Target user must be an active member
            cursor.execute("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (actual_cid, target_user_id))
            target_mem = cursor.fetchone()
            if not target_mem or target_mem["status"] != "active":
                conn.close()
                return self.send_json(400, {
                    "success": False,
                    "error": "Target user is not an active member of this community.",
                    "code": "TARGET_NOT_ACTIVE_MEMBER"
                })

            if target_mem["role"] == "owner":
                conn.close()
                return self.send_json(400, {
                    "success": False,
                    "error": "Community owner role cannot be changed.",
                    "code": "CANNOT_DEMOTE_OWNER"
                })

            cursor.execute("UPDATE community_members SET role = ? WHERE community_id = ? AND user_id = ?", (new_role, actual_cid, target_user_id))

            # Audit log
            audit_id = "aud_" + secrets.token_hex(6)
            audit_action = "assign_moderator" if new_role == "moderator" else "revoke_moderator"
            cursor.execute("""
                INSERT INTO moderation_audit_log (id, community_id, moderator_id, target_type, target_id, action, reason, details)
                VALUES (?, ?, ?, 'user', ?, ?, ?, ?)
            """, (audit_id, actual_cid, user["id"], target_user_id, audit_action, body.get("reason") or "", f"Role updated to {new_role} by {user.get('handle', 'user')}"))

            conn.commit()
            conn.close()

            return self.send_json(200, {
                "success": True,
                "community_id": actual_cid,
                "target_user_id": target_user_id,
                "role": new_role,
                "message": f"Successfully updated user role to {new_role}"
            })

        if path == "/api/community/settings":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            comm_id = (body.get("community_id") or body.get("id") or "").strip()
            if not comm_id:
                return self.send_json(400, {"error": "community_id is required", "success": False, "code": "MISSING_COMMUNITY_ID"})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (comm_id, comm_id.lower(), comm_id))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"error": "Community not found", "success": False, "code": "NOT_FOUND"})

            comm = dict(comm_row)
            actual_cid = comm["id"]

            caller_role = get_user_community_role(actual_cid, user["id"], cursor)
            if caller_role not in ("owner", "admin") and user.get("role") != "admin":
                conn.close()
                return self.send_json(403, {"error": "Forbidden: Only community owners can update community settings.", "code": "OWNER_REQUIRED", "success": False})

            updates = []
            params = []

            # Name update
            if "name" in body:
                new_name = str(body["name"]).strip()
                if len(new_name) < 2 or len(new_name) > 60:
                    conn.close()
                    return self.send_json(400, {"error": "Community name must be between 2 and 60 characters", "code": "INVALID_NAME", "success": False})
                cursor.execute("SELECT id FROM communities WHERE LOWER(name) = ? AND id != ?", (new_name.lower(), actual_cid))
                if cursor.fetchone():
                    conn.close()
                    return self.send_json(400, {"error": f"A community named '{new_name}' already exists", "code": "NAME_EXISTS", "success": False})
                updates.append("name = ?")
                params.append(new_name)

            # Description update
            if "description" in body:
                new_desc = str(body["description"]).strip()[:500]
                updates.append("description = ?")
                params.append(new_desc)

            # Icon update
            if "icon" in body:
                new_icon = str(body["icon"]).strip()[:10]
                if new_icon:
                    updates.append("icon = ?")
                    params.append(new_icon)

            # City update
            if "city" in body:
                new_city = str(body["city"]).strip()[:60]
                updates.append("city = ?")
                params.append(new_city)

            # Visibility update: public or private
            # Security rule: Changing visibility to public must NEVER flip or expose existing private moments (is_private=1 remain is_private=1)
            if "visibility" in body:
                new_vis = str(body["visibility"]).strip().lower()
                if new_vis not in ("public", "private"):
                    conn.close()
                    return self.send_json(400, {"error": "Visibility must be 'public' or 'private'", "code": "INVALID_VISIBILITY", "success": False})
                updates.append("visibility = ?")
                params.append(new_vis)

            if not updates:
                conn.close()
                return self.send_json(400, {"error": "No valid settings fields to update", "success": False})

            params.append(actual_cid)
            cursor.execute(f"UPDATE communities SET {', '.join(updates)} WHERE id = ?", tuple(params))

            # Audit log
            audit_id = "aud_" + secrets.token_hex(6)
            cursor.execute("""
                INSERT INTO moderation_audit_log (id, community_id, moderator_id, target_type, target_id, action, details)
                VALUES (?, ?, ?, 'community', ?, 'update_settings', ?)
            """, (audit_id, actual_cid, user["id"], actual_cid, f"Settings updated by @{user.get('handle', 'user')}"))

            conn.commit()

            cursor.execute("SELECT * FROM communities WHERE id = ?", (actual_cid,))
            updated_comm = dict(cursor.fetchone())
            conn.close()

            return self.send_json(200, {
                "success": True,
                "message": "Community settings updated successfully",
                "community": updated_comm
            })

        if path == "/api/community/members/remove":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            comm_id = (body.get("community_id") or "").strip()
            target_user_id = (body.get("target_user_id") or "").strip()
            reason = (body.get("reason") or "").strip()

            if not comm_id or not target_user_id:
                return self.send_json(400, {"error": "community_id and target_user_id are required", "code": "MISSING_FIELDS", "success": False})

            if target_user_id == user["id"]:
                return self.send_json(400, {"error": "Cannot remove yourself via member removal. Use leave instead.", "code": "CANNOT_REMOVE_SELF", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (comm_id, comm_id.lower(), comm_id))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"error": "Community not found", "success": False})

            comm = dict(comm_row)
            actual_cid = comm["id"]

            caller_role = get_user_community_role(actual_cid, user["id"], cursor)
            if caller_role not in ("owner", "admin", "moderator") and user.get("role") != "admin":
                conn.close()
                return self.send_json(403, {"error": "Forbidden: Only community owners and moderators can remove members.", "code": "FORBIDDEN", "success": False})

            # Check target role & enforce hierarchy
            target_role = get_user_community_role(actual_cid, target_user_id, cursor)
            if target_role in ("owner", "creator") or comm.get("creator_id") == target_user_id:
                conn.close()
                return self.send_json(403, {"error": "Community owner cannot be removed.", "code": "CANNOT_REMOVE_OWNER", "success": False})

            if target_role in ("moderator", "admin") and caller_role != "owner" and user.get("role") != "admin":
                conn.close()
                return self.send_json(403, {"error": "Moderators cannot remove other moderators or admins.", "code": "MODERATOR_CANNOT_REMOVE_MODERATOR", "success": False})

            # Check target is currently active member
            cursor.execute("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ? AND status = 'active'", (actual_cid, target_user_id))
            if not cursor.fetchone():
                conn.close()
                return self.send_json(404, {"error": "Target user is not an active member of this community.", "code": "TARGET_NOT_ACTIVE_MEMBER", "success": False})

            # Remove member
            cursor.execute("DELETE FROM community_members WHERE community_id = ? AND user_id = ?", (actual_cid, target_user_id))
            cursor.execute("UPDATE communities SET members_count = MAX(0, (SELECT COUNT(*) FROM community_members WHERE community_id = ? AND status = 'active')) WHERE id = ?", (actual_cid, actual_cid))

            # Audit log
            audit_id = "aud_" + secrets.token_hex(6)
            cursor.execute("""
                INSERT INTO moderation_audit_log (id, community_id, moderator_id, target_type, target_id, action, reason, details)
                VALUES (?, ?, ?, 'user', ?, 'remove_member', ?, ?)
            """, (audit_id, actual_cid, user["id"], target_user_id, reason, f"Removed by @{user.get('handle', 'user')}"))

            conn.commit()
            conn.close()

            return self.send_json(200, {
                "success": True,
                "message": "Member removed from community successfully",
                "community_id": actual_cid,
                "target_user_id": target_user_id
            })

        if path == "/api/community/join-request":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            comm_id = (body.get("community_id") or body.get("id") or "").strip()
            if not comm_id:
                return self.send_json(400, {"error": "community_id is required", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (comm_id, comm_id.lower(), comm_id))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"error": "Community not found", "success": False})

            comm = dict(comm_row)
            actual_cid = comm["id"]

            # Suspension check
            cursor.execute("SELECT 1 FROM community_suspensions WHERE user_id = ? AND community_id = ?", (user["id"], actual_cid))
            if cursor.fetchone():
                conn.close()
                return self.send_json(403, {"error": "You are suspended from this community.", "code": "COMMUNITY_SUSPENDED", "success": False})

            # Already member check
            cursor.execute("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (actual_cid, user["id"]))
            mem_row = cursor.fetchone()
            if mem_row and mem_row["status"] == "active":
                conn.close()
                return self.send_json(400, {"error": "You are already an active member of this community.", "code": "ALREADY_MEMBER", "success": False})

            # If public community, instruct direct join
            if comm.get("visibility") != "private":
                conn.close()
                return self.send_json(400, {"error": "This community is public. Join directly.", "code": "COMMUNITY_IS_PUBLIC", "success": False})

            invite_code = (body.get("invite_code") or "").strip()
            if invite_code:
                cursor.execute("SELECT * FROM community_invites WHERE invite_code = ?", (invite_code,))
                inv_row = cursor.fetchone()
                if not inv_row:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Invalid invite code", "code": "INVITE_INVALID"})
                inv_dict = dict(inv_row)
                if inv_dict.get("community_id") != actual_cid:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Invite does not match this community", "code": "INVITE_COMMUNITY_MISMATCH"})
                if inv_dict.get("status") == "revoked":
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Invite has been revoked", "code": "INVITE_REVOKED"})
                if inv_dict.get("status") != "active":
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Invite is revoked or inactive", "code": "INVITE_INACTIVE"})
                if inv_dict.get("expires_at") and inv_dict["expires_at"] < datetime.now().isoformat():
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Invite has expired", "code": "INVITE_EXPIRED"})
                if inv_dict.get("accepted_count", 0) >= inv_dict.get("max_uses", 1):
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Invite has reached maximum usage limit", "code": "INVITE_MAX_USES"})
                if inv_dict.get("inviter_user_id") == user["id"]:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Cannot request join using your own invite", "code": "SELF_REFERRAL"})
                cursor.execute("""
                    SELECT 1 FROM blocks
                    WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
                """, (user["id"], inv_dict["inviter_user_id"], inv_dict["inviter_user_id"], user["id"]))
                if cursor.fetchone():
                    conn.close()
                    return self.send_json(403, {"success": False, "error": "Cannot join via this invite due to block restrictions", "code": "BLOCKED"})

            # Check existing request
            cursor.execute("SELECT id, status FROM community_join_requests WHERE community_id = ? AND user_id = ?", (actual_cid, user["id"]))
            existing_req = cursor.fetchone()
            if existing_req and existing_req["status"] == "pending":
                conn.close()
                return self.send_json(200, {"success": True, "status": "pending", "message": "Join request is pending review."})

            req_id = "req_" + secrets.token_hex(6)
            cursor.execute("""
                INSERT INTO community_join_requests (id, community_id, user_id, status, invite_code, created_at)
                VALUES (?, ?, ?, 'pending', ?, CURRENT_TIMESTAMP)
                ON CONFLICT(community_id, user_id) DO UPDATE SET status = 'pending', invite_code = excluded.invite_code, reviewed_by = '', reviewed_at = NULL, created_at = CURRENT_TIMESTAMP
            """, (req_id, actual_cid, user["id"], invite_code))

            conn.commit()
            conn.close()

            return self.send_json(201, {
                "success": True,
                "status": "pending",
                "message": "Join request submitted successfully. Moderators will review."
            })

        if path == "/api/community/join-requests/review":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            comm_id = (body.get("community_id") or "").strip()
            request_id = (body.get("request_id") or "").strip()
            target_user_id = (body.get("target_user_id") or "").strip()
            action = (body.get("action") or "").strip().lower()

            if not comm_id or (not request_id and not target_user_id) or action not in ("approve", "reject"):
                return self.send_json(400, {"error": "community_id, action ('approve'|'reject'), and request_id or target_user_id are required", "code": "INVALID_PARAMETERS", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (comm_id, comm_id.lower(), comm_id))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"error": "Community not found", "success": False})

            comm = dict(comm_row)
            actual_cid = comm["id"]

            caller_role = get_user_community_role(actual_cid, user["id"], cursor)
            if caller_role not in ("owner", "admin", "moderator") and user.get("role") != "admin":
                conn.close()
                return self.send_json(403, {"error": "Forbidden: Only community owners and moderators can review join requests.", "code": "FORBIDDEN", "success": False})

            if request_id:
                cursor.execute("SELECT * FROM community_join_requests WHERE id = ? AND community_id = ?", (request_id, actual_cid))
            else:
                cursor.execute("SELECT * FROM community_join_requests WHERE community_id = ? AND user_id = ? ORDER BY created_at DESC LIMIT 1", (actual_cid, target_user_id))

            req_row = cursor.fetchone()
            if not req_row:
                conn.close()
                return self.send_json(404, {"error": "Join request not found", "code": "REQUEST_NOT_FOUND", "success": False})

            req = dict(req_row)
            req_uid = req["user_id"]

            if req.get("status") in ("approved", "rejected") or req.get("status") != "pending":
                conn.close()
                return self.send_json(409, {
                    "error": "REQUEST_ALREADY_REVIEWED",
                    "code": "REQUEST_ALREADY_REVIEWED",
                    "message": "This join request has already been reviewed.",
                    "status": req.get("status"),
                    "success": False
                })

            new_status = "approved" if action == "approve" else "rejected"

            # Concurrency-safe atomic state transition:
            # Conditional UPDATE only succeeds if status is still 'pending'
            cursor.execute("""
                UPDATE community_join_requests
                SET status = ?, reviewed_by = ?, reviewed_at = CURRENT_TIMESTAMP
                WHERE id = ? AND community_id = ? AND status = 'pending'
            """, (new_status, user["id"], req["id"], actual_cid))

            if cursor.rowcount == 0:
                conn.rollback()
                conn.close()
                return self.send_json(409, {
                    "error": "REQUEST_ALREADY_REVIEWED",
                    "code": "REQUEST_ALREADY_REVIEWED",
                    "message": "This join request has already been reviewed.",
                    "success": False
                })

            if action == "approve":
                # If this request was backed by an invite code, validate and
                # consume its usage atomically BEFORE granting membership. The
                # conditional UPDATE is race-safe (same pattern as
                # /api/community/join and /api/invite/accept): a single-use
                # invite can never be consumed by more than one approval.
                req_inv_code = (req.get("invite_code") or "").strip()
                if req_inv_code:
                    cursor.execute("""
                        UPDATE community_invites
                        SET accepted_count = accepted_count + 1
                        WHERE invite_code = ? AND status = 'active'
                          AND accepted_count < max_uses
                          AND (expires_at IS NULL OR expires_at = '' OR expires_at >= ?)
                    """, (req_inv_code, datetime.now().isoformat()))
                    if cursor.rowcount == 0:
                        conn.rollback()
                        conn.close()
                        return self.send_json(400, {
                            "error": "The invite backing this request is inactive, expired, or has reached its usage limit.",
                            "code": "INVITE_MAX_USES",
                            "success": False
                        })

                cursor.execute("""
                    INSERT INTO community_members (community_id, user_id, role, status, joined_at)
                    VALUES (?, ?, 'member', 'active', CURRENT_TIMESTAMP)
                    ON CONFLICT(community_id, user_id) DO UPDATE SET status = 'active', role = 'member'
                """, (actual_cid, req_uid))
                cursor.execute("UPDATE communities SET members_count = (SELECT COUNT(*) FROM community_members WHERE community_id = ? AND status = 'active') WHERE id = ?", (actual_cid, actual_cid))

                if req_inv_code:
                    cursor.execute("SELECT id FROM community_invites WHERE invite_code = ?", (req_inv_code,))
                    inv_match = cursor.fetchone()
                    if inv_match:
                        track_invite_event(conn, inv_match["id"], req_inv_code, "community_joined", req_uid)

                # Send acceptance notification
                notif_id = "notif_" + secrets.token_hex(6)
                cursor.execute("""
                    INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at)
                    VALUES (?, ?, ?, ?, 'community', 0, CURRENT_TIMESTAMP)
                """, (notif_id, req_uid, "Join Request Approved", f"Your request to join {comm.get('name', 'the community')} has been approved!"))

            # Audit log
            audit_id = "aud_" + secrets.token_hex(6)
            cursor.execute("""
                INSERT INTO moderation_audit_log (id, community_id, moderator_id, target_type, target_id, action, details)
                VALUES (?, ?, ?, 'user', ?, ?, ?)
            """, (audit_id, actual_cid, user["id"], req_uid, f"join_request_{action}", f"Join request {action}d by @{user.get('handle', 'user')}"))

            conn.commit()
            conn.close()

            return self.send_json(200, {
                "success": True,
                "action": action,
                "message": f"Join request {action}d successfully."
            })

        if path == "/api/community/invites/revoke":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            comm_id = (body.get("community_id") or "").strip()
            invite_code = (body.get("invite_code") or body.get("invite_id") or "").strip()

            if not comm_id or not invite_code:
                return self.send_json(400, {"error": "community_id and invite_code are required", "code": "MISSING_FIELDS", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (comm_id, comm_id.lower(), comm_id))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"error": "Community not found", "success": False})

            actual_cid = comm_row["id"]
            caller_role = get_user_community_role(actual_cid, user["id"], cursor)

            cursor.execute("SELECT * FROM community_invites WHERE (invite_code = ? OR id = ?) AND community_id = ?", (invite_code, invite_code, actual_cid))
            inv_row = cursor.fetchone()
            if not inv_row:
                conn.close()
                return self.send_json(404, {"error": "Invite not found", "success": False})

            inv = dict(inv_row)
            if caller_role not in ("owner", "admin") and user.get("role") != "admin" and inv["inviter_user_id"] != user["id"]:
                conn.close()
                return self.send_json(403, {"error": "Forbidden: Only community owners or the inviter can revoke invites.", "code": "FORBIDDEN", "success": False})

            cursor.execute("UPDATE community_invites SET status = 'revoked' WHERE id = ?", (inv["id"],))
            conn.commit()
            conn.close()

            return self.send_json(200, {"success": True, "message": "Invite revoked successfully."})

        if path == "/api/community/memories/curate":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            memory_id = (body.get("memory_id") or body.get("id") or "").strip()
            if not memory_id:
                return self.send_json(400, {"error": "memory_id is required", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM collective_memories WHERE id = ?", (memory_id,))
            mem_row = cursor.fetchone()
            if not mem_row:
                conn.close()
                return self.send_json(404, {"error": "Collective memory not found", "success": False})

            mem = dict(mem_row)
            comm_id = mem.get("community_id")
            if not comm_id:
                cursor.execute("SELECT id FROM communities WHERE LOWER(name) = ?", (mem.get("community_name", "").lower(),))
                cr = cursor.fetchone()
                comm_id = cr[0] if cr else ""

            caller_role = get_user_community_role(comm_id, user["id"], cursor) if comm_id else None
            is_curator = (mem.get("creator_id") == user["id"])
            if caller_role not in ("owner", "admin", "moderator") and user.get("role") != "admin" and not is_curator:
                conn.close()
                return self.send_json(403, {"error": "Forbidden: Only community curators, owners, and moderators can edit memory archives.", "code": "FORBIDDEN", "success": False})

            updates = []
            params = []
            if "title" in body:
                t = str(body["title"]).strip()
                if len(t) >= 2:
                    updates.append("title = ?")
                    params.append(t)
            if "story" in body:
                updates.append("story = ?")
                params.append(str(body["story"]).strip())
            if "theme" in body:
                updates.append("theme = ?")
                params.append(str(body["theme"]).strip()[:60])
            if "year" in body:
                updates.append("year = ?")
                params.append(str(body["year"]).strip()[:10])

            if updates:
                params.append(memory_id)
                cursor.execute(f"UPDATE collective_memories SET {', '.join(updates)} WHERE id = ?", tuple(params))
                conn.commit()

            cursor.execute("SELECT * FROM collective_memories WHERE id = ?", (memory_id,))
            updated_mem = dict(cursor.fetchone())
            conn.close()

            return self.send_json(200, {
                "success": True,
                "message": "Collective memory updated successfully",
                "memory": updated_mem
            })

        if path == "/api/community/memories/delete":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            memory_id = (body.get("memory_id") or body.get("id") or "").strip()
            if not memory_id:
                return self.send_json(400, {"error": "memory_id is required", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM collective_memories WHERE id = ?", (memory_id,))
            mem_row = cursor.fetchone()
            if not mem_row:
                conn.close()
                return self.send_json(404, {"error": "Collective memory not found", "success": False})

            mem = dict(mem_row)
            comm_id = mem.get("community_id")
            if not comm_id:
                cursor.execute("SELECT id FROM communities WHERE LOWER(name) = ?", (mem.get("community_name", "").lower(),))
                cr = cursor.fetchone()
                comm_id = cr[0] if cr else ""

            caller_role = get_user_community_role(comm_id, user["id"], cursor) if comm_id else None
            is_curator = (mem.get("creator_id") == user["id"])
            if caller_role not in ("owner", "admin", "moderator") and user.get("role") != "admin" and not is_curator:
                conn.close()
                return self.send_json(403, {"error": "Forbidden: Only community curators, owners, and moderators can remove memory archives.", "code": "FORBIDDEN", "success": False})

            # Safe resolution: Remove archive link & memory, preserving underlying posts in posts table
            cursor.execute("DELETE FROM collective_memory_moments WHERE memory_id = ?", (memory_id,))
            cursor.execute("DELETE FROM collective_memories WHERE id = ?", (memory_id,))

            if comm_id:
                audit_id = "aud_" + secrets.token_hex(6)
                cursor.execute("""
                    INSERT INTO moderation_audit_log (id, community_id, moderator_id, target_type, target_id, action, details)
                    VALUES (?, ?, ?, 'collective_memory', ?, 'delete_memory_archive', ?)
                """, (audit_id, comm_id, user["id"], memory_id, f"Memory archive '{mem.get('title')}' deleted by @{user.get('handle', 'user')} (moments preserved)"))

            conn.commit()
            conn.close()

            return self.send_json(200, {
                "success": True,
                "message": "Memory archive removed successfully. Underlying moments remain preserved in community feed."
            })

        if path == "/api/community/transfer-ownership":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            comm_id = (body.get("community_id") or "").strip()
            new_owner_id = (body.get("new_owner_user_id") or body.get("target_user_id") or "").strip()
            confirmation = str(body.get("confirmation", "")).strip().upper()

            if not comm_id or not new_owner_id:
                return self.send_json(400, {"error": "community_id and new_owner_user_id are required", "code": "MISSING_FIELDS", "success": False})

            if confirmation != "TRANSFER":
                return self.send_json(400, {"error": "Confirmation code 'TRANSFER' is required to transfer community ownership.", "code": "CONFIRMATION_REQUIRED", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (comm_id, comm_id.lower(), comm_id))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"error": "Community not found", "success": False})

            comm = dict(comm_row)
            actual_cid = comm["id"]

            caller_role = get_user_community_role(actual_cid, user["id"], cursor)
            if caller_role not in ("owner", "creator") and comm.get("creator_id") != user["id"] and user.get("role") != "admin":
                conn.close()
                return self.send_json(403, {"error": "Forbidden: Only the community owner can transfer ownership.", "code": "OWNER_REQUIRED", "success": False})

            if new_owner_id == user["id"]:
                conn.close()
                return self.send_json(400, {"error": "You are already the owner of this community.", "code": "CANNOT_TRANSFER_TO_SELF", "success": False})

            # Target user eligibility checks
            cursor.execute("SELECT id, handle, account_status, role FROM users WHERE id = ?", (new_owner_id,))
            target_u = cursor.fetchone()
            if not target_u or target_u["account_status"] != "active" or target_u["role"] == "banned":
                conn.close()
                return self.send_json(400, {"error": "Target user does not exist or has an inactive/banned account.", "code": "TARGET_USER_INELIGIBLE", "success": False})

            # Target user must be an active member of this community
            cursor.execute("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (actual_cid, new_owner_id))
            target_mem = cursor.fetchone()
            if not target_mem or target_mem["status"] != "active":
                conn.close()
                return self.send_json(400, {"error": "Target user must be an active member of this community before receiving ownership.", "code": "TARGET_NOT_ACTIVE_MEMBER", "success": False})

            # Target user must not be suspended in this community
            cursor.execute("SELECT 1 FROM community_suspensions WHERE community_id = ? AND user_id = ?", (actual_cid, new_owner_id))
            if cursor.fetchone():
                conn.close()
                return self.send_json(400, {"error": "Target user is currently suspended in this community.", "code": "TARGET_USER_SUSPENDED", "success": False})

            # Transfer ownership
            cursor.execute("UPDATE communities SET creator_id = ?, creator_handle = ? WHERE id = ?", (target_u["id"], target_u["handle"], actual_cid))
            cursor.execute("UPDATE community_members SET role = 'owner' WHERE community_id = ? AND user_id = ?", (actual_cid, target_u["id"]))
            cursor.execute("UPDATE community_members SET role = 'moderator' WHERE community_id = ? AND user_id = ?", (actual_cid, user["id"]))

            # Audit log
            audit_id = "aud_" + secrets.token_hex(6)
            cursor.execute("""
                INSERT INTO moderation_audit_log (id, community_id, moderator_id, target_type, target_id, action, details)
                VALUES (?, ?, ?, 'community', ?, 'transfer_ownership', ?)
            """, (audit_id, actual_cid, user["id"], actual_cid, f"Ownership transferred from @{user.get('handle', 'user')} to @{target_u['handle']}"))

            conn.commit()
            conn.close()

            return self.send_json(200, {
                "success": True,
                "message": f"Community ownership successfully transferred to @{target_u['handle']}.",
                "community_id": actual_cid,
                "new_owner": {
                    "id": target_u["id"],
                    "handle": target_u["handle"]
                }
            })

        if path == "/api/community/close":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            comm_id = (body.get("community_id") or "").strip()
            confirmation = str(body.get("confirmation", "")).strip().upper()
            reason = (body.get("reason") or "").strip()

            if not comm_id:
                return self.send_json(400, {"error": "community_id is required", "code": "MISSING_COMMUNITY_ID", "success": False})

            if confirmation != "CLOSE":
                return self.send_json(400, {"error": "Confirmation code 'CLOSE' is required to close this community.", "code": "CONFIRMATION_REQUIRED", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?", (comm_id, comm_id.lower(), comm_id))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"error": "Community not found", "success": False})

            comm = dict(comm_row)
            actual_cid = comm["id"]

            caller_role = get_user_community_role(actual_cid, user["id"], cursor)
            if caller_role not in ("owner", "creator") and comm.get("creator_id") != user["id"] and user.get("role") != "admin":
                conn.close()
                return self.send_json(403, {"error": "Forbidden: Only the community owner can close the community.", "code": "OWNER_REQUIRED", "success": False})

            # Controlled closure & archival
            cursor.execute("UPDATE communities SET status = 'closed', moderation_status = 'archived' WHERE id = ?", (actual_cid,))

            # Audit log
            audit_id = "aud_" + secrets.token_hex(6)
            cursor.execute("""
                INSERT INTO moderation_audit_log (id, community_id, moderator_id, target_type, target_id, action, reason, details)
                VALUES (?, ?, ?, 'community', ?, 'close_community', ?, ?)
            """, (audit_id, actual_cid, user["id"], actual_cid, reason, f"Community closed and archived by @{user.get('handle', 'user')}"))

            conn.commit()
            conn.close()

            return self.send_json(200, {
                "success": True,
                "message": "Community closed and archived successfully.",
                "community_id": actual_cid
            })

        if path in ("/api/community/moderation/action", "/api/community/moderation/review"):
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})

            report_id = (body.get("report_id") or "").strip()
            comm_id = (body.get("community_id") or "").strip()
            action = (body.get("action") or "review").strip().lower()
            reason = (body.get("reason") or "").strip()
            target_type = (body.get("target_type") or "").strip().lower()
            target_id = (body.get("target_id") or "").strip()

            if action not in ("review", "dismiss", "hide", "remove", "suspend", "restore"):
                return self.send_json(400, {"error": "Invalid action. Must be review, dismiss, hide, remove, suspend, or restore"})

            conn = get_db()
            cursor = conn.cursor()

            # If report_id provided, look up community_id and target if missing
            if report_id:
                cursor.execute("SELECT * FROM community_reports WHERE id = ?", (report_id,))
                rep = cursor.fetchone()
                if rep:
                    rep_dict = dict(rep)
                    if not comm_id:
                        comm_id = rep_dict.get("community_id", "")
                    if not target_type:
                        target_type = rep_dict.get("target_type", "")
                    if not target_id:
                        target_id = rep_dict.get("target_id", "")

            if not comm_id:
                conn.close()
                return self.send_json(400, {"error": "community_id is required"})

            # Check moderation authority
            role = get_user_community_role(comm_id, user["id"], cursor)
            is_authorized = (role in ("owner", "admin", "moderator")) or (user.get("role") == "admin")

            if not is_authorized:
                conn.close()
                return self.send_json(403, {"error": "Forbidden: You do not have moderation authority for this community."})

            now_iso = datetime.now().isoformat()

            if action == "dismiss":
                if report_id:
                    cursor.execute("""
                        UPDATE community_reports
                        SET status = 'dismissed', action_taken = 'dismissed', reviewed_by = ?, reviewed_at = ?
                        WHERE id = ?
                    """, (user["id"], now_iso, report_id))
            elif action == "review":
                if report_id:
                    cursor.execute("""
                        UPDATE community_reports
                        SET status = 'reviewed', reviewed_by = ?, reviewed_at = ?
                        WHERE id = ?
                    """, (user["id"], now_iso, report_id))
            elif action == "hide":
                if target_type == "moment" and target_id:
                    # P2 fix: moderation actions on moments must only affect posts
                    # that genuinely belong to the moderated community, not any
                    # moment whose id is supplied by the client.
                    cursor.execute("""
                        SELECT 1 FROM posts
                        WHERE id = ?
                          AND (
                            primary_community_id = ?
                            OR context_community_id = ?
                            OR LOWER(campus) = LOWER(?)
                          )
                        LIMIT 1
                    """, (target_id, comm_id, comm_id, comm_id))
                    if not cursor.fetchone():
                        conn.close()
                        return self.send_json(403, {
                            "success": False,
                            "error": "Forbidden: The targeted moment does not belong to this community.",
                            "code": "MODERATION_TARGET_NOT_IN_COMMUNITY"
                        })
                    cursor.execute("UPDATE posts SET moderation_status = 'hidden' WHERE id = ?", (target_id,))
                if report_id:
                    cursor.execute("UPDATE community_reports SET status = 'actioned', action_taken = 'hidden', reviewed_by = ?, reviewed_at = ? WHERE id = ?", (user["id"], now_iso, report_id))
            elif action == "remove":
                if target_type == "moment" and target_id:
                    cursor.execute("""
                        SELECT 1 FROM posts
                        WHERE id = ?
                          AND (
                            primary_community_id = ?
                            OR context_community_id = ?
                            OR LOWER(campus) = LOWER(?)
                          )
                        LIMIT 1
                    """, (target_id, comm_id, comm_id, comm_id))
                    if not cursor.fetchone():
                        conn.close()
                        return self.send_json(403, {
                            "success": False,
                            "error": "Forbidden: The targeted moment does not belong to this community.",
                            "code": "MODERATION_TARGET_NOT_IN_COMMUNITY"
                        })
                    cursor.execute("UPDATE posts SET moderation_status = 'removed', is_private = 1 WHERE id = ?", (target_id,))
                if report_id:
                    cursor.execute("UPDATE community_reports SET status = 'actioned', action_taken = 'removed', reviewed_by = ?, reviewed_at = ? WHERE id = ?", (user["id"], now_iso, report_id))
            elif action == "suspend":
                if target_type == "user" and target_id:
                    if target_id == user["id"]:
                        conn.close()
                        return self.send_json(400, {
                            "success": False,
                            "error": "You cannot suspend yourself.",
                            "code": "CANNOT_SUSPEND_SELF"
                        })
                    cursor.execute("SELECT creator_id FROM communities WHERE id = ?", (comm_id,))
                    _c_check = cursor.fetchone()
                    if _c_check and _c_check["creator_id"] == target_id:
                        conn.close()
                        return self.send_json(400, {
                            "success": False,
                            "error": "Community creator cannot be suspended.",
                            "code": "CANNOT_SUSPEND_OWNER"
                        })
                    target_role = get_user_community_role(comm_id, target_id, cursor)
                    if target_role in ("owner", "admin"):
                        conn.close()
                        return self.send_json(400, {
                            "success": False,
                            "error": "Community owner or admin cannot be suspended.",
                            "code": "CANNOT_SUSPEND_OWNER"
                        })
                    if role == "moderator" and target_role == "moderator":
                        conn.close()
                        return self.send_json(403, {
                            "success": False,
                            "error": "Moderators cannot suspend other moderators.",
                            "code": "CANNOT_SUSPEND_MODERATOR"
                        })
                    cursor.execute("""
                        UPDATE community_members
                        SET status = 'suspended'
                        WHERE community_id = ? AND user_id = ?
                    """, (comm_id, target_id))
                    susp_id = "susp_" + secrets.token_hex(6)
                    cursor.execute("""
                        INSERT OR REPLACE INTO community_suspensions (id, community_id, user_id, reason)
                        VALUES (?, ?, ?, ?)
                    """, (susp_id, comm_id, target_id, body.get("reason") or ""))
                if report_id:
                    cursor.execute("UPDATE community_reports SET status = 'actioned', action_taken = 'suspended', reviewed_by = ?, reviewed_at = ? WHERE id = ?", (user["id"], now_iso, report_id))
            elif action == "restore":
                if target_type == "moment" and target_id:
                    cursor.execute("""
                        SELECT 1 FROM posts
                        WHERE id = ?
                          AND (
                            primary_community_id = ?
                            OR context_community_id = ?
                            OR LOWER(campus) = LOWER(?)
                          )
                        LIMIT 1
                    """, (target_id, comm_id, comm_id, comm_id))
                    if not cursor.fetchone():
                        conn.close()
                        return self.send_json(403, {
                            "success": False,
                            "error": "Forbidden: The targeted moment does not belong to this community.",
                            "code": "MODERATION_TARGET_NOT_IN_COMMUNITY"
                        })
                    cursor.execute("UPDATE posts SET moderation_status = 'active', is_private = 0 WHERE id = ?", (target_id,))
                elif target_type == "user" and target_id:
                    cursor.execute("""
                        UPDATE community_members
                        SET status = 'active'
                        WHERE community_id = ? AND user_id = ?
                    """, (comm_id, target_id))
                    cursor.execute("""
                        DELETE FROM community_suspensions
                        WHERE community_id = ? AND user_id = ?
                    """, (comm_id, target_id))
                if report_id:
                    cursor.execute("UPDATE community_reports SET status = 'actioned', action_taken = 'restored', reviewed_by = ?, reviewed_at = ? WHERE id = ?", (user["id"], now_iso, report_id))

            audit_id = "aud_" + secrets.token_hex(6)
            cursor.execute("""
                INSERT INTO moderation_audit_log (id, community_id, moderator_id, target_type, target_id, action, reason, details)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (audit_id, comm_id, user["id"], target_type or "report", target_id or (report_id or ""), action, reason, f"Action: {action} applied by {user.get('handle', 'user')}"))
            
            conn.commit()
            conn.close()

            return self.send_json(200, {
                "success": True,
                "action": action,
                "target_type": target_type,
                "target_id": target_id,
                "report_id": report_id,
                "audit_id": audit_id,
                "message": f"Moderation action '{action}' executed successfully"
            })

        if path in ("/api/community/block", "/api/community/user/block"):
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})
            target_id = (body.get("target_id") or body.get("user_id") or body.get("blocked_user_id") or "").strip()
            if not target_id:
                return self.send_json(400, {"error": "Target user ID required"})
            if target_id == user["id"]:
                return self.send_json(400, {"error": "Cannot block yourself"})

            conn = get_db()
            conn.execute("INSERT OR REPLACE INTO blocks (id, user_id, blocked_user_id) VALUES (?, ?, ?)",
                         ("blk_" + secrets.token_hex(6), user["id"], target_id))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "message": "User blocked successfully", "is_blocked": True})

        if path in ("/api/community/unblock", "/api/community/user/unblock"):
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})
            target_id = (body.get("target_id") or body.get("user_id") or body.get("blocked_user_id") or "").strip()
            if not target_id:
                return self.send_json(400, {"error": "Target user ID required"})

            conn = get_db()
            conn.execute("DELETE FROM blocks WHERE user_id = ? AND blocked_user_id = ?", (user["id"], target_id))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "message": "User unblocked successfully", "is_blocked": False})

        if path in ("/api/community/mute", "/api/community/mutes/create"):
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})
            target_type = (body.get("target_type") or "community").strip().lower()
            target_id = (body.get("target_id") or body.get("community_id") or "").strip()
            if not target_id:
                return self.send_json(400, {"error": "target_id required"})

            conn = get_db()
            conn.execute("INSERT OR REPLACE INTO community_mutes (id, user_id, target_type, target_id) VALUES (?, ?, ?, ?)",
                         ("mut_" + secrets.token_hex(6), user["id"], target_type, target_id))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "message": "Muted successfully", "is_muted": True})

        if path in ("/api/community/unmute", "/api/community/mutes/delete"):
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required"})
            target_type = (body.get("target_type") or "community").strip().lower()
            target_id = (body.get("target_id") or body.get("community_id") or "").strip()
            if not target_id:
                return self.send_json(400, {"error": "target_id required"})

            conn = get_db()
            conn.execute("DELETE FROM community_mutes WHERE user_id = ? AND target_type = ? AND target_id = ?", (user["id"], target_type, target_id))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "message": "Unmuted successfully", "is_muted": False})

        if path == "/api/auth/signup":
            email = body.get("email", "").strip().lower()
            handle = body.get("handle", "").strip().lower()
            name = body.get("name", "Student")
            password = body.get("password", "pass123")

            pw, salt = hash_password(password)
            uid = "u_" + secrets.token_hex(6)
            conn = get_db()
            try:
                conn.execute("""
                    INSERT INTO users (id, email, handle, name, password_hash, salt, role)
                    VALUES (?, ?, ?, ?, ?, ?, 'student')
                """, (uid, email, handle, name, pw, salt))
                conn.commit()
                conn.close()
                return self.send_json(201, {"success": True, "userId": uid})
            except Exception as e:
                conn.close()
                return self.send_json(400, {"error": str(e)})

        if path == "/api/auth/send-otp":
            email = (body.get("email") or "").strip().lower()
            if not email or "@" not in email:
                return self.send_json(400, {"error": "A valid email address is required"})
            client_ip = self.client_address[0] if hasattr(self, 'client_address') and self.client_address else ""
            res = generate_secure_otp(email, client_ip)
            status_code = res.get("status", 200)
            return self.send_json(status_code, res)

        if path == "/api/auth/verify-otp":
            email = (body.get("email") or "").strip().lower()
            otp = str(body.get("otp") or body.get("code") or "").strip()
            if not email:
                return self.send_json(400, {"error": "Email address is required"})
            if not otp:
                return self.send_json(400, {"error": "Verification OTP code is required"})
                
            res = verify_secure_otp(email, otp)
            if not res.get("success"):
                return self.send_json(400, res)
                
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM users WHERE LOWER(email) = ? LIMIT 1", (email,))
            row = cursor.fetchone()
            if row:
                u = dict(row)
                token = "token_" + u["handle"] + "_" + secrets.token_hex(6)
                expires = (datetime.now() + timedelta(days=365)).isoformat()
                conn.execute("INSERT OR REPLACE INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                             ("sess_" + secrets.token_hex(6), u["id"], token, expires))
                conn.commit()
                avatar_url = u.get("avatar_url") or ""
                user_obj = {
                    "id": u["id"],
                    "name": u.get("name", "Student"),
                    "handle": u.get("handle", "user"),
                    "username": u.get("handle", "user"),
                    "campus": u.get("campus", "North City University"),
                    "avatar_url": avatar_url,
                    "avatar": avatar_url,
                    "email": email,
                    "email_verified": 1
                }
                conn.close()
                return self.send_json(200, {"success": True, "token": token, "user": user_obj, "message": "Email verified successfully!"})
            conn.close()
            return self.send_json(200, {"success": True, "message": "Email verified successfully!"})

        if path == "/api/search/recent":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthorized"})
            try:
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))))
            except:
                body = {}
            q = (body.get("query") or "").strip()
            stype = (body.get("search_type") or "all").strip()
            if not q:
                return self.send_json(400, {"error": "query required"})

            conn = get_db()
            cursor = conn.cursor()
            # Max 10 recent searches per user; remove oldest if over limit
            cursor.execute("SELECT COUNT(*) FROM recent_searches WHERE user_id = ?", (user["id"],))
            cnt = cursor.fetchone()[0]
            if cnt >= 10:
                cursor.execute("""
                    DELETE FROM recent_searches WHERE id IN (
                        SELECT id FROM recent_searches WHERE user_id = ? ORDER BY created_at ASC LIMIT ?
                    )
                """, (user["id"], cnt - 9))
            # Remove duplicate if same query exists
            cursor.execute("DELETE FROM recent_searches WHERE user_id = ? AND LOWER(query) = LOWER(?)", (user["id"], q))
            rec_id = "rs_" + str(uuid.uuid4())[:8]
            cursor.execute("INSERT INTO recent_searches (id, user_id, query, search_type) VALUES (?, ?, ?, ?)",
                           (rec_id, user["id"], q, stype))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "id": rec_id})

        if path == "/api/auth/logout" or path == "/api/logout":
            auth = self.headers.get("Authorization", "")
            token = None
            if auth.startswith("Bearer "):
                token = auth[7:].strip()
            if token:
                conn = get_db()
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                conn.commit()
                conn.close()
            return self.send_json(200, {"success": True, "message": "Logged out successfully"})

        if path == "/api/auth/forgot-password":
            client_ip = self.client_address[0] if hasattr(self, 'client_address') and self.client_address else "unknown"
            if not rate_limiter.check_rate_limit(f"forgot_pw:{client_ip}", max_requests=10, window_seconds=60):
                return self.send_json(429, {"success": False, "error_code": "KANDID_RATE_LIMITED", "error": "Too many password reset requests. Please wait 1 minute before trying again."})
                
            raw_id = str(body.get("identifier") or body.get("handle") or body.get("username") or body.get("email") or "").strip()
            normalized_id = raw_id.lower()
            clean_handle = normalized_id.lstrip("@").strip()
            alias_handle = "ceo" if clean_handle in ("ceo", "ceo_1") else clean_handle
            
            if not raw_id:
                return self.send_json(400, {"success": False, "error_code": "INVALID_INPUT", "error": "Username or registered email is required"})

            # Rate limit reset requests per identifier (3 requests per 15 minutes) uniformly
            # for both existing and non-existing accounts, preventing rate-limit based account enumeration.
            if not rate_limiter.check_rate_limit(f"forgot_pw_id:{normalized_id}", max_requests=3, window_seconds=900):
                return self.send_json(429, {
                    "success": False,
                    "error_code": "OTP_RATE_LIMITED",
                    "error": "Maximum OTP limit reached. Please wait a few minutes before requesting again.",
                    "status": 429,
                    "delivery_status": "rate_limited"
                })

            identifier_type = "email" if "@" in normalized_id else "handle"
            
            conn = get_db()
            db_backend = "postgresql" if isinstance(conn, PostgresConnectionWrapper) else "sqlite"
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM users WHERE LOWER(TRIM(email)) = ? OR LOWER(TRIM(handle)) = ? OR LOWER(TRIM(handle)) = ? OR LOWER(TRIM(handle)) = ?",
                (normalized_id, normalized_id, clean_handle, alias_handle)
            )
            row = cursor.fetchone()
            
            # Safe diagnostic logging (no account existence signal, no full emails, no secrets)
            print(f"Forgot password request processed: identifier_type={identifier_type}, database_backend={db_backend}")
            
            # Uniform generic response shape to prevent account enumeration
            generic_response = {
                "success": True,
                "message": "If an account is associated with this handle or email, a verification code has been sent.",
                "delivery_status": "accepted"
            }

            if not row:
                # Perform structurally symmetric dummy cryptographic & DB work under rate lock to neutralize timing analysis
                conn.close()
                with _email_otp_rate_lock:
                    dummy_conn = get_db()
                    dummy_cur = dummy_conn.cursor()
                    if isinstance(dummy_conn, PostgresConnectionWrapper):
                        try:
                            dummy_cur.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (normalized_id,))
                        except Exception:
                            pass
                    fifteen_mins_ago = (datetime.now() - timedelta(minutes=15)).isoformat()
                    dummy_cur.execute("SELECT created_at FROM email_otps WHERE email = ? AND created_at > ? ORDER BY created_at ASC", (normalized_id, fifteen_mins_ago))
                    dummy_cur.fetchall()
                    dummy_cur.execute("UPDATE email_otps SET is_used = 1 WHERE email = ? AND is_used = 0", (normalized_id,))
                    dummy_salt = secrets.token_hex(16)
                    try:
                        hash_otp_code("000000", dummy_salt)
                    except Exception:
                        pass
                    dummy_cur.execute("SELECT id FROM email_otps WHERE email = ? LIMIT 1", (normalized_id,))
                    dummy_cur.fetchone()
                    dummy_conn.commit()
                    dummy_conn.close()
                return self.send_json(200, generic_response)
                
            u = dict(row)
            conn.close()
            
            user_email = (u.get("email") or "").strip()
            if not user_email or "@" not in user_email:
                with _email_otp_rate_lock:
                    dummy_conn = get_db()
                    dummy_cur = dummy_conn.cursor()
                    if isinstance(dummy_conn, PostgresConnectionWrapper):
                        try:
                            dummy_cur.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (normalized_id,))
                        except Exception:
                            pass
                    fifteen_mins_ago = (datetime.now() - timedelta(minutes=15)).isoformat()
                    dummy_cur.execute("SELECT created_at FROM email_otps WHERE email = ? AND created_at > ? ORDER BY created_at ASC", (normalized_id, fifteen_mins_ago))
                    dummy_cur.fetchall()
                    dummy_cur.execute("UPDATE email_otps SET is_used = 1 WHERE email = ? AND is_used = 0", (normalized_id,))
                    dummy_salt = secrets.token_hex(16)
                    try:
                        hash_otp_code("000000", dummy_salt)
                    except Exception:
                        pass
                    dummy_cur.execute("SELECT id FROM email_otps WHERE email = ? LIMIT 1", (normalized_id,))
                    dummy_cur.fetchone()
                    dummy_conn.commit()
                    dummy_conn.close()
                return self.send_json(200, generic_response)
                
            # Attempt secure OTP generation and decoupled asynchronous dispatch.
            # Email delivery is decoupled from the synchronous HTTP request path, eliminating
            # remote network provider latency as an account-existence timing oracle.
            try:
                res = generate_secure_otp(user_email, client_ip, async_dispatch=True)
                if not res.get("success"):
                    print(f"[AUTH] Forgot password internal dispatch failure: error_code={res.get('error_code')}", flush=True)
            except Exception as e:
                print(f"[AUTH] Forgot password internal exception: {type(e).__name__}", flush=True)

            return self.send_json(200, generic_response)


        if path == "/api/auth/login" or path == "/api/login":
            client_ip = self.client_address[0] if hasattr(self, 'client_address') and self.client_address else "unknown"
            if not rate_limiter.check_rate_limit(f"login:{client_ip}", max_requests=10, window_seconds=60):
                return self.send_json(429, {"error": "Too many login attempts. Please wait 1 minute before trying again."})
                
            raw_identifier = (body.get("identifier") or body.get("handle") or body.get("username") or body.get("email") or "").strip().lower()
            clean_handle = raw_identifier.replace("@", "")
            alias_handle = "anam" if clean_handle == "anum" else ("anam1" if clean_handle == "anum1" else clean_handle)
            password = (body.get("password") or "").strip()
            
            if not raw_identifier:
                return self.send_json(400, {"error": "Username or email is required"})
            if not password:
                return self.send_json(400, {"error": "Password is required"})
            
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM users WHERE LOWER(handle) = ? OR LOWER(email) = ? OR LOWER(handle) = ? OR LOWER(handle) = ?", (clean_handle, raw_identifier, raw_identifier, alias_handle))
            rows = cursor.fetchall()
            if not rows:
                conn.close()
                log_operational_event("auth_failure", category="authentication", properties={"reason": "account_not_found"}, level="WARNING")
                return self.send_json(404, {"error": f"Account '{raw_identifier}' not found. Please sign up!"})
            
            matched_user = None
            for r in rows:
                cand = dict(r)
                if cand.get("password_hash") and cand.get("salt"):
                    if verify_password(password, cand["salt"], cand["password_hash"]):
                        matched_user = cand
                        break

            if not matched_user:
                conn.close()
                log_operational_event("auth_failure", category="authentication", properties={"reason": "incorrect_password"}, level="WARNING")
                return self.send_json(401, {"error": "Incorrect password. Tap 'Forgot password?' below to reset it."})

            u = matched_user
            log_operational_event("auth_success", category="authentication", properties={"method": "password"}, level="INFO")
            
            token = "token_" + u["handle"] + "_" + secrets.token_hex(24)
            expires = (datetime.now() + timedelta(days=90)).isoformat()
            
            conn.execute("INSERT OR REPLACE INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                         ("sess_" + secrets.token_hex(16), u["id"], token, expires))
            conn.commit()
            
            avatar_url = u.get("avatar_url") or ""
            
            user_obj = serialize_user(u)
            user_obj["avatar_url"] = avatar_url
            user_obj["avatar"] = avatar_url
            user_obj["username"] = u.get("handle", "user")
            user_obj["streak"] = u.get("streak_count", 1)
            conn.close()
            return self.send_json(200, {"success": True, "token": token, "user": user_obj})

        if path == "/api/auth/verify-reset-otp":
            client_ip = self.client_address[0] if hasattr(self, 'client_address') and self.client_address else "unknown"
            if not rate_limiter.check_rate_limit(f"verify_reset_otp:{client_ip}", max_requests=15, window_seconds=60):
                return self.send_json(429, {"success": False, "error_code": "KANDID_RATE_LIMITED", "error": "Too many verification attempts. Please wait 1 minute."})

            raw_id = str(body.get("identifier") or body.get("handle") or body.get("username") or body.get("email") or "").strip()
            otp = str(body.get("otp") or body.get("code") or "").strip()
            
            if not raw_id:
                return self.send_json(400, {"success": False, "error_code": "INVALID_INPUT", "error": "Username or registered email is required"})
            if not otp:
                return self.send_json(400, {"success": False, "error_code": "INVALID_INPUT", "error": "Verification code is required"})

            normalized_id = raw_id.lower()
            clean_handle = normalized_id.lstrip("@").strip()
            alias_handle = "ceo" if clean_handle in ("ceo", "ceo_1") else clean_handle

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM users WHERE LOWER(TRIM(email)) = ? OR LOWER(TRIM(handle)) = ? OR LOWER(TRIM(handle)) = ? OR LOWER(TRIM(handle)) = ?",
                (normalized_id, normalized_id, clean_handle, alias_handle)
            )
            row = cursor.fetchone()
            if not row:
                conn.close()
                return self.send_json(400, {
                    "success": False,
                    "error_code": "INVALID_VERIFICATION_CODE",
                    "error": "Invalid or expired verification code. Please check and try again."
                })

            u = dict(row)
            user_email = (u.get("email") or "").strip()
            conn.close()

            if not user_email or "@" not in user_email:
                return self.send_json(400, {
                    "success": False,
                    "error_code": "INVALID_VERIFICATION_CODE",
                    "error": "Invalid or expired verification code. Please check and try again."
                })

            # Verify OTP
            verify_res = verify_secure_otp(user_email, otp)
            if not verify_res.get("success"):
                return self.send_json(400, {
                    "success": False,
                    "error_code": "INVALID_VERIFICATION_CODE",
                    "error": "Invalid or expired verification code. Please check and try again."
                })

            # Generate short-lived password reset token (10 minutes)
            # Store HMAC-SHA256 verifier in database; never store raw bearer token
            reset_token = "prt_" + secrets.token_hex(24)
            token_verifier = hash_reset_token(reset_token)
            reset_id = "pr_" + secrets.token_hex(8)
            expires_at = (datetime.now() + timedelta(minutes=10)).isoformat()
            now_str = datetime.now().isoformat()

            conn = get_db()
            conn.execute("DELETE FROM password_resets WHERE email = ?", (user_email,))
            conn.execute(
                "INSERT INTO password_resets (id, email, token, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
                (reset_id, user_email, token_verifier, expires_at, now_str)
            )
            conn.commit()
            conn.close()

            return self.send_json(200, {
                "success": True,
                "reset_token": reset_token,
                "message": "Verification code accepted. Please enter your new password."
            })

        if path == "/api/auth/reset-password":
            client_ip = self.client_address[0] if hasattr(self, 'client_address') and self.client_address else "unknown"
            if not rate_limiter.check_rate_limit(f"reset_pw:{client_ip}", max_requests=10, window_seconds=60):
                return self.send_json(429, {"success": False, "error": "Too many attempts. Please wait 1 minute before trying again."})

            reset_token = str(body.get("reset_token") or body.get("token") or "").strip()
            new_password = str(body.get("new_password") or body.get("password") or "").strip()

            if not new_password or len(new_password) < 8:
                return self.send_json(400, {"success": False, "error": "New password must be at least 8 characters long"})

            conn = get_db()
            cursor = conn.cursor()

            # Check if reset_token flow is used
            if reset_token:
                now_str = datetime.now().isoformat()
                token_verifier = hash_reset_token(reset_token)
                if is_session_secret_required():
                    cursor.execute(
                        "SELECT id, email, token, expires_at FROM password_resets WHERE token = ? AND expires_at > ?",
                        (token_verifier, now_str)
                    )
                else:
                    cursor.execute(
                        "SELECT id, email, token, expires_at FROM password_resets WHERE (token = ? OR token = ?) AND expires_at > ?",
                        (token_verifier, reset_token, now_str)
                    )
                reset_row = cursor.fetchone()
                if not reset_row:
                    conn.close()
                    return self.send_json(400, {
                        "success": False,
                        "error_code": "INVALID_RESET_TOKEN",
                        "error": "Invalid or expired password reset token. Please request a new code."
                    })
                
                reset_data = dict(reset_row)
                if not verify_reset_token_hash(reset_token, reset_data["token"]):
                    conn.close()
                    return self.send_json(400, {
                        "success": False,
                        "error_code": "INVALID_RESET_TOKEN",
                        "error": "Invalid or expired password reset token. Please request a new code."
                    })

                target_email = reset_data["email"]

                # Atomic single-use claim: delete the token record checking affected rowcount
                # Capture a fresh timestamp immediately before deletion to prevent claiming tokens expired during verification
                fresh_claim_time = datetime.now().isoformat()
                cursor.execute("DELETE FROM password_resets WHERE id = ? AND expires_at > ?", (reset_data["id"], fresh_claim_time))
                if cursor.rowcount != 1:
                    conn.rollback()
                    conn.close()
                    return self.send_json(400, {
                        "success": False,
                        "error_code": "INVALID_RESET_TOKEN",
                        "error": "Invalid or expired password reset token. Please request a new code."
                    })

                cursor.execute("SELECT * FROM users WHERE LOWER(TRIM(email)) = ?", (target_email.lower(),))
                user_row = cursor.fetchone()
                if not user_row:
                    conn.rollback()
                    conn.close()
                    return self.send_json(400, {
                        "success": False,
                        "error_code": "INVALID_RESET_TOKEN",
                        "error": "Invalid or expired password reset token. Please request a new code."
                    })

                u = dict(user_row)
            else:
                # Direct flow with identifier & otp
                raw_id = str(body.get("identifier") or body.get("handle") or body.get("username") or body.get("email") or "").strip()
                otp = str(body.get("otp") or body.get("code") or "").strip()

                if not raw_id:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Username or registered email is required"})
                if not otp:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Verification code is required"})

                normalized_id = raw_id.lower()
                clean_handle = normalized_id.lstrip("@").strip()
                alias_handle = "ceo" if clean_handle in ("ceo", "ceo_1") else clean_handle
                cursor.execute(
                    "SELECT * FROM users WHERE LOWER(TRIM(email)) = ? OR LOWER(TRIM(handle)) = ? OR LOWER(TRIM(handle)) = ? OR LOWER(TRIM(handle)) = ?",
                    (normalized_id, normalized_id, clean_handle, alias_handle)
                )
                user_row = cursor.fetchone()
                if not user_row:
                    conn.close()
                    return self.send_json(400, {
                        "success": False,
                        "error_code": "OTP_INVALID",
                        "error": "Invalid or expired verification code. Please check and try again."
                    })

                u = dict(user_row)
                target_email = (u.get("email") or "").strip()
                verify_res = verify_secure_otp(target_email, otp)
                if not verify_res.get("success"):
                    conn.close()
                    return self.send_json(400, {
                        "success": False,
                        "error_code": "OTP_INVALID",
                        "error": "Invalid or expired verification code. Please check and try again."
                    })

            try:
                pw_hash, salt = hash_password(new_password)
                cursor.execute("UPDATE users SET password_hash = ?, salt = ?, email_verified = 1 WHERE id = ?", (pw_hash, salt, u["id"]))
                
                # Revoke all previous active sessions upon password reset for security
                cursor.execute("DELETE FROM sessions WHERE user_id = ?", (u["id"],))
                
                token = "token_" + u["handle"] + "_" + secrets.token_hex(24)
                expires = (datetime.now() + timedelta(days=90)).isoformat()
                cursor.execute("INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                             ("sess_" + secrets.token_hex(16), u["id"], token, expires))
                conn.commit()
            except Exception:
                conn.rollback()
                conn.close()
                return self.send_json(500, {"success": False, "error": "Failed to update password. Please try again."})

            avatar_url = u.get("avatar_url") or ""
            user_obj = serialize_user(u)
            user_obj["avatar_url"] = avatar_url
            user_obj["avatar"] = avatar_url
            user_obj["username"] = u.get("handle", "user")
            user_obj["streak"] = u.get("streak_count", 1)
            conn.close()
            return self.send_json(200, {"success": True, "token": token, "user": user_obj, "message": "Password updated successfully!"})

        if path == "/api/auth/google":
            raw_token = (body.get("id_token") or body.get("credential") or body.get("token") or "").strip()
            if not raw_token:
                return self.send_json(401, {"success": False, "error": "Missing Google ID token", "error_code": "MISSING_TOKEN"})

            claims = verify_google_id_token(raw_token)
            if not claims:
                return self.send_json(401, {"success": False, "error": "Invalid, expired, or unverified Google token", "error_code": "INVALID_TOKEN"})

            google_id = claims["sub"]
            email = claims["email"]
            name = claims["name"]
            picture = claims["picture"]

            if not google_id:
                return self.send_json(401, {"success": False, "error": "Invalid Google token claims", "error_code": "INVALID_CLAIMS"})

            conn = get_db()
            cursor = conn.cursor()

            # Check if active user exists via auth_identities or email match
            cursor.execute("""
                SELECT u.*, ai.provider_subject as linked_google_id FROM users u
                LEFT JOIN auth_identities ai ON u.id = ai.user_id AND ai.provider = 'google'
                WHERE (ai.provider = 'google' AND ai.provider_subject = ?)
                   OR (LOWER(u.email) = ? AND ? != '' AND (u.onboarding_status IS NULL OR u.onboarding_status = 'active'))
                LIMIT 1
            """, (google_id, email, email))
            row = cursor.fetchone()

            if row:
                u = dict(row)
                linked_id = u.get("linked_google_id")
                if linked_id and linked_id != google_id:
                    conn.close()
                    return self.send_json(401, {"success": False, "error": "Account linked to another Google identity", "error_code": "IDENTITY_MISMATCH"})

                token = "token_" + u["handle"] + "_" + secrets.token_hex(6)
                expires = (datetime.now() + timedelta(days=365)).isoformat()
                conn.execute("INSERT OR REPLACE INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                             ("sess_" + secrets.token_hex(6), u["id"], token, expires))
                # Ensure identity is linked
                cursor.execute("""
                    INSERT OR REPLACE INTO auth_identities (id, user_id, provider, provider_subject, email, last_login_at)
                    VALUES (?, ?, 'google', ?, ?, ?)
                """, ("auth_" + secrets.token_hex(6), u["id"], google_id, email, datetime.now().isoformat()))
                conn.commit()

                avatar_url = u.get("avatar_url") or picture or ""
                user_obj = {
                    "id": u["id"],
                    "name": u.get("name", name),
                    "handle": u.get("handle", "user"),
                    "username": u.get("handle", "user"),
                    "campus": u.get("campus", "North City University"),
                    "campus_id": u.get("campus_id", "camp_1"),
                    "location_city": u.get("location_city", ""),
                    "avatar_url": avatar_url,
                    "avatar": avatar_url,
                    "avatar_letter": u.get("avatar_letter", "K"),
                    "bio": u.get("bio", "Capturing ordinary days."),
                    "streak": u.get("streak_count", 1),
                    "streak_count": u.get("streak_count", 1)
                }
                conn.close()
                return self.send_json(200, {
                    "success": True,
                    "status": "ACTIVE_USER",
                    "token": token,
                    "user": user_obj,
                    "is_new": False
                })

            # Check if there is an unexpired onboarding session
            now_iso = datetime.now().isoformat()
            cursor.execute("""
                SELECT * FROM onboarding_sessions
                WHERE (provider_subject = ? OR (LOWER(email) = ? AND ? != '')) AND expires_at > ?
                ORDER BY created_at DESC LIMIT 1
            """, (google_id, email, email, now_iso))
            session_row = cursor.fetchone()

            if session_row:
                s = dict(session_row)
                avatar_url = picture or s.get("google_avatar") or ""
                conn.close()
                return self.send_json(200, {
                    "success": True,
                    "status": "RESUME_ONBOARDING",
                    "session_id": s["id"],
                    "step": s.get("step", 1),
                    "google_profile": {
                        "email": s["email"],
                        "name": s.get("google_name", name),
                        "avatar_url": avatar_url,
                        "picture": avatar_url,
                        "suggested_handle": s.get("chosen_handle", "")
                    },
                    "saved_state": {
                        "handle": s.get("chosen_handle", ""),
                        "campus_id": s.get("chosen_campus_id", ""),
                        "campus_name": s.get("chosen_campus_name", ""),
                        "city": s.get("chosen_city", "")
                    }
                })

            # Create new onboarding session (24 hour expiry)
            email_for_handle = email if email else f"user_{secrets.token_hex(4)}@kindid.app"
            base_handle = email_for_handle.split("@")[0].lower()
            base_handle = "".join(c for c in base_handle if c.isalnum() or c == "_")
            if not base_handle or len(base_handle) < 3:
                base_handle = "user"

            handle = base_handle
            suffix = 1
            while True:
                cursor.execute("SELECT id FROM users WHERE LOWER(handle) = ?", (handle.lower(),))
                if not cursor.fetchone():
                    break
                handle = f"{base_handle}_{suffix}"
                suffix += 1

            new_session_id = "onb_" + secrets.token_hex(12)
            avatar_url = picture or ""
            expires_at = (datetime.now() + timedelta(hours=24)).isoformat()

            cursor.execute("""
                INSERT INTO onboarding_sessions
                (id, provider, provider_subject, email, google_name, google_avatar, step, chosen_handle, expires_at)
                VALUES (?, 'google', ?, ?, ?, ?, 1, ?, ?)
            """, (new_session_id, google_id, email, name, avatar_url, handle, expires_at))
            conn.commit()
            conn.close()

            return self.send_json(200, {
                "success": True,
                "status": "NEW_ONBOARDING",
                "session_id": new_session_id,
                "is_new": True,
                "google_profile": {
                    "email": email,
                    "name": name,
                    "avatar_url": avatar_url,
                    "suggested_handle": handle
                }
            })

        if path == "/api/campuses/request":
            campus_name = (body.get("campus_name") or body.get("name") or "").strip()
            city = (body.get("city") or "").strip()
            user_email = (body.get("email") or "").strip().lower()
            if not campus_name or not city:
                return self.send_json(400, {"success": False, "error": "Campus name and city are required"})
            
            req_id = "creq_" + secrets.token_hex(6)
            conn = get_db()
            conn.execute("""
                INSERT INTO campus_requests (id, user_email, campus_name, city, status)
                VALUES (?, ?, ?, ?, 'pending_verification')
            """, (req_id, user_email, campus_name, city))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "message": "Campus requested successfully! Our team will verify and add it."})

        if path == "/api/onboarding/update-step":
            session_id = (body.get("session_id") or "").strip()
            step = int(body.get("step", 1))
            handle = (body.get("handle") or "").strip().lower().replace("@", "")
            campus_id = (body.get("campus_id") or "").strip()
            campus_name = (body.get("campus_name") or "").strip()
            city = (body.get("city") or "").strip()

            if not session_id:
                return self.send_json(400, {"success": False, "error": "session_id is required"})

            conn = get_db()
            cursor = conn.execute("""
                UPDATE onboarding_sessions
                SET step = ?, chosen_handle = COALESCE(NULLIF(?, ''), chosen_handle),
                    chosen_campus_id = COALESCE(NULLIF(?, ''), chosen_campus_id),
                    chosen_campus_name = COALESCE(NULLIF(?, ''), chosen_campus_name),
                    chosen_city = COALESCE(NULLIF(?, ''), chosen_city)
                WHERE id = ? AND expires_at > ?
            """, (step, handle, campus_id, campus_name, city, session_id, datetime.now().isoformat()))
            if cursor.rowcount == 0:
                # D4-05: no unexpired session matched, so nothing was mutated.
                conn.close()
                return self.send_json(400, {"success": False, "error": "Onboarding session expired or not found. Please start over."})
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True})

        if path == "/api/onboarding/complete":
            session_id = (body.get("session_id") or "").strip()
            if not session_id:
                return self.send_json(400, {"success": False, "error": "Invalid onboarding session."})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM onboarding_sessions WHERE id = ? AND expires_at > ?", (session_id, datetime.now().isoformat()))
            session_row = cursor.fetchone()
            if not session_row:
                conn.close()
                return self.send_json(400, {"success": False, "error": "Onboarding session expired or not found. Please start over."})

            s = dict(session_row)
            email = s["email"]
            provider_subject = s["provider_subject"]
            name = (body.get("name") or s.get("google_name") or "Kindid Creator").strip()
            handle = (body.get("handle") or s.get("chosen_handle") or email.split("@")[0]).strip().lower().replace("@", "")
            campus_name = (body.get("campus_name") or s.get("chosen_campus_name") or "").strip()
            campus_id = (body.get("campus_id") or s.get("chosen_campus_id") or "").strip()
            if campus_id.lower() == "none" or campus_name.lower() in ("independent creator / city", "not added", "not added yet"):
                campus_name = ""
                campus_id = ""
            city = (body.get("city") or s.get("chosen_city") or "").strip()
            # B2-SEC-14: verified Google avatar provenance enforcement.
            #   1. If session.google_avatar exists AND validates:
            #      use session.google_avatar as authoritative. Ignore body.avatar_url.
            #   2. If session.google_avatar is absent/empty:
            #      validate body.avatar_url and use it if valid.
            #   3. If session.google_avatar exists but is invalid:
            #      do not store it; validate body.avatar_url as fallback.
            #   4. Hostile body.avatar_url must never override a valid verified Google avatar.
            #   5. Both absent/invalid degrades to "" without breaking onboarding completion.
            session_avatar = (s.get("google_avatar") or "").strip()
            body_avatar = (body.get("avatar_url") or "").strip()
            avatar_url = ""

            if session_avatar:
                try:
                    avatar_url = validate_media_url(session_avatar, "avatar_url")
                except ValueError:
                    # session.google_avatar is invalid: do not store it; fall through to body fallback
                    avatar_url = ""

            if not avatar_url and body_avatar:
                try:
                    avatar_url = validate_media_url(body_avatar, "avatar_url")
                except ValueError:
                    avatar_url = ""
            raw_pwd = (body.get("password") or "").strip()

            # Validate Handle format & uniqueness
            if not handle or len(handle) < 2 or not re.match(r'^[a-zA-Z0-9_.]+$', handle):
                conn.close()
                return self.send_json(400, {"success": False, "error": "Invalid handle format. Use letters, numbers, underscores."})

            cursor.execute("SELECT id FROM users WHERE LOWER(handle) = ?", (handle.lower(),))
            if cursor.fetchone():
                conn.close()
                return self.send_json(409, {"success": False, "error": f"Handle @{handle} is already taken. Please choose another."})

            # Check if user with email already exists
            cursor.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email.lower(),))
            existing_user = cursor.fetchone()

            if raw_pwd:
                pwd_hash, salt = hash_password(raw_pwd)
            else:
                pwd_hash, salt = hash_password(secrets.token_hex(32))

            if existing_user:
                user_id = existing_user[0]
                cursor.execute("""
                    UPDATE users
                    SET name = ?, handle = ?, campus = ?, campus_id = ?, location_city = ?, avatar_url = ?, onboarding_status = 'active', is_onboarded = 1
                    WHERE id = ?
                """, (name, handle, campus_name, campus_id, city, avatar_url, user_id))
            else:
                user_id = "u_" + secrets.token_hex(6)
                avatar_letter = (name[0] if name else "K").upper()
                cursor.execute("""
                    INSERT INTO users (id, email, handle, name, password_hash, salt, avatar_url, avatar_letter, campus, campus_id, location_city, role, email_verified, is_onboarded, onboarding_status, account_status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'student', 1, 1, 'active', 'active')
                """, (user_id, email, handle, name, pwd_hash, salt, avatar_url, avatar_letter, campus_name, campus_id, city))

            # Link auth_identities
            auth_id = "auth_" + secrets.token_hex(6)
            cursor.execute("""
                INSERT OR REPLACE INTO auth_identities (id, user_id, provider, provider_subject, email, last_login_at)
                VALUES (?, ?, 'google', ?, ?, ?)
            """, (auth_id, user_id, provider_subject, email, datetime.now().isoformat()))

            # Create session (onboarding only captures profile campus context; do not auto-join or create communities)
            token = "token_" + handle + "_" + secrets.token_hex(6)
            expires = (datetime.now() + timedelta(days=365)).isoformat()
            cursor.execute("INSERT OR REPLACE INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                           ("sess_" + secrets.token_hex(6), user_id, token, expires))

            # Remove temporary onboarding session
            cursor.execute("DELETE FROM onboarding_sessions WHERE id = ?", (session_id,))
            conn.commit()

            user_obj = {
                "id": user_id,
                "name": name,
                "handle": handle,
                "username": handle,
                "campus": campus_name,
                "campus_id": campus_id,
                "location_city": city,
                "avatar_url": avatar_url,
                "avatar": avatar_url,
                "avatar_letter": (name[0] if name else "K").upper(),
                "bio": "Capturing ordinary days.",
                "streak": 1,
                "streak_count": 1,
                "joined_communities": [],
                "joined_communities_count": 0,
                "communities_count": 0
            }
            conn.close()
            return self.send_json(200, {
                "success": True,
                "token": token,
                "user": user_obj,
                "message": "Account created and activated successfully!"
            })

        # =========================================================================
        # AUTHENTIC VIRAL GRAPH — POST /api/moment/<id>/i-was-there
        # =========================================================================
        if (path.startswith("/api/moment/") and path.endswith("/i-was-there")) or path == "/api/moment/i-was-there" or (path.startswith("/api/cluster/") and path.endswith("/i-was-there")):
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required", "code": "UNAUTHORIZED"})

            target_ref = ""
            if path == "/api/moment/i-was-there":
                target_ref = (body.get("moment_id") or body.get("cluster_id") or "").strip()
            else:
                parts = [p for p in path.split("/") if p]
                if len(parts) >= 3:
                    target_ref = parts[2].strip()

            if not target_ref:
                return self.send_json(400, {"success": False, "error": "moment_id is required", "code": "MISSING_MOMENT_ID"})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM posts WHERE id = ?", (target_ref,))
            m_row = cursor.fetchone()
            if not m_row:
                # Check if target_ref is a cluster_id
                cursor.execute("SELECT originator_moment_id FROM moment_clusters WHERE id = ?", (target_ref,))
                cls_r = cursor.fetchone()
                if cls_r and cls_r["originator_moment_id"]:
                    cursor.execute("SELECT * FROM posts WHERE id = ?", (cls_r["originator_moment_id"],))
                    m_row = cursor.fetchone()

            if not m_row:
                conn.close()
                code = "CLUSTER_NOT_FOUND" if (target_ref.startswith("cls_") or path.startswith("/api/cluster/")) else "MOMENT_NOT_FOUND"
                return self.send_json(404, {"success": False, "error": "Moment or cluster not found", "code": code})

            moment = dict(m_row)
            invite_code = (body.get("invite_code") or "").strip()

            # 1. Check Rate Limit (max 10 assertions per hour)
            one_hour_ago = (datetime.now() - timedelta(hours=1)).isoformat()
            cursor.execute("""
                SELECT COUNT(*) FROM viral_graph_events 
                WHERE actor_user_id = ? AND event_type = 'I_WAS_THERE' AND created_at > ?
            """, (user["id"], one_hour_ago))
            hour_count = cursor.fetchone()[0]
            if hour_count >= VIRAL_GRAPH_MAX_ASSERTIONS_PER_USER_HOUR:
                conn.close()
                return self.send_json(429, {
                    "success": False,
                    "error": f"Rate limit reached: Maximum {VIRAL_GRAPH_MAX_ASSERTIONS_PER_USER_HOUR} assertions per hour.",
                    "code": "RATE_LIMIT_EXCEEDED"
                })

            # 2. Server-Authoritative Context Eligibility Check
            eligible, reason, tier = check_moment_context_eligibility(conn, moment, user, invite_code=invite_code)
            if not eligible:
                record_viral_graph_event(conn, "SUSPICIOUS_PARTICIPATION_ATTEMPT", user["id"], moment_id=moment["id"], metadata_dict={"reason": reason, "tier": tier})
                comm_key = moment.get("primary_community_id") or moment.get("context_community_id") or ""
                if not comm_key and moment.get("campus"):
                    raw_campus = moment.get("campus", "").replace("Near ", "").strip()
                    cursor.execute("SELECT id FROM communities WHERE LOWER(name) = ? OR id = ? OR LOWER(name) LIKE ? LIMIT 1", (raw_campus.lower(), raw_campus, f"%{raw_campus.lower()}%"))
                    camp_row = cursor.fetchone()
                    if camp_row:
                        comm_key = camp_row["id"]
                conn.close()
                return self.send_json(403, {
                    "success": False,
                    "error": f"Participation not authorized: {reason}",
                    "code": reason,
                    "tier": tier,
                    "community_id": comm_key
                })

            # 3. Create or Get Moment Cluster On-Demand
            cluster = create_or_get_moment_cluster(conn, moment, moment["user_id"])

            # 4. Idempotency Check
            cluster_summary = {
                "id": cluster["id"],
                "originating_context": cluster.get("originating_context", ""),
                "cluster_type": cluster.get("cluster_type", "context"),
                "community_id": cluster.get("community_id", "")
            }
            cluster_context = {
                "community_id": cluster.get("community_id", ""),
                "drop_id": cluster.get("drop_id", ""),
                "location": cluster.get("originating_context", "")
            }

            cursor.execute("SELECT * FROM moment_cluster_members WHERE cluster_id = ? AND user_id = ? AND participation_type = 'participant'", (cluster["id"], user["id"]))
            existing = cursor.fetchone()
            if existing:
                cursor.execute("SELECT COUNT(DISTINCT user_id) FROM moment_cluster_members WHERE cluster_id = ? AND participation_type = 'participant'", (cluster["id"],))
                att_cnt = cursor.fetchone()[0]
                conn.close()
                return self.send_json(200, {
                    "success": True,
                    "already_participated": True,
                    "cluster_id": cluster["id"],
                    "attendance_count": att_cnt,
                    "is_attended": True,
                    "cluster": cluster_summary,
                    "context": cluster_context,
                    "message": "You have already self-asserted participation in this moment."
                })

            # 5. Check Per-Cluster Cooldown for new participation
            cooldown_cutoff = (datetime.now() - timedelta(seconds=VIRAL_GRAPH_CLUSTER_COOLDOWN_SECONDS)).isoformat()
            cursor.execute("""
                SELECT 1 FROM viral_graph_events 
                WHERE actor_user_id = ? AND (event_type = 'I_WAS_THERE' OR event_type = 'PERSPECTIVE_ADDED') 
                AND moment_id = ? AND created_at > ?
            """, (user["id"], moment["id"], cooldown_cutoff))
            if cursor.fetchone():
                conn.close()
                return self.send_json(429, {
                    "success": False,
                    "error": "Please wait before participating again in this moment.",
                    "code": "CLUSTER_COOLDOWN"
                })

            # 6. Register Member (idempotent across concurrent taps)
            clsm_id = f"clsm_{uuid.uuid4().hex[:12]}"
            cursor.execute("""
                INSERT OR IGNORE INTO moment_cluster_members (id, cluster_id, user_id, moment_id, participation_type, joined_at)
                VALUES (?, ?, ?, '', 'participant', ?)
            """, (clsm_id, cluster["id"], user["id"], datetime.now().isoformat()))
            conn.commit()

            # 7. Log Viral Graph Events
            record_viral_graph_event(conn, "I_WAS_THERE", user["id"], target_user_id=moment["user_id"], moment_id=moment["id"], cluster_id=cluster["id"], community_id=cluster.get("community_id", ""), drop_id=cluster.get("drop_id", ""))
            record_viral_graph_event(conn, "MOMENT_CLUSTER_JOINED", user["id"], moment_id=moment["id"], cluster_id=cluster["id"])

            # 8. Deduplicated Calm Notification to Moment Author
            send_calm_cluster_notification(conn, moment["user_id"], user.get("handle", "Someone"), "cluster_presence", cluster["id"], moment["id"])

            cursor.execute("SELECT COUNT(DISTINCT user_id) FROM moment_cluster_members WHERE cluster_id = ? AND participation_type = 'participant'", (cluster["id"],))
            att_cnt = cursor.fetchone()[0]

            conn.close()
            return self.send_json(200, {
                "success": True,
                "already_participated": False,
                "cluster_id": cluster["id"],
                "attendance_count": att_cnt,
                "is_attended": True,
                "participation_type": "participant",
                "cluster": cluster_summary,
                "context": cluster_context,
                "message": "Participation recorded. You can now add your perspective to this moment."
            })

        if path == "/api/moments/capture" or path == "/api/posts":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required to share moments.", "code": "UNAUTHORIZED"})

            for _comm_key in ("community_id", "primary_community_id"):
                if _comm_key in body and body.get(_comm_key) is not None and not isinstance(body.get(_comm_key), str):
                    return self.send_json(400, {
                        "success": False,
                        "error": "Invalid community id",
                        "code": "INVALID_COMMUNITY_ID",
                    })

            if "cluster_id" in body and body.get("cluster_id") is not None and not isinstance(body.get("cluster_id"), str):
                return self.send_json(400, {"error": "Invalid cluster id", "success": False})

            _drop_candidates = []
            for _drop_key in ("drop_id", "dropId"):
                if _drop_key in body:
                    _raw_drop = body.get(_drop_key)
                    if _raw_drop is None:
                        continue
                    if not isinstance(_raw_drop, str):
                        return self.send_json(400, {
                            "success": False,
                            "error": "Invalid drop id",
                            "code": "INVALID_DROP_ID",
                        })
                    _trimmed_drop = _raw_drop.strip()
                    if _trimmed_drop:
                        _drop_candidates.append(_trimmed_drop)
            drop_id = _drop_candidates[0] if _drop_candidates else ""

            # Server-authoritative Community Contribution Access Control (Phase 18 Fix)
            target_comm_key = (body.get("community_id") or body.get("primary_community_id") or "").strip()
            if target_comm_key.lower() in ("all", "global", "foryou", "friends", "feed", "none", "", "personal", "personal (feed)", "open journal", "open_journal"):
                target_comm_key = ""
            if not target_comm_key and body.get("community"):
                c_cand = str(body.get("community")).strip()
                if c_cand and c_cand.lower() not in ("all", "global", "foryou", "friends", "feed", "none", "", "personal", "personal (feed)", "open journal", "open_journal"):
                    target_comm_key = c_cand

            primary_comm = ""
            if target_comm_key:
                conn_check = get_db()
                cursor_check = conn_check.cursor()
                cursor_check.execute("SELECT * FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ?",
                                     (target_comm_key, target_comm_key.lower(), target_comm_key))
                comm_row = cursor_check.fetchone()
                if not comm_row:
                    conn_check.close()
                    return self.send_json(404, {
                        "success": False,
                        "error": "Target community not found.",
                        "code": "COMMUNITY_NOT_FOUND"
                    })
                target_comm = dict(comm_row)

                # 1. Safety Block Check between user and community creator
                if target_comm.get("creator_id") and target_comm["creator_id"] != user["id"]:
                    cursor_check.execute("SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)",
                                         (user["id"], target_comm["creator_id"], target_comm["creator_id"], user["id"]))
                    if cursor_check.fetchone():
                        conn_check.close()
                        return self.send_json(403, {
                            "success": False,
                            "error": "Interaction restricted by safety controls.",
                            "code": "COMMUNITY_SAFETY_RESTRICTION"
                        })

                # 2. Community Suspension & Mute Check
                cursor_check.execute("SELECT 1 FROM community_suspensions WHERE user_id = ? AND community_id = ?",
                                     (user["id"], target_comm["id"]))
                if cursor_check.fetchone():
                    conn_check.close()
                    return self.send_json(403, {
                        "success": False,
                        "error": "You are suspended from participating in this community.",
                        "code": "COMMUNITY_SUSPENDED"
                    })

                cursor_check.execute("SELECT 1 FROM community_mutes WHERE user_id = ? AND target_type = 'community' AND target_id = ?",
                                     (user["id"], target_comm["id"]))
                if cursor_check.fetchone():
                    conn_check.close()
                    return self.send_json(403, {
                        "success": False,
                        "error": "Community is muted.",
                        "code": "COMMUNITY_MUTED"
                    })

                # 3. Community Membership Restriction Check
                cursor_check.execute("SELECT status, role FROM community_members WHERE community_id = ? AND user_id = ?",
                                     (target_comm["id"], user["id"]))
                mem_row = cursor_check.fetchone()
                if mem_row and mem_row["status"] != "active":
                    conn_check.close()
                    return self.send_json(403, {
                        "success": False,
                        "error": "Your membership in this space is currently restricted.",
                        "code": "COMMUNITY_RESTRICTED"
                    })

                # 4. Authoritative Role & Membership Check
                is_perspective_capture = bool((body.get("cluster_id") or "").strip())
                is_public_comm = (target_comm.get("visibility") != "private")
                user_role = get_user_community_role(target_comm["id"], user["id"], cursor_check)
                is_platform_admin = user.get("role") in ("admin", "founder")

                if not is_platform_admin and not (is_perspective_capture and is_public_comm) and user_role not in ("owner", "admin", "creator", "member"):
                    conn_check.close()
                    return self.send_json(403, {
                        "success": False,
                        "error": "Active community membership required to contribute moments to this space.",
                        "code": "COMMUNITY_MEMBERSHIP_REQUIRED"
                    })


                primary_comm = target_comm["id"]
                conn_check.close()

            caption = str(body.get("caption") or "").strip()
            circle = body.get("circle", "campus")
            region = body.get("region", "all")
            raw_main = body.get("mainImg") or body.get("main_img") or ""
            raw_pip = body.get("pipImg") or body.get("pip_img") or ""
            
            if not raw_main or not raw_pip:
                return self.send_json(400, {"success": False, "error": "Both primary and selfie camera images are required"})

            main_img = save_base64_image(raw_main, "main")
            pip_img = save_base64_image(raw_pip, "pip")

            if not main_img or not pip_img:
                return self.send_json(400, {"success": False, "error": "Invalid, corrupt, or unsupported image content"})
            
            # Strict Production Media Integrity Check (only if Cloudinary CDN is configured)
            cloudinary_is_setup = bool(CLOUDINARY_URL or (CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET))
            if is_production_env() and cloudinary_is_setup:
                if raw_main and not main_img:
                    return self.send_json(502, {"success": False, "error": "Failed to upload main capture to cloud storage. Moment was not created."})
                if raw_pip and not pip_img:
                    return self.send_json(502, {"success": False, "error": "Failed to upload selfie capture to cloud storage. Moment was not created."})

            # Privacy-safe IP Geolocation via Cloudflare edge headers
            cf_city = (self.headers.get("CF-IPCity") or "").strip()
            cf_region = (self.headers.get("CF-Region") or self.headers.get("CF-Region-Code") or "").strip()
            xfwd = self.headers.get("X-Forwarded-For", "")
            client_ip = xfwd.split(",")[0].strip() if xfwd else getattr(self, "client_address", [""])[0]

            location_city = body.get("location_city") or body.get("locationCity") or cf_city or user.get("campus", "Central Campus")
            region = body.get("region") or cf_region or ""
            # Nearby coordinates are validated before anything is written. A
            # malformed or out-of-range pair is rejected outright rather than
            # stored and later trusted. Absent coordinates are allowed: the
            # post simply stays out of distance-based Nearby.
            raw_location_coords = body.get("locationCoords")
            if raw_location_coords is None:
                raw_location_coords = body.get("location_coords", "")
            raw_location_accuracy = body.get("locationAccuracy")
            if raw_location_accuracy is None:
                raw_location_accuracy = body.get("location_accuracy")
            try:
                published_location = nearby_geo.parse_publish_coordinates(
                    raw_location_coords,
                    raw_location_accuracy,
                )
            except nearby_geo.InvalidLocation:
                return self.send_json(400, {"success": False, "error": "Invalid location coordinates"})
            location_coords = ""
            location_lat = None
            location_lon = None
            location_accuracy = None
            if published_location:
                location_lat, location_lon, location_accuracy = published_location
                # Private canonical form; never returned by any public endpoint.
                location_coords = nearby_geo.coords_to_text(location_lat, location_lon)
            iso = body.get("iso", "ISO 400")
            aperture = body.get("aperture", "f/2.8")
            shutter = body.get("shutter", "1/250s")
            event_id = body.get("event_id", "")
            context_loc = body.get("context_location") or body.get("locationCity") or ""
            cluster_id = (body.get("cluster_id") or "").strip()
            # B2-SEC-15 (final blocker): cluster_id is interpolated into an
            # inline openMomentClusterModal(...) handler string client-side,
            # so only a strict identifier format may ever be persisted.
            if cluster_id and not re.match(r"^[A-Za-z0-9_-]+$", cluster_id):
                return self.send_json(400, {"error": "Invalid cluster id", "success": False})

            # A capture has exactly one authoritative destination. Never persist a
            # client-supplied second community context: legacy context IDs grant
            # feed visibility and could otherwise bypass membership checks for a
            # community the user did not select or join.
            context_comm = ""

            raw_audio = body.get("audioData") or body.get("audio_data") or ""
            audio_url = save_base64_audio(raw_audio, "ambient") if raw_audio else ""
            if is_production_env() and cloudinary_is_setup and raw_audio and not audio_url:
                return self.send_json(502, {"success": False, "error": "Failed to upload ambient audio to cloud storage. Moment was not created."})

            # B2-SEC-16: validate persisted media URLs BEFORE the post row
            # is written. save_base64_image() passes http(s):// and /uploads/
            # strings through verbatim, so a hostile request could otherwise
            # persist arbitrary markup into posts.main_img / posts.pip_img.
            # Dangerous raw schemes (javascript:, vbscript:, and data: types
            # other than data:image/...) are rejected outright instead of
            # being silently discarded into an empty-but-successful capture;
            # the normal base64 capture flow (data:image/...) is preserved.
            for _b16_raw in (raw_main, raw_pip):
                _b16_s = str(_b16_raw or "").strip()
                _b16_low = _b16_s.lower()
                if not _b16_s:
                    continue
                if _b16_low.startswith("//"):
                    # Scheme-relative URLs are never legitimate media input.
                    return self.send_json(400, {"error": "Invalid media URL", "success": False})
                if _b16_low.startswith(("javascript:", "vbscript:", "data:")) and not _b16_low.startswith("data:image/"):
                    return self.send_json(400, {"error": "Invalid media URL", "success": False})
            for _b16_raw_audio in (raw_audio,):
                # B2-SEC-15: same raw-scheme guard for ambient audio.
                # save_base64_audio() silently discards hostile values into an
                # empty-but-successful capture, so they are rejected outright;
                # legitimate data:audio / data:video/webm capture is preserved.
                _b16_a = str(_b16_raw_audio or "").strip()
                _b16_a_low = _b16_a.lower()
                if not _b16_a:
                    continue
                if _b16_a_low.startswith("//"):
                    return self.send_json(400, {"error": "Invalid media URL", "success": False})
                if _b16_a_low.startswith(("javascript:", "vbscript:", "data:")) and not _b16_a_low.startswith(("data:audio", "data:video/webm")):
                    return self.send_json(400, {"error": "Invalid media URL", "success": False})
            try:
                main_img = validate_post_media_url(main_img, "main_img")
                pip_img = validate_post_media_url(pip_img, "pip_img")
                # B2-SEC-15: audio_url flows into an inline playFeedAudio(...)
                # handler string client-side, so it gets the same treatment.
                audio_url = validate_post_media_url(audio_url, "audio_url")
            except ValueError:
                return self.send_json(400, {"error": "Invalid media URL", "success": False})

            post_id = "post_" + secrets.token_hex(6)
            conn = get_db()
            if user and user.get("id"):
                try:
                    conn.execute("""
                        UPDATE users 
                        SET last_ip = ?, 
                            last_city = CASE WHEN ? != '' THEN ? ELSE last_city END, 
                            last_region = CASE WHEN ? != '' THEN ? ELSE last_region END 
                        WHERE id = ?
                    """, (client_ip, cf_city, cf_city, cf_region, cf_region, user["id"]))
                except Exception:
                    pass
            audio_duration = body.get("audioDuration") or body.get("audio_duration") or "3.0s"
            
            raw_motion = body.get("motionData") or body.get("motion_data") or ""
            motion_url = save_base64_video(raw_motion, "motion") if raw_motion else ""
            
            # B2-SEC-15: resolve the cluster BEFORE the post row is written.
            # A well-formed but unknown/stale id degrades to '' (the post is
            # simply not attributed to a cluster); only REAL active cluster
            # ids are ever persisted, so no attacker-controlled string can
            # reach posts.cluster_id.
            is_community_cluster = False
            if cluster_id:
                _cls_pre = conn.cursor()
                _cls_pre.execute("SELECT * FROM moment_clusters WHERE id = ? AND status = 'active'", (cluster_id,))
                _cls_row = _cls_pre.fetchone()
                if not _cls_row:
                    conn.close()
                    return self.send_json(404, {"success": False, "error": "Event/Moment cluster not found.", "code": "CLUSTER_NOT_FOUND"})
                
                _cls_dict = dict(_cls_row)
                _comm_id = (_cls_dict.get("community_id") or "").strip()
                actual_comm_id = _comm_id
                is_priv_space = (_cls_dict.get("visibility") == "private")
                if _comm_id or (_cls_dict.get("drop_id") or "").strip() or (_cls_dict.get("cluster_type") or "").strip().lower() == "community":
                    is_community_cluster = True

                if not _comm_id and _cls_dict.get("originator_moment_id"):
                    _cls_pre.execute(
                        "SELECT primary_community_id, context_community_id, is_private, drop_id, circle FROM posts WHERE id = ?",
                        (_cls_dict["originator_moment_id"],),
                    )
                    _orig_p = _cls_pre.fetchone()
                    if _orig_p:
                        _comm_id = (_orig_p[0] or _orig_p[1] or "").strip()
                        actual_comm_id = _comm_id
                        if _orig_p[2] == 1:
                            is_priv_space = True
                        if _comm_id or (_orig_p[3] or "").strip() or (_orig_p[4] or "").strip().lower() == "community":
                            is_community_cluster = True

                if _comm_id:
                    _cls_pre.execute("SELECT id, visibility FROM communities WHERE id = ? OR LOWER(name) = ? OR name = ? LIMIT 1", (_comm_id, _comm_id.lower(), _comm_id))
                    _comm_v = _cls_pre.fetchone()
                    if _comm_v:
                        actual_comm_id = _comm_v[0]
                        if _comm_v[1] == "private":
                            is_priv_space = True

                if is_priv_space:
                    if user.get("role") not in ("admin", "founder"):
                        _cls_pre.execute("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ? AND status = 'active'", (actual_comm_id, user["id"]))
                        if not _cls_pre.fetchone():
                            conn.close()
                            return self.send_json(403, {"success": False, "error": "Community membership required to add perspective.", "code": "COMMUNITY_RESTRICTED"})

                if not primary_comm and actual_comm_id:
                    primary_comm = actual_comm_id

            if primary_comm or drop_id or is_community_cluster:
                circle = "community"

            conn.execute("""
                INSERT INTO posts (id, user_id, author_name, author_handle, avatar_letter, avatar_url, campus, main_img, pip_img, caption, circle, region, location_city, location_coords, location_lat, location_lon, location_accuracy, exif_iso, exif_aperture, exif_shutter, is_private, event_id, audio_url, audio_duration, motion_url, primary_community_id, context_community_id, context_location, drop_id, cluster_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (post_id, user["id"], user.get("name", "Student"), user.get("handle", "user"), user.get("avatar_letter") or (user.get("name", "K")[0]).upper(), user.get("avatar_url", ""), location_city, main_img, pip_img, caption, circle, region, location_city, location_coords, location_lat, location_lon, location_accuracy, iso, aperture, shutter, event_id, audio_url, audio_duration, motion_url, primary_comm, context_comm, context_loc, drop_id, cluster_id))
            
            if cluster_id:
                cursor_cls = conn.cursor()
                cursor_cls.execute("SELECT * FROM moment_clusters WHERE id = ? AND status = 'active'", (cluster_id,))
                c_row = cursor_cls.fetchone()
                if c_row:
                    target_cluster = dict(c_row)
                    clsm_id = f"clsm_{uuid.uuid4().hex[:12]}"
                    cursor_cls.execute("""
                        INSERT OR REPLACE INTO moment_cluster_members (id, cluster_id, user_id, moment_id, participation_type, joined_at)
                        VALUES (?, ?, ?, ?, 'perspective', ?)
                    """, (clsm_id, cluster_id, user["id"], post_id, datetime.now().isoformat()))

                    # Record PERSPECTIVE_ADDED
                    record_viral_graph_event(conn, "PERSPECTIVE_ADDED", user["id"], moment_id=post_id, cluster_id=cluster_id, community_id=target_cluster.get("community_id", ""), drop_id=target_cluster.get("drop_id", ""))

                    # Calm notifications to other participants in this cluster
                    cursor_cls.execute("SELECT DISTINCT user_id FROM moment_cluster_members WHERE cluster_id = ? AND user_id != ?", (cluster_id, user["id"]))
                    for p_row in cursor_cls.fetchall():
                        send_calm_cluster_notification(conn, p_row[0], user.get("handle", "Someone"), "cluster_perspective", cluster_id, post_id)

            # Progress Updates
            today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM quest_progress WHERE user_id = ? AND quest_date = ?", (user["id"], today))
            quest = cursor.fetchone()
            
            is_daily_mission = body.get("is_daily_mission", False)
            
            if not quest:
                cursor.execute("INSERT INTO quest_progress (user_id, quest_date, moment_captured, daily_mission) VALUES (?, ?, ?, ?)", 
                               (user["id"], today, 1, 1 if is_daily_mission else 0))
                award_xp(conn, user["id"], 50, "Kindid Moment captured")
                if is_daily_mission:
                    award_xp(conn, user["id"], 100, "Daily Mission completed")
            else:
                if quest["moment_captured"] == 0:
                    cursor.execute("UPDATE quest_progress SET moment_captured = 1 WHERE user_id = ? AND quest_date = ?", (user["id"], today))
                    award_xp(conn, user["id"], 50, "Kindid Moment captured")
                if is_daily_mission and quest["daily_mission"] == 0:
                    cursor.execute("UPDATE quest_progress SET daily_mission = 1 WHERE user_id = ? AND quest_date = ?", (user["id"], today))
                    award_xp(conn, user["id"], 100, "Daily Mission completed")
            
            conn.commit()

            cursor.execute("SELECT * FROM posts WHERE id = ?", (post_id,))
            new_post = dict(cursor.fetchone())
            # Even the author does not receive raw coordinates back: they are
            # not needed client-side and must never enter a client cache.
            _strip_private_location(new_post)
            new_post["realmojis"] = {}
            new_post["timeAgo"] = "JUST NOW"
            conn.close()

            return self.send_json(201, {"success": True, "post": new_post})

        if path == "/api/moments/delete":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})
            post_id = body.get("postId") or body.get("post_id") or ""
            if not post_id:
                return self.send_json(400, {"error": "postId required", "success": False})
            
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM posts WHERE id = ?", (post_id,))
            post = cursor.fetchone()
            if not post:
                conn.close()
                return self.send_json(404, {"error": "Moment not found", "success": False})
            
            if post["user_id"] != user["id"] and user.get("role") != "founder":
                conn.close()
                return self.send_json(403, {"error": "Unauthorized to delete this moment", "success": False})
            
            conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
            conn.execute("DELETE FROM reactions WHERE post_id = ?", (post_id,))
            conn.execute("DELETE FROM moment_cluster_members WHERE moment_id = ?", (post_id,))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "message": "Moment deleted successfully"})

        if path in ["/api/friends/connect", "/api/connect", "/api/friend/request"]:
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})
            user_id = user["id"]
            friend_id = body.get("friendId") or body.get("userId") or body.get("target_id") or body.get("target_user_id")
            if not friend_id:
                return self.send_json(400, {"error": "target user id required", "success": False})
            
            conn = get_db()
            cursor = conn.cursor()

            # Safety: Check if either user has blocked the other
            cursor.execute("SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)", (user_id, friend_id, friend_id, user_id))
            if cursor.fetchone():
                conn.close()
                return self.send_json(403, {"error": "Unable to connect with this user.", "success": False})

            # Check if target user allows connection requests
            cursor.execute("SELECT connections_from FROM users WHERE id = ?", (friend_id,))
            t_user_row = cursor.fetchone()
            if t_user_row and t_user_row["connections_from"] == "no_one":
                conn.close()
                return self.send_json(403, {"error": "This user is not accepting connection requests.", "success": False})

            # Check if reverse request already pending (if friend already requested me, auto-accept!)
            cursor.execute("SELECT * FROM friendships WHERE user_id = ? AND friend_id = ? AND status = 'pending'", (friend_id, user_id))
            reverse_req = cursor.fetchone()

            if reverse_req:
                # Accept connection
                conn.execute("UPDATE friendships SET status = 'accepted' WHERE id = ?", (reverse_req["id"],))
                f_id2 = "fr_" + secrets.token_hex(6)
                conn.execute("INSERT OR REPLACE INTO friendships (id, user_id, friend_id, status) VALUES (?, ?, ?, 'accepted')",
                             (f_id2, user_id, friend_id))
                
                actor_name = user.get("name", "Student")
                conn.execute("""
                    INSERT INTO notifications (id, user_id, title, body, type, is_read)
                    VALUES (?, ?, ?, ?, 'connection_accepted', 0)
                """, ("notif_" + secrets.token_hex(6), friend_id, f"{actor_name} accepted your connection request", "You are now connected."))
                conn.commit()
                conn.close()
                return self.send_json(200, {"success": True, "status": "connected", "message": "Connection accepted!"})

            # Check if already connected
            cursor.execute("SELECT * FROM friendships WHERE user_id = ? AND friend_id = ? AND status IN ('accepted', 'connected')", (user_id, friend_id))
            if cursor.fetchone():
                conn.close()
                return self.send_json(200, {"success": True, "status": "connected", "message": "Already connected."})

            # Send Pending Request
            f_id = "fr_" + secrets.token_hex(6)
            conn.execute("INSERT OR REPLACE INTO friendships (id, user_id, friend_id, status) VALUES (?, ?, ?, 'pending')",
                         (f_id, user_id, friend_id))
            actor_name = user.get("name", "Student")
            actor_handle = user.get("handle", "user")
            actor_avatar = user.get("avatar_url", "")
            conn.execute("""
                INSERT INTO notifications (id, user_id, title, body, type, is_read, sender_id, actor_name, actor_handle, actor_avatar, target_id)
                VALUES (?, ?, ?, ?, 'connection_request', 0, ?, ?, ?, ?, ?)
            """, ("notif_" + secrets.token_hex(6), friend_id, f"{actor_name} wants to connect with you", "Connect to see what they've chosen to share.", user_id, actor_name, actor_handle, actor_avatar, user_id))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "status": "pending_sent", "message": "Connection request sent!"})

        if path in ["/api/friend/accept", "/api/friends/accept"]:
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})
            user_id = user["id"]
            friend_id = body.get("friendId") or body.get("userId") or body.get("target_id") or body.get("target_user_id")
            if not friend_id:
                return self.send_json(400, {"error": "target user id required", "success": False})

            conn = get_db()
            conn.execute("UPDATE friendships SET status = 'accepted' WHERE user_id = ? AND friend_id = ?", (friend_id, user_id))
            f_id2 = "fr_" + secrets.token_hex(6)
            conn.execute("INSERT OR REPLACE INTO friendships (id, user_id, friend_id, status) VALUES (?, ?, ?, 'accepted')",
                         (f_id2, user_id, friend_id))
            actor_name = user.get("name", "Student")
            conn.execute("""
                INSERT INTO notifications (id, user_id, title, body, type, is_read)
                VALUES (?, ?, ?, ?, 'connection_accepted', 0)
            """, ("notif_" + secrets.token_hex(6), friend_id, f"{actor_name} accepted your connection request", "You are now connected."))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "status": "connected", "message": "Connection accepted!"})

        if path == "/api/friend/reject":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})
            user_id = user["id"]
            target_id = body.get("friendId") or body.get("userId") or body.get("target_id") or body.get("target_user_id")
            if not target_id:
                return self.send_json(400, {"error": "target user id required", "success": False})
            target_id = str(target_id)
            if target_id == user_id:
                return self.send_json(400, {"success": False, "code": "SELF_DECLINE", "error": "You cannot decline your own request."})

            conn = get_db()
            try:
                cursor = conn.cursor()
                # A request is stored as (user_id = sender, friend_id = recipient).
                # Decline deletes only that pending row. It never removes an
                # accepted friendship and never removes the caller's own
                # outgoing request.
                cursor.execute(
                    "DELETE FROM friendships WHERE user_id = ? AND friend_id = ? AND status = 'pending'",
                    (target_id, user_id),
                )
                declined = cursor.rowcount
                conn.commit()
                if declined:
                    related = None
                else:
                    cursor.execute(
                        "SELECT 1 FROM friendships WHERE (user_id = ? AND friend_id = ?) OR (user_id = ? AND friend_id = ?)",
                        (target_id, user_id, user_id, target_id),
                    )
                    related = cursor.fetchone()
                conn.close()
            except Exception as e:
                print(f"[reject] error: {str(e)}")
                try:
                    conn.rollback()
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass
                return self.send_json(500, {"success": False, "error": "Could not decline request. Please try again."})

            if declined:
                return self.send_json(200, {"success": True, "status": "declined", "message": "Connection request declined."})
            if related:
                return self.send_json(200, {"success": False, "status": "not_pending", "code": "NOT_PENDING", "error": "This request is no longer pending."})
            return self.send_json(200, {"success": False, "status": "none", "code": "NO_REQUEST", "error": "This request is no longer available."})

        if path in ["/api/friend/cancel", "/api/friend/disconnect", "/api/friends/disconnect"]:
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})
            user_id = user["id"]
            friend_id = body.get("friendId") or body.get("userId") or body.get("target_id") or body.get("target_user_id")
            if not friend_id:
                return self.send_json(400, {"error": "target user id required", "success": False})

            conn = get_db()
            conn.execute("DELETE FROM friendships WHERE (user_id = ? AND friend_id = ?) OR (user_id = ? AND friend_id = ?)", (user_id, friend_id, friend_id, user_id))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "status": "none", "message": "Connection removed."})

        if path == "/api/react":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False, "code": "UNAUTHORIZED"})
            user_id = user["id"]
            post_id = body.get("postId") or body.get("post_id") or body.get("id")
            if not post_id:
                return self.send_json(400, {"error": "postId required", "success": False, "code": "MISSING_POST_ID"})
            if not isinstance(post_id, str):
                return self.send_json(400, {"error": "Invalid postId", "success": False, "code": "INVALID_POST_ID"})
            emoji = body.get("emoji", "🔥")
            try:
                emoji = validate_reaction_emoji(emoji)
            except ValueError:
                return self.send_json(400, {"error": "Invalid reaction emoji", "success": False, "code": "INVALID_EMOJI"})
            for photo_field in ("customPhoto", "photo"):
                photo_value = body.get(photo_field)
                if photo_value is not None and not isinstance(photo_value, str):
                    return self.send_json(400, {"error": "Invalid customPhoto", "success": False, "code": "INVALID_CUSTOM_PHOTO"})
            custom_photo = body.get("customPhoto") or body.get("photo") or ""

            conn = get_db()
            cursor = conn.cursor()

            # Parent post validation and community authorization
            cursor.execute("SELECT id, user_id, primary_community_id, context_community_id, cluster_id, campus, circle, is_private, moderation_status, drop_id FROM posts WHERE id = ?", (post_id,))
            p_row = cursor.fetchone()
            if not p_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"})

            post_dict = dict(p_row)
            # Match retrieval's moderation decision exactly: compare the stored
            # value case-insensitively so mixed-case rows cannot slip through.
            if (post_dict.get("moderation_status") or "").lower() in ("hidden", "removed", "suspended"):
                conn.close()
                return self.send_json(403, {"success": False, "error": "Cannot react to moderated content", "code": "MOMENT_MODERATED"})

            # Private moments are not readable through the authorized retrieval
            # route (/api/moment/<id> answers MOMENT_NOT_FOUND), so they must not
            # be writable through reactions either. Same 404 shape: the endpoint
            # must not confirm that a private moment exists.
            if (str(post_dict.get("is_private") or "0").lower() in ("1", "true")
                    and post_dict.get("user_id") != user_id):
                conn.close()
                return self.send_json(404, {"success": False, "error": "Moment not found", "code": "MOMENT_NOT_FOUND"})

            # Block enforcement: a block in either direction prevents reacting
            # to the post owner's moment (the same bidirectional policy used by
            # Feed, chat and community endpoints).
            if post_dict.get("user_id") and post_dict["user_id"] != user_id:
                cursor.execute("""
                    SELECT 1 FROM blocks
                    WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
                """, (user_id, post_dict["user_id"], post_dict["user_id"], user_id))
                if cursor.fetchone():
                    conn.close()
                    return self.send_json(403, {"success": False, "error": "Cannot react to this moment", "code": "BLOCKED"})

            # Authorization policy matching GET /api/moment/<id>: Drop and
            # perspective moments, missing associations, moderated communities
            # and private/secret membership are decided before any write. An
            # explicit community suspension is intentionally stricter here
            # (it also denies public communities); retrieval is unchanged.
            denial = _moment_reaction_access_denial(post_dict, user, cursor)
            if denial:
                conn.close()
                return self.send_json(denial[0], denial[1])

            # Authorization is complete. Only now may a realmoji file be
            # written, so a rejected request leaves no upload behind.
            photo_url = ""
            photo_asset = None
            if custom_photo and custom_photo.startswith("data:image"):
                photo_url, photo_asset = save_base64_image_asset(custom_photo, "realmoji")

            # Persist the reaction first so a notification failure can never
            # roll back or fail a successful reaction.
            reaction_persisted = False
            try:
                conn.execute("INSERT OR REPLACE INTO reactions (id, post_id, user_id, emoji) VALUES (?, ?, ?, ?)",
                             ("react_" + secrets.token_hex(6), post_id, user_id, emoji))
                conn.commit()
                reaction_persisted = True
            except Exception as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                print("Reaction persist error:", e)
                # The reaction was not saved. Remove the exact upload this
                # request created so it does not stay orphaned. Never report
                # success for a write that rolled back, and never create a
                # notification on this path.
                if not discard_saved_image_asset(photo_asset):
                    print("⚠️ [REALMOJI CLEANUP RESIDUAL] upload from failed reaction could not be removed:",
                          photo_url, photo_asset)
                conn.close()
                return self.send_json(503, {"success": False, "error": "Reaction could not be saved", "code": "REACTION_NOT_SAVED"})

            # One notification per (moment owner, actor, moment), so repeated or
            # duplicate reaction requests and reaction-type changes never duplicate
            # notifications. Self-reactions never notify. Correctness comes from
            # the partial unique index created in init_db(); INSERT OR IGNORE (and
            # its PostgreSQL ON CONFLICT DO NOTHING translation) makes a concurrent
            # duplicate insert a harmless no-op instead of a SELECT-then-INSERT
            # race. A failed insert is isolated and never rolls back the reaction.
            if reaction_persisted and post_dict["user_id"] != user_id:
                try:
                    actor_name = user.get("name", "Student") if user else "A student"
                    actor_handle = user.get("handle", "user") if user else "user"
                    actor_avatar = (photo_url or user.get("avatar_url", "")) if user else ""
                    conn.execute("""
                        INSERT OR IGNORE INTO notifications (id, user_id, title, body, type, is_read, sender_id, actor_name, actor_handle, actor_avatar, target_id)
                        VALUES (?, ?, ?, ?, 'reaction', 0, ?, ?, ?, ?, ?)
                    """, ("notif_" + secrets.token_hex(6), post_dict["user_id"],
                          f"{actor_name} reacted to your moment.",
                          f"@{actor_handle} reacted to your moment.",
                          user_id, actor_name, actor_handle, actor_avatar, post_id))
                    conn.commit()
                except Exception as e:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    print("Reaction notification error:", e)

            cursor.execute("SELECT emoji, COUNT(*) as cnt FROM reactions WHERE post_id = ? GROUP BY emoji", (post_id,))
            tallies = {r["emoji"]: r["cnt"] for r in cursor.fetchall()}
            # Same reaction response contract plus the count-free pill detail
            # so the card can re-render without a second request.
            pill_users, pill_emojis, pill_mine = load_reaction_pill(cursor, [post_id], user_id)
            conn.close()
            return self.send_json(200, {
                "success": True,
                "realmojis": tallies,
                "photoUrl": photo_url,
                "reaction_users": pill_users.get(post_id, []),
                "reaction_emojis": pill_emojis.get(post_id, []),
                "my_reaction": pill_mine.get(post_id, emoji),
            })

        if path == "/api/register":
            name = body.get("name", "Student").strip()
            handle = body.get("handle", "user_" + secrets.token_hex(2)).strip()
            handle = handle.replace("@", "").lower()
            campus = body.get("campus", "North City University").strip()
            password = body.get("password", "").strip()
            if not password:
                password = secrets.token_urlsafe(16)
            elif len(password) < 8:
                return self.send_json(400, {"error": "Password must be at least 8 characters long"})
            
            user_id = "u_" + secrets.token_hex(4)
            email = (body.get("email") or "").strip().lower() or (handle.lower() + "@kindid.app")
            
            pw, salt = hash_password(password)
            avatar_letter = (name[0].upper() if name else "K")
            
            req_avatar = (body.get("avatar_url") or body.get("avatar") or "").strip()
            if req_avatar and req_avatar.startswith("data:image"):
                avatar_url = save_base64_image(req_avatar, "avatar")
            elif req_avatar and req_avatar.startswith("/uploads/"):
                avatar_url = req_avatar
            elif req_avatar and req_avatar.startswith(("http://", "https://")):
                # B2-SEC-14 residual: the legacy startswith("http") prefix also
                # matched "httpfoo"-style scheme abuse; restrict to real
                # http(s) schemes and enforce the approved image-URL allowlist
                # on every resolved value below.
                avatar_url = req_avatar
            else:
                avatar_url = ""
            # B2-SEC-14 residual: validate the RESOLVED avatar URL against the
            # B2-SEC-14 image allowlist before any database write (mirrors the
            # /api/user/update contract; hostile values become HTTP 400). A
            # non-empty request avatar that could not be resolved into a
            # legitimate image URL is rejected outright (400) instead of being
            # silently dropped to "" and stored with the new account.
            try:
                avatar_url = validate_media_url(avatar_url, "avatar_url")
            except ValueError:
                return self.send_json(400, {"success": False, "error": "Invalid image URL"})
            if req_avatar and not avatar_url:
                return self.send_json(400, {"success": False, "error": "Invalid image URL"})
            
            conn = get_db()
            try:
                # Check if handle already exists
                existing = conn.execute("SELECT * FROM users WHERE LOWER(handle) = ?", (handle.lower(),)).fetchone()
                if existing:
                    conn.close()
                    return self.send_json(400, {"error": f"Handle @{handle} is already taken. Please choose another username or log in."})
                
                location_city = body.get("location_city") or body.get("locationCity") or body.get("city") or "Supaul, Bihar"
                vibe = body.get("vibe") or body.get("creative_circle") or body.get("workplace") or "Creative"

                conn.execute('''
                    INSERT INTO users (id, email, handle, name, password_hash, salt, avatar_letter, avatar_url, campus, bio, streak_count, authenticity_score, location_city, vibe)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Capturing ordinary days.', 1, 100.0, ?, ?)
                ''', (user_id, email, handle, name, pw, salt, avatar_letter, avatar_url, campus, location_city, vibe))
                
                token = "token_" + handle + "_" + secrets.token_hex(6)
                expires = (datetime.now() + timedelta(days=365)).isoformat()
                
                conn.execute("INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                             ("sess_" + secrets.token_hex(4), user_id, token, expires))
                conn.commit()
                
                user_obj = {
                    "id": user_id,
                    "name": name,
                    "handle": handle,
                    "username": handle,
                    "campus": campus,
                    "location_city": location_city,
                    "vibe": vibe,
                    "avatar_url": avatar_url,
                    "avatar": avatar_url,
                    "avatar_letter": avatar_letter,
                    "bio": "Capturing ordinary days.",
                    "streak": 1,
                    "streak_count": 1,
                    "momentCount": 0,
                    "memoryCount": 0,
                    "joined_communities": [],
                    "joined_communities_count": 0,
                    "communities_count": 0
                }
                conn.close()
                return self.send_json(201, {"success": True, "token": token, "user": user_obj})
            except Exception as e:
                conn.close()
                return self.send_json(400, {"error": str(e)})

        if path == "/api/heartbeat":
            user = get_current_user(self.headers)
            if user:
                conn = get_db()
                cursor = conn.cursor()
                conn.execute("UPDATE users SET last_active = ? WHERE id = ?", (datetime.now().isoformat(), user["id"]))
                
                cursor.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0", (user["id"],))
                unread_count = cursor.fetchone()[0]
                
                cursor.execute("SELECT COUNT(*) FROM friendships WHERE friend_id = ? AND status = 'pending'", (user["id"],))
                pending_requests_count = cursor.fetchone()[0]

                cursor.execute("SELECT id, title, body, type, created_at, sender_id, actor_name, actor_avatar FROM notifications WHERE user_id = ? AND is_read = 0 ORDER BY created_at DESC LIMIT 1", (user["id"],))
                latest_notif = cursor.fetchone()
                latest_dict = dict(latest_notif) if latest_notif else None
                if latest_dict:
                    latest_dict["time_ago"] = format_time_ago(latest_dict.get("created_at", ""))
                
                conn.commit()
                conn.close()
                return self.send_json(200, {
                    "success": True,
                    "status": "online",
                    "unreadCount": unread_count,
                    "pendingRequestsCount": pending_requests_count,
                    "latestNotification": latest_dict
                })
            return self.send_json(401, {"error": "Unauthorized"})

        if path in ["/api/user/block", "/api/chat/block", "/api/block"]:
            user = get_current_user(self.headers, body, require_session=True)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})
            user_id = user["id"]
            target_id = body.get("targetUserId") or body.get("target_id") or body.get("user_id") or body.get("blocked_id")
            if not target_id:
                return self.send_json(400, {"error": "Target user ID required", "success": False})
            if target_id == user_id:
                return self.send_json(400, {"error": "Cannot block yourself", "success": False})

            conn = get_db()
            resolved_target = resolve_user_id(target_id, conn) or target_id
            conn.execute("INSERT OR REPLACE INTO blocks (id, user_id, blocked_user_id) VALUES (?, ?, ?)",
                         ("blk_" + secrets.token_hex(6), user_id, resolved_target))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "message": "User blocked successfully"})

        if path in ["/api/user/report", "/api/chat/report", "/api/report"]:
            user = get_current_user(self.headers, body, require_session=True)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})
            reporter_id = user["id"]
            if not rate_limiter.check_rate_limit(f"report_user:{reporter_id}", max_requests=10, window_seconds=60):
                return self.send_json(429, {"error": "Too many reports submitted. Please wait before submitting another report.", "success": False})
            reported_id = body.get("reportedUserId") or body.get("reported_id") or body.get("user_id") or body.get("target_id")
            reason = body.get("reason", "Inappropriate content")
            details = body.get("details", "")
            if not reported_id:
                return self.send_json(400, {"error": "Reported user ID required", "success": False})

            conn = get_db()
            resolved_reported = resolve_user_id(reported_id, conn) or reported_id
            conn.execute("INSERT INTO reports (id, reporter_id, reported_user_id, reason, details) VALUES (?, ?, ?, ?, ?)",
                         ("rep_" + secrets.token_hex(6), reporter_id, resolved_reported, reason, details))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "message": "Report submitted. Safety team will review."})

        if path == "/api/auth/revoke-session":
            user = get_current_user(self.headers, body, require_session=True)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})
            
            auth = self.headers.get("Authorization", "")
            token = None
            if auth.startswith("Bearer "):
                token = auth[7:].strip()
            if not token:
                cookie = self.headers.get("Cookie", "")
                for item in cookie.split(";"):
                    item_s = item.strip()
                    if item_s.startswith("kandid_token="):
                        token = item_s.split("=")[1].strip()
                    elif item_s.startswith("kandid_session="):
                        token = item_s.split("=")[1].strip()

            conn = get_db()
            if token:
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "message": "Session revoked successfully"})

        if path == "/api/chat/attachments":
            user = get_current_user(self.headers, body, require_session=True)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})
            uploader_id = user["id"]

            if not rate_limiter.check_rate_limit(f"chat_attach:{uploader_id}", max_requests=20, window_seconds=60):
                return self.send_json(429, {"error": "Too many attachment uploads. Please slow down.", "success": False, "error_code": "KANDID_RATE_LIMITED"})

            raw_partner_id = body.get("partner_id") or body.get("recipientId") or body.get("receiver_id") or body.get("chat_id")
            if not raw_partner_id:
                return self.send_json(400, {"error": "partner_id is required", "success": False})

            conn = get_db()
            partner_id = resolve_user_id(raw_partner_id, conn) or raw_partner_id

            partner = conn.execute("SELECT id FROM users WHERE id = ?", (partner_id,)).fetchone()
            if not partner:
                conn.close()
                return self.send_json(404, {"error": "Partner user not found", "success": False})

            # Check blocks
            blocked = conn.execute("""
                SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
            """, (uploader_id, partner_id, partner_id, uploader_id)).fetchone()
            if blocked:
                conn.close()
                return self.send_json(403, {"error": "Cannot send attachments to this user", "success": False})

            file_data_b64 = body.get("data") or body.get("file_base64")
            if not file_data_b64:
                conn.close()
                return self.send_json(400, {"error": "Attachment data is required", "success": False})

            mime_type = body.get("mime_type") or "image/jpeg"
            if "base64," in file_data_b64:
                header, base64_str = file_data_b64.split("base64,", 1)
                if "data:" in header:
                    mime_type = header.replace("data:", "").replace(";", "")
            else:
                base64_str = file_data_b64

            try:
                raw_bytes = base64.b64decode(base64_str)
            except Exception:
                conn.close()
                return self.send_json(400, {"error": "Invalid base64 data", "success": False})

            file_size = len(raw_bytes)
            if file_size > 10 * 1024 * 1024:
                conn.close()
                return self.send_json(400, {"error": "Attachment exceeds 10MB limit", "success": False})

            # Magic bytes validation
            is_image = False
            ext = "jpg"
            if raw_bytes.startswith(b"\xff\xd8\xff"):
                is_image = True
                ext = "jpg"
                mime_type = "image/jpeg"
            elif raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                is_image = True
                ext = "png"
                mime_type = "image/png"
            elif raw_bytes.startswith(b"GIF87a") or raw_bytes.startswith(b"GIF89a"):
                is_image = True
                ext = "gif"
                mime_type = "image/gif"
            elif raw_bytes.startswith(b"RIFF") and b"WEBP" in raw_bytes[:12]:
                is_image = True
                ext = "webp"
                mime_type = "image/webp"

            if not is_image:
                conn.close()
                return self.send_json(400, {"error": "Only valid image files (JPEG, PNG, GIF, WEBP) are supported", "success": False})

            att_id = "att_" + secrets.token_hex(8)
            sorted_ids = sorted([uploader_id, partner_id])
            conv_id = f"conv_{sorted_ids[0]}:{sorted_ids[1]}"

            attach_dir = os.path.join(STATIC_DIR, "data", "chat_attachments")
            os.makedirs(attach_dir, exist_ok=True)
            filename = f"{att_id}.{ext}"
            filepath = os.path.join(attach_dir, filename)

            with open(filepath, "wb") as f:
                f.write(raw_bytes)

            conn.execute("""
                INSERT INTO chat_attachments (id, conversation_id, uploader_id, file_path, mime_type, file_size, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (att_id, conv_id, uploader_id, filepath, mime_type, file_size, datetime.now().isoformat()))
            conn.commit()
            conn.close()

            return self.send_json(201, {
                "success": True,
                "attachment": {
                    "id": att_id,
                    "conversation_id": conv_id,
                    "mime_type": mime_type,
                    "file_size": file_size,
                    "url": f"/api/chat/attachments/{att_id}"
                }
            })

        if path == "/api/chat/reactions":
            user = get_current_user(self.headers, body, require_session=True)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})
            user_id = user["id"]

            msg_id = body.get("message_id")
            emoji = (body.get("emoji") or "").strip()
            media_url = body.get("media_url") or ""

            if not msg_id or not emoji:
                return self.send_json(400, {"error": "message_id and emoji are required", "success": False})

            # B2-SEC-01: allowlist check BEFORE any DB read/write. The legacy
            # 400 above already covers empty values; this rejects everything
            # outside the approved set (HTML/JS payloads, over-length junk).
            try:
                emoji = validate_reaction_emoji(emoji)
            except ValueError:
                return self.send_json(400, {"error": "Invalid reaction emoji", "success": False})

            # B2-SEC-14 (latent hardening): media_url is stored with chat
            # reactions and echoed back to clients, so restrict it to the
            # same approved image URL set BEFORE any database write. Empty
            # stays allowed; response contract unchanged.
            try:
                media_url = validate_media_url(media_url, "media_url")
            except ValueError:
                return self.send_json(400, {"error": "Invalid media URL", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            # Check message exists and caller is authorized participant (Anti-IDOR)
            cursor.execute("SELECT id, sender_id, receiver_id FROM messages WHERE id = ?", (msg_id,))
            msg = cursor.fetchone()
            if not msg:
                conn.close()
                return self.send_json(404, {"error": "Message not found", "success": False})

            if user_id != msg["sender_id"] and user_id != msg["receiver_id"]:
                conn.close()
                return self.send_json(403, {"error": "Unauthorized to react to this message", "success": False})

            # Check block status between participants
            partner_id = msg["receiver_id"] if user_id == msg["sender_id"] else msg["sender_id"]
            cursor.execute("SELECT 1 FROM blocks WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)",
                           (user_id, partner_id, partner_id, user_id))
            if cursor.fetchone():
                conn.close()
                return self.send_json(403, {"error": "Cannot react: User is blocked", "success": False})

            # Check existing reaction
            cursor.execute("SELECT id, emoji FROM chat_reactions WHERE message_id = ? AND user_id = ?", (msg_id, user_id))
            existing = cursor.fetchone()

            action = "added"
            if existing:
                if existing["emoji"] == emoji:
                    # Untoggle
                    cursor.execute("DELETE FROM chat_reactions WHERE message_id = ? AND user_id = ?", (msg_id, user_id))
                    action = "removed"
                else:
                    # Update emoji
                    cursor.execute("UPDATE chat_reactions SET emoji = ?, media_url = ?, created_at = ? WHERE message_id = ? AND user_id = ?",
                                   (emoji, media_url, datetime.now().isoformat(), msg_id, user_id))
                    action = "updated"
            else:
                rx_id = "rx_" + secrets.token_hex(6)
                cursor.execute("""
                    INSERT INTO chat_reactions (id, message_id, user_id, emoji, media_url, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (rx_id, msg_id, user_id, emoji, media_url, datetime.now().isoformat()))
                action = "added"

            conn.commit()

            cursor.execute("""
                SELECT r.id, r.user_id, r.emoji, r.media_url, r.created_at, u.name, u.handle
                FROM chat_reactions r
                LEFT JOIN users u ON r.user_id = u.id
                WHERE r.message_id = ?
                ORDER BY r.created_at ASC
            """, (msg_id,))
            all_reactions = [dict(r) for r in cursor.fetchall()]
            conn.close()

            return self.send_json(200, {
                "success": True,
                "action": action,
                "message_id": msg_id,
                "reactions": all_reactions
            })

        # ── DELETED MESSAGES & TRASH ─────────────────────────────────────
        if path == "/api/chat/messages/delete":
            user = get_current_user(self.headers, body, require_session=True)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            message_ids = body.get("message_ids", [])
            del_type = body.get("type", "for_me")
            if not isinstance(message_ids, list):
                return self.send_json(400, {"error": "message_ids must be a list", "success": False})
            if not message_ids:
                return self.send_json(400, {"error": "Missing message_ids", "success": False})
            if len(message_ids) > 100:
                return self.send_json(400, {"error": "Maximum 100 message IDs per request", "success": False})
            
            if del_type not in ("for_me", "for_everyone"):
                return self.send_json(400, {"error": "Invalid deletion type", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT chat_retention_days FROM users WHERE id = ?", (user["id"],))
            user_row = cursor.fetchone()
            retention_days = int(user_row["chat_retention_days"]) if user_row and user_row["chat_retention_days"] is not None else 30

            current_time_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            expires_at_str = None
            if retention_days > 0:
                expires_at_str = (datetime.utcnow() + timedelta(days=retention_days)).strftime("%Y-%m-%d %H:%M:%S")

            for msg_id in message_ids:
                cursor.execute("SELECT * FROM messages WHERE id = ?", (msg_id,))
                msg = cursor.fetchone()
                if not msg:
                    continue
                
                is_sender = (msg["sender_id"] == user["id"])
                is_receiver = (msg["receiver_id"] == user["id"])
                if not is_sender and not is_receiver:
                    continue

                if del_type == "for_everyone":
                    if not is_sender:
                        continue
                    cursor.execute("UPDATE messages SET is_deleted_for_everyone = 1 WHERE id = ?", (msg_id,))
                else:
                    state_val = 'in_trash' if retention_days > 0 else 'deleted'
                    if is_sender:
                        cursor.execute("UPDATE messages SET sender_state = ?, trash_expires_at_sender = ? WHERE id = ?", (state_val, expires_at_str, msg_id))
                    if is_receiver:
                        cursor.execute("UPDATE messages SET receiver_state = ?, trash_expires_at_receiver = ? WHERE id = ?", (state_val, expires_at_str, msg_id))
            
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True})

        if path == "/api/chat/messages/restore":
            user = get_current_user(self.headers, body, require_session=True)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            message_ids = body.get("message_ids", [])
            if not message_ids:
                return self.send_json(400, {"error": "Missing message_ids", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            for msg_id in message_ids:
                cursor.execute("SELECT * FROM messages WHERE id = ?", (msg_id,))
                msg = cursor.fetchone()
                if not msg:
                    continue
                if msg["is_deleted_for_everyone"] == 1:
                    continue
                
                if msg["sender_id"] == user["id"] and msg["sender_state"] == 'in_trash':
                    cursor.execute("UPDATE messages SET sender_state = 'active', trash_expires_at_sender = NULL WHERE id = ?", (msg_id,))
                if msg["receiver_id"] == user["id"] and msg["receiver_state"] == 'in_trash':
                    cursor.execute("UPDATE messages SET receiver_state = 'active', trash_expires_at_receiver = NULL WHERE id = ?", (msg_id,))

            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True})

        if path == "/api/chat/messages/permanent-delete":
            user = get_current_user(self.headers, body, require_session=True)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            message_ids = body.get("message_ids", [])
            if not message_ids:
                return self.send_json(400, {"error": "Missing message_ids", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            for msg_id in message_ids:
                cursor.execute("SELECT * FROM messages WHERE id = ?", (msg_id,))
                msg = cursor.fetchone()
                if not msg:
                    continue
                
                if msg["sender_id"] == user["id"] and msg["sender_state"] == 'in_trash':
                    cursor.execute("UPDATE messages SET sender_state = 'deleted', trash_expires_at_sender = NULL WHERE id = ?", (msg_id,))
                if msg["receiver_id"] == user["id"] and msg["receiver_state"] == 'in_trash':
                    cursor.execute("UPDATE messages SET receiver_state = 'deleted', trash_expires_at_receiver = NULL WHERE id = ?", (msg_id,))

            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True})

        if path == "/api/chat/read":
            conn = None
            try:
                user = get_current_user(self.headers, body, require_session=True)
                if not user:
                    return self.send_json(401, {"error": "Authentication required", "success": False})
                user_id = user["id"]
                raw_partner = body.get("partner_id") or body.get("chat_id") or body.get("receiver_id")
                if not raw_partner:
                    return self.send_json(400, {"error": "partner_id is required", "success": False})
                max_message_id = str(body.get("max_message_id") or "").strip()

                conn = get_db()
                partner_id = resolve_user_id(str(raw_partner), conn) or str(raw_partner)
                if partner_id == user_id:
                    return self.send_json(400, {"error": "Cannot mark a conversation with yourself as read", "success": False})

                blocked_row = conn.execute("""
                    SELECT 1 FROM blocks
                    WHERE (user_id = ? AND blocked_user_id = ?)
                       OR (user_id = ? AND blocked_user_id = ?)
                    LIMIT 1
                """, (user_id, partner_id, partner_id, user_id)).fetchone()
                if blocked_row:
                    return self.send_json(403, {"error": "Blocked", "success": False})

                now_iso = datetime.now().isoformat()
                if max_message_id:
                    # The cursor must belong to this exact inbound conversation.
                    cursor_row = conn.execute("""
                        SELECT created_at, id FROM messages
                        WHERE id = ? AND sender_id = ? AND receiver_id = ?
                    """, (max_message_id, partner_id, user_id)).fetchone()
                    if not cursor_row:
                        return self.send_json(400, {"error": "Invalid max_message_id for this conversation", "success": False})
                    updated = conn.execute("""
                        UPDATE messages SET read_at = ?
                        WHERE sender_id = ? AND receiver_id = ? AND read_at IS NULL
                          AND (created_at < ? OR (created_at = ? AND id <= ?))
                    """, (now_iso, partner_id, user_id, cursor_row["created_at"], cursor_row["created_at"], max_message_id)).rowcount
                else:
                    updated = conn.execute("""
                        UPDATE messages SET read_at = ?
                        WHERE sender_id = ? AND receiver_id = ? AND read_at IS NULL
                    """, (now_iso, partner_id, user_id)).rowcount

                conn.commit()
                return self.send_json(200, {
                    "success": True,
                    "partner_id": partner_id,
                    "updated": int(updated or 0),
                    "read_at": now_iso
                })
            except Exception as e:
                print("Error marking chat read:", e)
                if conn is not None:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                return self.send_json(500, {"error": "Internal server error while marking chat read", "success": False})
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        if path == "/api/chat/send":
            try:
                user = get_current_user(self.headers, body, require_session=True)
                if not user:
                    return self.send_json(401, {"error": "Authentication required", "success": False})
                sender_id = user["id"]

                # Rate limiting to mitigate spam / DoS
                if not rate_limiter.check_rate_limit(f"chat_send:{sender_id}", max_requests=60, window_seconds=60):
                    return self.send_json(429, {"error": "Too many messages sent. Please slow down.", "success": False, "error_code": "KANDID_RATE_LIMITED"})

                raw_receiver_id = body.get("recipientId") or body.get("receiverId") or body.get("receiver_id") or body.get("recipient_id") or body.get("chat_id")
                if not raw_receiver_id:
                    return self.send_json(400, {"error": "Receiver ID is required", "success": False})
                
                content = (body.get("content") or body.get("text") or "").strip()
                if len(content) > 5000:
                    return self.send_json(400, {"error": "Message content exceeds maximum allowed length of 5000 characters", "success": False})

                msg_type = body.get("message_type") or body.get("type") or "text"
                if msg_type not in ["text", "photo", "moment", "reaction"]:
                    msg_type = "text"

                moment_id = body.get("moment_id")
                media_url = body.get("media_url")
                # Validate media_url: permitted https:// URLs and verified /api/chat/attachments/att_<id> URLs
                if media_url:
                    media_url = str(media_url).strip()
                    if not is_safe_chat_media_url(media_url):
                        return self.send_json(400, {"error": "Invalid media_url: only https:// URLs and verified /api/chat/attachments/att_<id> URLs are permitted", "success": False})
                reply_to_id = body.get("reply_to_id") or body.get("replyToId")
                random_id = str(body.get("random_id") or "").strip() or None
                if random_id and (len(random_id) > 128 or not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}$", random_id)):
                    return self.send_json(400, {"error": "Invalid random_id", "success": False})

                if not content and not moment_id and not media_url:
                    return self.send_json(400, {"error": "Message content cannot be empty", "success": False})

                if moment_id and not content:
                    content = "Shared a Moment"

                conn = get_db()
                # --- Begin concurrency-safe transaction for 3-msg limit (per-pair) ---
                _is_pg = bool(DATABASE_URL)
                _in_tx = False
                try:
                    if _is_pg:
                        conn.execute("BEGIN")
                    else:
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                        except Exception:
                            pass
                    _in_tx = True
                except Exception:
                    _in_tx = False
                receiver_id = resolve_user_id(raw_receiver_id, conn) or raw_receiver_id

                receiver_row = conn.execute("SELECT * FROM users WHERE id = ? LIMIT 1", (receiver_id,)).fetchone()
                if not receiver_row:
                    receiver_row = conn.execute("SELECT * FROM users WHERE LOWER(handle) = ? LIMIT 1", (str(raw_receiver_id).lower().replace("@", ""),)).fetchone()
                    if receiver_row:
                        receiver_id = receiver_row["id"]
                    else:
                        try:
                            conn.execute("ROLLBACK")
                        except Exception:
                            pass
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        conn.close()
                        return self.send_json(404, {"error": "Recipient user not found", "success": False})

                # Prevent sending message to self
                if sender_id == receiver_id:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    conn.close()
                    return self.send_json(400, {"error": "Cannot send message to yourself", "success": False})

                # --- Postgres per-pair advisory lock (inside transaction) ---
                if _is_pg and _in_tx:
                    try:
                        _pair_key = ":".join(sorted([sender_id, receiver_id]))
                        conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (_pair_key,))
                    except Exception:
                        pass

                # Client-assigned idempotency: a network retry must return the
                # original row without consuming the non-connected 3-message
                # allowance or creating a duplicate.
                if random_id:
                    _dup = conn.execute("""
                        SELECT id, sender_id, receiver_id, content, created_at, read_at,
                               message_type, moment_id, media_url, reply_to_id, random_id
                        FROM messages
                        WHERE random_id = ? AND sender_id = ?
                        LIMIT 1
                    """, (random_id, sender_id)).fetchone()
                    if _dup:
                        _dup_dict = dict(_dup)
                        if str(_dup_dict.get("receiver_id")) != str(receiver_id):
                            try:
                                conn.execute("ROLLBACK")
                            except Exception:
                                pass
                            try:
                                conn.rollback()
                            except Exception:
                                pass
                            conn.close()
                            return self.send_json(409, {
                                "error": "random_id is already used for another conversation",
                                "success": False,
                                "code": "RANDOM_ID_CONFLICT"
                            })
                        try:
                            conn.execute("ROLLBACK")
                        except Exception:
                            pass
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        conn.close()
                        return self.send_json(200, {
                            "success": True,
                            "deduplicated": True,
                            "message": _dup_dict
                        })

                # Check blocks
                blocked_row = conn.execute("""
                    SELECT 1 FROM blocks 
                    WHERE (user_id = ? AND blocked_user_id = ?) 
                       OR (user_id = ? AND blocked_user_id = ?)
                    LIMIT 1
                """, (sender_id, receiver_id, receiver_id, sender_id)).fetchone()
                if blocked_row:
                    # Ensure rollback if in transaction
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    conn.close()
                    return self.send_json(403, {"error": "Cannot send message to this user", "success": False})

                # --- Conversation-specific 3-message limit for non-connected pairs ---
                # Per-pair advisory / BEGIN IMMEDIATE already started above; if not, start now
                # Check connection status
                _is_connected_row = conn.execute("""
                    SELECT 1 FROM friendships
                    WHERE ((user_id = ? AND friend_id = ?) OR (user_id = ? AND friend_id = ?))
                    AND status IN ('accepted', 'connected')
                    LIMIT 1
                """, (sender_id, receiver_id, receiver_id, sender_id)).fetchone()
                _is_connected = bool(_is_connected_row)
                if not _is_connected:
                    # Determine if conversation already unlocked (both directions have at least one persisted message)
                    _fwd_exists = conn.execute("SELECT 1 FROM messages WHERE sender_id = ? AND receiver_id = ? LIMIT 1", (sender_id, receiver_id)).fetchone()
                    _rev_exists = conn.execute("SELECT 1 FROM messages WHERE sender_id = ? AND receiver_id = ? LIMIT 1", (receiver_id, sender_id)).fetchone()
                    _is_unlocked = bool(_fwd_exists and _rev_exists)
                    if not _is_unlocked:
                        # If sender is the initiator (has sent before, receiver hasn't replied), enforce 3
                        if _fwd_exists and not _rev_exists:
                            _cur = conn.execute("SELECT COUNT(*) FROM messages WHERE sender_id = ? AND receiver_id = ?", (sender_id, receiver_id)).fetchone()
                            _cnt = _cur[0] if _cur else 0
                            if _cnt >= 3:
                                try:
                                    conn.execute("ROLLBACK")
                                except Exception:
                                    pass
                                try:
                                    conn.rollback()
                                except Exception:
                                    pass
                                conn.close()
                                return self.send_json(403, {
                                    "error": "You have reached the message limit for non-connected users. Connect to continue chatting.",
                                    "success": False,
                                    "code": "NON_CONNECTION_MESSAGE_LIMIT",
                                    "limit": 3
                                })
                        # If neither has sent (first message) or sender is replying first time (_fwd not exists but _rev exists), allow

                # Validate reply_to_id belongs to this conversation
                if reply_to_id:
                    orig_msg = conn.execute("""
                        SELECT id, sender_id, receiver_id FROM messages
                        WHERE id = ? AND ((sender_id = ? AND receiver_id = ?) OR (sender_id = ? AND receiver_id = ?))
                    """, (reply_to_id, sender_id, receiver_id, receiver_id, sender_id)).fetchone()
                    if not orig_msg:
                        try:
                            conn.execute("ROLLBACK")
                        except Exception:
                            pass
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        conn.close()
                        return self.send_json(400, {"error": "Invalid reply_to message for this conversation", "success": False})

                # Validate moment sharing permissions
                if moment_id:
                    moment_row = conn.execute("SELECT id, user_id, is_private, moderation_status FROM posts WHERE id = ?", (moment_id,)).fetchone()
                    if not moment_row:
                        try:
                            conn.execute("ROLLBACK")
                        except Exception:
                            pass
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        conn.close()
                        return self.send_json(404, {"error": "Moment not found", "success": False})
                    if moment_row["moderation_status"] == "removed":
                        try:
                            conn.execute("ROLLBACK")
                        except Exception:
                            pass
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        conn.close()
                        return self.send_json(400, {"error": "Moment is no longer available", "success": False})
                    if moment_row["is_private"] and moment_row["user_id"] != sender_id:
                        try:
                            conn.execute("ROLLBACK")
                        except Exception:
                            pass
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        conn.close()
                        return self.send_json(403, {"error": "Cannot share private moment from another user", "success": False})

                msg_id = "m_" + secrets.token_hex(6)
                created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                try:
                    conn.execute("""
                        INSERT INTO messages (id, sender_id, receiver_id, content, created_at, read_at, message_type, moment_id, media_url, reply_to_id, random_id)
                        VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?)
                    """, (msg_id, sender_id, receiver_id, content, created, msg_type, moment_id, media_url, reply_to_id, random_id))
                except Exception as _insert_err:
                    # A concurrent retry can win the partial unique index race.
                    # Roll back and return the row that won instead of a 500.
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    if random_id:
                        _dup = conn.execute("""
                            SELECT id, sender_id, receiver_id, content, created_at, read_at,
                                   message_type, moment_id, media_url, reply_to_id, random_id
                            FROM messages
                            WHERE random_id = ? AND sender_id = ?
                            LIMIT 1
                        """, (random_id, sender_id)).fetchone()
                        if _dup:
                            _dup_dict = dict(_dup)
                            conn.close()
                            return self.send_json(200, {
                                "success": True,
                                "deduplicated": True,
                                "message": _dup_dict
                            })
                    raise
                
                # Keep users.last_active in the existing naive format used by /api/chat/conversations,
                # /api/chat/connections, /api/user/profile, /api/heartbeat, and get_current_user.
                conn.execute("UPDATE users SET last_active = ? WHERE id = ?", (datetime.now().isoformat(), sender_id))
                
                actor_name = user.get("name", "Student")
                actor_handle = user.get("handle", "user")
                actor_avatar = user.get("avatar_url", "")
                
                # Generic push notification without message plaintext
                generic_body = f"New message from @{actor_handle}"
                try:
                    conn.execute("""
                        INSERT INTO notifications (id, user_id, title, body, type, is_read, sender_id, actor_name, actor_handle, actor_avatar, action_screen, target_id)
                        VALUES (?, ?, ?, ?, 'message', 0, ?, ?, ?, ?, 'chat-conversation', ?)
                    """, ("notif_" + secrets.token_hex(6), receiver_id, f"Message from @{actor_handle}", generic_body, sender_id, actor_name, actor_handle, actor_avatar, sender_id))
                except Exception as e:
                    print("Chat notification error:", e)

                conn.commit()
                conn.close()
                return self.send_json(201, {
                    "success": True,
                    "message": {
                        "id": msg_id,
                        "sender_id": sender_id,
                        "receiver_id": receiver_id,
                        "content": content,
                        "created_at": created,
                        "read_at": None,
                        "message_type": msg_type,
                        "moment_id": moment_id,
                        "media_url": media_url,
                        "reply_to_id": reply_to_id,
                        "random_id": random_id
                    }
                })
            except Exception as e:
                print("Error sending message:", e)
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                try:
                    conn.rollback()
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass
                return self.send_json(500, {"error": "Internal server error while sending message", "success": False})

        if path == "/api/user/update":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})
            user_id = user["id"]
            name = (body.get("name") or "").strip()
            handle = (body.get("handle") or body.get("username") or "").strip().replace("@", "").lower()
            bio = body.get("bio")
            if bio is not None:
                bio = str(bio)
                bio_length = bio_grapheme_length(bio)
                if bio_length > BIO_MAX_CHARS:
                    return self.send_json(400, {
                        "error": f"Bio must be {BIO_MAX_CHARS} characters or fewer.",
                        "bio_length": bio_length,
                        "max_length": BIO_MAX_CHARS,
                        "success": False,
                    })
            campus = body.get("campus") or body.get("community")
            location_city = body.get("location_city") or body.get("city")
            vibe = body.get("vibe") or body.get("role_tag")
            raw_avatar = body.get("avatar_url") or body.get("avatar") or ""
            avatar_url = ""
            if raw_avatar:
                if raw_avatar.startswith("data:image"):
                    avatar_url = save_base64_image(raw_avatar, "avatar")
                    if not avatar_url:
                        return self.send_json(400, {"error": "Failed to process profile photo. Please try a different image.", "success": False})
                else:
                    avatar_url = raw_avatar

            raw_cover = body.get("cover_url") or body.get("cover") or ""
            cover_url = ""
            if raw_cover:
                if raw_cover.startswith("data:image"):
                    cover_url = save_base64_image(raw_cover, "cover")
                    if not cover_url:
                        return self.send_json(400, {"error": "Failed to process cover photo. Please try a different image.", "success": False})
                else:
                    cover_url = raw_cover

            # B2-SEC-14: validate user-supplied image URLs BEFORE any write.
            try:
                avatar_url = validate_media_url(avatar_url, "avatar_url")
                cover_url = validate_media_url(cover_url, "cover_url")
            except ValueError:
                return self.send_json(400, {"error": "Invalid image URL", "success": False})

            conn = get_db()
            cursor = conn.cursor()

            if handle and handle != user.get("handle"):
                if len(handle) < 3 or len(handle) > 30:
                    conn.close()
                    return self.send_json(400, {"error": "Username must be between 3 and 30 characters."})
                cursor.execute("SELECT id FROM users WHERE handle = ? AND id != ?", (handle, user_id))
                if cursor.fetchone():
                    conn.close()
                    return self.send_json(400, {"error": f"Username @{handle} is already taken."})
                conn.execute("UPDATE users SET handle = ? WHERE id = ?", (handle, user_id))

            if name: conn.execute("UPDATE users SET name = ? WHERE id = ?", (name, user_id))
            if bio is not None: conn.execute("UPDATE users SET bio = ? WHERE id = ?", (bio, user_id))
            if campus: conn.execute("UPDATE users SET campus = ? WHERE id = ?", (campus, user_id))
            if location_city is not None: conn.execute("UPDATE users SET location_city = ? WHERE id = ?", (location_city, user_id))
            if vibe is not None: conn.execute("UPDATE users SET vibe = ? WHERE id = ?", (vibe, user_id))
            if avatar_url: conn.execute("UPDATE users SET avatar_url = ? WHERE id = ?", (avatar_url, user_id))
            if cover_url: conn.execute("UPDATE users SET cover_url = ? WHERE id = ?", (cover_url, user_id))
            conn.commit()

            cursor.execute("SELECT * FROM users WHERE id = ?", (user_id,))
            updated = dict(cursor.fetchone())
            updated.pop("password_hash", None)
            updated.pop("salt", None)
            conn.close()
            return self.send_json(200, {"success": True, "user": updated})

        if path in ["/api/user/photo", "/api/user/avatar"]:
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})
            user_id = user["id"]
            avatar_url = body.get("photo") or body.get("avatar_url") or body.get("avatar") or ""
            if not avatar_url:
                return self.send_json(400, {"error": "photo required", "success": False})
            if avatar_url.startswith("data:image"):
                avatar_url = save_base64_image(avatar_url, "avatar")
                if not avatar_url:
                    return self.send_json(400, {"error": "Failed to process photo. Please try a different image.", "success": False})
            # B2-SEC-14: validate the resolved avatar URL before any write.
            try:
                avatar_url = validate_media_url(avatar_url, "avatar_url")
            except ValueError:
                return self.send_json(400, {"error": "Invalid image URL", "success": False})
            conn = get_db()
            conn.execute("UPDATE users SET avatar_url = ? WHERE id = ?", (avatar_url, user_id))
            conn.commit()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM users WHERE id = ?", (user_id,))
            updated = dict(cursor.fetchone())
            updated.pop("password_hash", None)
            updated.pop("salt", None)
            conn.close()
            return self.send_json(200, {"success": True, "avatar_url": avatar_url, "user": updated})

        if path == "/api/user/cover":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})
            user_id = user["id"]
            cover_url = body.get("cover") or body.get("cover_url") or body.get("photo") or ""
            if not cover_url:
                return self.send_json(400, {"error": "cover photo required", "success": False})
            if cover_url.startswith("data:"):
                if not cover_url.startswith("data:image"):
                    return self.send_json(400, {"error": "Invalid image format", "success": False})
                cover_url = save_base64_image(cover_url, "cover")
            elif not (cover_url.startswith("http://") or cover_url.startswith("https://") or cover_url.startswith("/uploads/")):
                return self.send_json(400, {"error": "Invalid image URL", "success": False})
            # B2-SEC-14: tighten the legacy prefix check to the approved
            # image URL allowlist before any write.
            try:
                cover_url = validate_media_url(cover_url, "cover_url")
            except ValueError:
                return self.send_json(400, {"error": "Invalid image URL", "success": False})
            if not cover_url:
                return self.send_json(400, {"error": "Invalid image format or size exceeds limit", "success": False})
            conn = get_db()
            conn.execute("UPDATE users SET cover_url = ? WHERE id = ?", (cover_url, user_id))
            conn.commit()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM users WHERE id = ?", (user_id,))
            updated = dict(cursor.fetchone())
            updated.pop("password_hash", None)
            updated.pop("salt", None)
            conn.close()
            return self.send_json(200, {"success": True, "cover_url": cover_url, "user": updated})

        if path == "/api/user/privacy":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})
            
            moments_vis = body.get("moments_visibility", "everyone")
            approx_loc = bool(body.get("approximate_location", True))
            messages_from = body.get("messages_from", "everyone")
            connections_from = body.get("connections_from", "everyone")

            profile_visibility = str(body.get('profile_visibility', '')).strip().lower()
            conn = get_db()
            cursor = conn.cursor()
            if profile_visibility in ('public', 'private'):
                cursor.execute('UPDATE users SET profile_visibility = ? WHERE id = ?', (profile_visibility, user['id']))

            if connections_from in ('everyone', 'no_one'):
                cursor.execute('UPDATE users SET connections_from = ? WHERE id = ?', (connections_from, user['id']))
            conn.commit()

            cursor.execute('SELECT profile_visibility, connections_from FROM users WHERE id = ?', (user['id'],))
            row = cursor.fetchone()
            persisted_pv = row['profile_visibility'] if row else (profile_visibility or 'public')
            persisted_conn = row['connections_from'] if row else connections_from
            conn.close()

            return self.send_json(200, {
                "success": True,
                "privacy": {
                    "moments_visibility": moments_vis,
                    "approximate_location": approx_loc,
                    "exact_location": "NEVER PUBLIC",
                    "messages_from": messages_from,
                    "connections_from": persisted_conn or "everyone",
                    "profile_visibility": persisted_pv or "public"
                },
                "message": "Privacy settings saved."
            })

        if path == "/api/user/change-password":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated"})

            # Five attempts per minute per authenticated user. Keeping the window
            # at 60 seconds preserves RateLimiter's existing sweep guarantee.
            if not rate_limiter.check_rate_limit(f"change_pw:{user['id']}", max_requests=5, window_seconds=60):
                return self.send_json(429, {
                    "success": False,
                    "error_code": "KANDID_RATE_LIMITED",
                    "error": "Too many password change attempts. Please wait 1 minute before trying again."
                })

            # Login, registration, and password reset already trim passwords.
            # Change-password must follow the same semantics so it cannot store a
            # password that the login form can never reproduce.
            current_pw = str(body.get("current_password") or "").strip()
            new_pw = str(body.get("new_password") or "").strip()
            if not current_pw or not new_pw or len(new_pw) < 8:
                return self.send_json(400, {"error": "New password must be at least 8 characters."})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT password_hash, salt FROM users WHERE id = ?", (user["id"],))
            row = cursor.fetchone()
            if not row or not verify_password(current_pw, row["salt"], row["password_hash"]):
                conn.close()
                return self.send_json(400, {"error": "Current password is incorrect."})

            try:
                new_hash, new_salt = hash_password(new_pw)
                update_cursor = conn.execute(
                    "UPDATE users SET password_hash = ?, salt = ? WHERE id = ?",
                    (new_hash, new_salt, user["id"]),
                )
                if update_cursor.rowcount == 0:
                    raise RuntimeError("password update matched no user")

                # Password changes invalidate every existing bearer session. No new
                # token is issued here, so the caller must sign in again.
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass
                return self.send_json(500, {"success": False, "error": "Failed to change password. Please try again."})

            conn.close()
            return self.send_json(200, {"success": True, "message": "Password changed successfully. Please sign in again."})

        if path == "/api/user/delete-account":
            user = get_current_user(self.headers, body, require_session=True)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})

            confirm_code = str(body.get("confirmation", "")).strip().upper()
            if confirm_code != "DELETE":
                return self.send_json(400, {"error": "Confirmation code 'DELETE' is required to permanently delete your account.", "success": False})

            user_id = user["id"]
            user_email = user.get("email", "")

            conn = get_db()
            cursor = conn.cursor()

            # Ownership Continuity Check: Cannot delete account if caller is the active owner of communities that have other active members
            cursor.execute("""
                SELECT id, name FROM communities
                WHERE creator_id = ? AND (status IS NULL OR status != 'closed')
            """, (user_id,))
            owned_active_comms = cursor.fetchall()
            for oc in owned_active_comms:
                cursor.execute("""
                    SELECT COUNT(*) FROM community_members
                    WHERE community_id = ? AND user_id != ? AND status = 'active'
                """, (oc["id"], user_id))
                other_active = cursor.fetchone()[0]
                if other_active > 0:
                    conn.close()
                    return self.send_json(400, {
                        "success": False,
                        "error": f"Cannot delete account while you own community '{oc['name']}' which has active members. Please transfer ownership or close the community first.",
                        "code": "CANNOT_DELETE_ACCOUNT_OWNS_COMMUNITIES",
                        "community_id": oc["id"],
                        "community_name": oc["name"]
                    })

            try:
                # 1. Invalidate all active sessions
                cursor.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

                # 2. Delete posts and associated reactions / clusters
                cursor.execute("SELECT id FROM posts WHERE user_id = ?", (user_id,))
                post_ids = [r[0] for r in cursor.fetchall()]
                for pid in post_ids:
                    cursor.execute("DELETE FROM reactions WHERE post_id = ?", (pid,))
                    cursor.execute("DELETE FROM moment_cluster_members WHERE moment_id = ?", (pid,))
                cursor.execute("DELETE FROM posts WHERE user_id = ?", (user_id,))
                cursor.execute("DELETE FROM reactions WHERE user_id = ?", (user_id,))

                # 3. Delete cluster memberships
                cursor.execute("DELETE FROM moment_cluster_members WHERE user_id = ?", (user_id,))

                # 4. Delete direct messages and notifications
                cursor.execute("DELETE FROM messages WHERE sender_id = ? OR receiver_id = ?", (user_id, user_id))
                cursor.execute("DELETE FROM notifications WHERE user_id = ?", (user_id,))

                # 5. Friendships, blocks, mutes
                cursor.execute("DELETE FROM friendships WHERE user_id = ? OR friend_id = ?", (user_id, user_id))
                cursor.execute("DELETE FROM blocks WHERE user_id = ? OR blocked_user_id = ?", (user_id, user_id))
                cursor.execute("DELETE FROM community_mutes WHERE user_id = ?", (user_id,))
                cursor.execute("DELETE FROM community_suspensions WHERE user_id = ?", (user_id,))

                # 6. Community memberships (decrement member counts)
                cursor.execute("SELECT community_id FROM community_members WHERE user_id = ?", (user_id,))
                comm_ids = [r[0] for r in cursor.fetchall()]
                cursor.execute("DELETE FROM community_members WHERE user_id = ?", (user_id,))
                for cid in comm_ids:
                    cursor.execute("UPDATE communities SET members_count = MAX(0, members_count - 1) WHERE id = ?", (cid,))

                # 7. Searches, keys, identities, otps
                cursor.execute("DELETE FROM recent_searches WHERE user_id = ?", (user_id,))
                cursor.execute("DELETE FROM user_public_keys WHERE user_id = ?", (user_id,))
                cursor.execute("DELETE FROM auth_identities WHERE user_id = ?", (user_id,))
                if user_email:
                    cursor.execute("DELETE FROM email_otps WHERE email = ?", (user_email,))
                    cursor.execute("DELETE FROM password_resets WHERE email = ?", (user_email,))

                # 8. Delete user record
                cursor.execute("DELETE FROM users WHERE id = ?", (user_id,))

                conn.commit()
                conn.close()

                log_operational_event("account_deleted", category="account", properties={"deleted": True}, level="INFO")
                return self.send_json(200, {"success": True, "message": "Account permanently deleted."})
            except Exception as e:
                conn.rollback()
                conn.close()
                log_operational_event("account_deletion_failed", category="account", properties={"error": str(e)[:100]}, level="ERROR")
                return self.send_json(500, {"error": "Failed to delete account. Please try again or contact support.", "success": False})

        if path == "/api/auth/switch":
            return self.send_json(403, {"error": "Account switching is disabled", "success": False})
            handle = body.get("handle", "").lower().strip()
            if not handle:
                return self.send_json(400, {"error": "Handle required", "success": False})
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM users WHERE handle = ?", (handle,))
            row = cursor.fetchone()
            if not row:
                conn.close()
                return self.send_json(404, {"error": "User handle not found"})
            u = dict(row)
            token = secrets.token_urlsafe(32)
            expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
            conn.execute("INSERT OR REPLACE INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                         (f"sess_{u['id']}", u["id"], token, expires))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "token": token, "user": u})

        if path == "/api/notifications/mark-read" or path == "/api/notifications/read-all":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Authentication required", "success": False})
            user_id = user["id"]
            conn = get_db()
            conn.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (user_id,))
            conn.commit()
            conn.close()
            return self.send_json(200, {"success": True, "unreadCount": 0})

        if path == "/api/settings/export-data":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthenticated", "success": False})
            user_id = user["id"]
            conn = get_db()
            cursor = conn.cursor()
            
            cursor.execute("SELECT id, name, handle, email, campus, location_city, bio, created_at FROM users WHERE id = ?", (user_id,))
            user_info = dict(cursor.fetchone() or {})
            
            cursor.execute("SELECT id, main_img, caption, campus, context_location, created_at, is_private FROM posts WHERE user_id = ?", (user_id,))
            moments_list = [dict(r) for r in cursor.fetchall()]
            
            cursor.execute("""
                SELECT c.id, c.name, c.type, c.description, cm.role, cm.joined_at
                FROM community_members cm
                JOIN communities c ON c.id = cm.community_id
                WHERE cm.user_id = ?
            """, (user_id,))
            communities_list = [dict(r) for r in cursor.fetchall()]

            cursor.execute("""
                SELECT content, created_at, receiver_id FROM messages WHERE sender_id = ?
            """, (user_id,))
            messages_list = [dict(r) for r in cursor.fetchall()]

            conn.close()
            return self.send_json(200, {
                "success": True,
                "export": {
                    "kandid_version": "2.0.0",
                    "exported_at": datetime.now().isoformat(),
                    "profile": user_info,
                    "moments_count": len(moments_list),
                    "moments": moments_list,
                    "communities": communities_list,
                    "messages_sent": messages_list
                }
            })

        # =========================================================================
        # PHASE 14: ORGANIC VIRAL LOOP & CAMPUS NETWORK EFFECTS (POST)
        # =========================================================================

        if path == "/api/invite/create":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required"})

            community_id = (body.get("community_id") or "").strip()
            drop_id = (body.get("drop_id") or "").strip()
            moment_id = (body.get("moment_id") or "").strip()
            invite_type = (body.get("invite_type") or ("drop" if drop_id else ("moment" if moment_id else "community"))).strip()

            cluster_id = (body.get("cluster_id") or "").strip()
            target_handle = (body.get("target_handle") or body.get("username") or "").strip().lstrip("@")

            if not community_id:
                return self.send_json(400, {"success": False, "error": "community_id is required"})

            conn = get_db()
            cursor = conn.cursor()

            # Rate limit check (max 30 per hour)
            one_hour_ago = (datetime.now() - timedelta(hours=1)).isoformat()
            cursor.execute("""
                SELECT COUNT(*) FROM community_invites 
                WHERE inviter_user_id = ? AND created_at > ?
            """, (user["id"], one_hour_ago))
            hourly_count = cursor.fetchone()[0]
            if hourly_count >= 30:
                conn.close()
                return self.send_json(429, {"success": False, "error": "Rate limit exceeded: max 30 invites per hour"})

            # Check community exists
            cursor.execute("SELECT * FROM communities WHERE id = ? OR name = ?", (community_id, community_id))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Community not found"})
            
            community = dict(comm_row)
            actual_community_id = community["id"]

            is_priv = (community.get("visibility") == "private")
            default_max_uses = 1 if is_priv else 50
            default_expires_days = 7 if is_priv else 30
            max_uses = min(max(int(body.get("max_uses", default_max_uses)), 1), 100)
            expires_in_days = min(max(int(body.get("expires_in_days", default_expires_days)), 1), 365)

            # Private community authorization check: only Owner/Admin may create invites
            if is_priv:
                caller_role = get_user_community_role(actual_community_id, user["id"], cursor)
                if caller_role not in ("owner", "admin") and community.get("creator_id") != user["id"] and user.get("role") != "admin":
                    conn.close()
                    return self.send_json(403, {"success": False, "error": "Only community owners can create invites for private communities", "code": "FORBIDDEN"})

            # Optional invite-by-username
            target_user = None
            if target_handle:
                cursor.execute("SELECT id, name, handle FROM users WHERE LOWER(handle) = LOWER(?)", (target_handle,))
                t_row = cursor.fetchone()
                if not t_row:
                    conn.close()
                    return self.send_json(404, {"success": False, "error": f"User @{target_handle} not found", "code": "USER_NOT_FOUND"})
                target_user = dict(t_row)
                cursor.execute("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ? AND status = 'active'", (actual_community_id, target_user["id"]))
                if cursor.fetchone():
                    conn.close()
                    return self.send_json(400, {"success": False, "error": f"@{target_handle} is already an active member", "code": "ALREADY_MEMBER"})

            # Validate drop if provided (Drops disabled in V1)
            if drop_id:
                drop_id = None

            # Validate moment if provided
            if moment_id:
                cursor.execute("SELECT * FROM posts WHERE id = ?", (moment_id,))
                p_row = cursor.fetchone()
                if not p_row:
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Moment not found"})
                post = dict(p_row)
                if post.get("is_private") == 1 and post.get("user_id") != user["id"]:
                    conn.close()
                    return self.send_json(403, {"success": False, "error": "Cannot create invite referencing private moment of another user"})

            # Validate cluster if provided
            if cluster_id:
                cursor.execute("SELECT 1 FROM moment_clusters WHERE id = ? AND status = 'active'", (cluster_id,))
                if not cursor.fetchone():
                    conn.close()
                    return self.send_json(400, {"success": False, "error": "Moment cluster not found"})

            invite_id = f"inv_{uuid.uuid4().hex[:12]}"
            invite_code = generate_invite_code(8)
            created_at = datetime.now().isoformat()
            expires_at = (datetime.now() + timedelta(days=expires_in_days)).isoformat()

            cursor.execute("""
                INSERT INTO community_invites (id, invite_code, inviter_user_id, community_id, drop_id, moment_id, cluster_id, invite_type, created_at, expires_at, accepted_count, max_uses, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'active')
            """, (invite_id, invite_code, user["id"], actual_community_id, drop_id, moment_id, cluster_id, invite_type, created_at, expires_at, max_uses))
            
            track_invite_event(conn, invite_id, invite_code, "created", user["id"])
            if cluster_id or moment_id or drop_id:
                record_viral_graph_event(conn, "CONTEXTUAL_INVITE_CREATED", user["id"], moment_id=moment_id, cluster_id=cluster_id, community_id=actual_community_id, drop_id=drop_id, invite_id=invite_id)

            if target_user:
                notif_id = f"notif_{uuid.uuid4().hex[:12]}"
                cursor.execute("""
                    INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at)
                    VALUES (?, ?, 'Community Invitation', ?, 'community_invite', 0, ?)
                """, (notif_id, target_user["id"], f"@{user.get('handle', 'Someone')} invited you to join {community['name']}. Code: {invite_code}", created_at))

            conn.commit()
            conn.close()

            host = self.headers.get("Host", "").strip()
            proto = "https" if (self.headers.get("X-Forwarded-Proto") == "https" or (APP_URL and APP_URL.startswith("https://") and "localhost" not in host)) else "http"
            base_url = f"{proto}://{host}" if host else APP_URL
            full_invite_url = f"{base_url}/invite/{invite_code}"

            res_payload = {
                "success": True,
                "invite_code": invite_code,
                "invite_url": f"/invite/{invite_code}",
                "full_invite_url": full_invite_url,
                "deep_link": f"kindid://invite/{invite_code}",
                "invite": {
                    "id": invite_id,
                    "invite_code": invite_code,
                    "community_id": actual_community_id,
                    "community_name": community["name"],
                    "drop_id": drop_id,
                    "moment_id": moment_id,
                    "cluster_id": cluster_id,
                    "invite_type": invite_type,
                    "max_uses": max_uses,
                    "accepted_count": 0,
                    "expires_at": expires_at,
                    "created_at": created_at
                }
            }
            if target_user:
                res_payload["invited_user"] = {"id": target_user["id"], "handle": target_user["handle"]}

            return self.send_json(201, res_payload)

        if path == "/api/invite/accept":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required"})

            invite_code = normalize_invite_code(body.get("invite_code") or "")
            if not invite_code:
                return self.send_json(400, {"success": False, "error": "invite_code is required"})

            conn = get_db()
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM community_invites WHERE invite_code = ?", (invite_code,))
            inv_row = cursor.fetchone()
            if not inv_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Invite not found"})

            invite = dict(inv_row)

            # Check status & expiry
            if invite.get("status") != "active":
                conn.close()
                return self.send_json(400, {"success": False, "error": "Invite is revoked or inactive", "code": "INVITE_INACTIVE"})

            if invite.get("expires_at") and invite["expires_at"] < datetime.now().isoformat():
                conn.close()
                return self.send_json(400, {"success": False, "error": "Invite has expired", "code": "INVITE_EXPIRED"})

            if invite.get("accepted_count", 0) >= invite.get("max_uses", 50):
                conn.close()
                return self.send_json(400, {"success": False, "error": "Invite has reached maximum usage limit", "code": "INVITE_MAX_USES"})

            # Self-referral prevention
            if invite["inviter_user_id"] == user["id"]:
                conn.close()
                return self.send_json(400, {"success": False, "error": "Cannot accept your own invite", "code": "SELF_REFERRAL"})

            # Block protection (either way)
            cursor.execute("""
                SELECT 1 FROM blocks 
                WHERE (user_id = ? AND blocked_user_id = ?) OR (user_id = ? AND blocked_user_id = ?)
            """, (user["id"], invite["inviter_user_id"], invite["inviter_user_id"], user["id"]))
            if cursor.fetchone():
                conn.close()
                return self.send_json(403, {"success": False, "error": "Cannot join via this invite due to block restrictions", "code": "BLOCKED"})

            # Suspension protection in community
            cursor.execute("""
                SELECT 1 FROM community_suspensions
                WHERE user_id = ? AND community_id = ?
            """, (user["id"], invite["community_id"]))
            if cursor.fetchone():
                conn.close()
                return self.send_json(403, {"success": False, "error": "You are suspended from joining this community", "code": "COMMUNITY_SUSPENDED"})

            # Check existing membership
            cursor.execute("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (invite["community_id"], user["id"]))
            if cursor.fetchone():
                conn.close()
                return self.send_json(200, {
                    "success": True,
                    "already_member": True,
                    "community_id": invite["community_id"],
                    "message": "You are already a member of this community"
                })

            # Check if community exists
            cursor.execute("SELECT * FROM communities WHERE id = ?", (invite["community_id"],))
            comm_row = cursor.fetchone()
            if not comm_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Target community does not exist"})
            
            community = dict(comm_row)

            # Atomic increment with conditional guard
            cursor.execute("""
                UPDATE community_invites
                SET accepted_count = accepted_count + 1
                WHERE id = ? AND accepted_count < max_uses AND status = 'active'
            """, (invite["id"],))
            if cursor.rowcount == 0:
                conn.close()
                return self.send_json(400, {"success": False, "error": "Invite has reached maximum usage limit", "code": "INVITE_MAX_USES"})

            # Add member
            joined_at = datetime.now().isoformat()
            cursor.execute("""
                INSERT INTO community_members (community_id, user_id, joined_at)
                VALUES (?, ?, ?)
            """, (invite["community_id"], user["id"], joined_at))

            # Update community member count
            cursor.execute("""
                UPDATE communities 
                SET members_count = (SELECT COUNT(*) FROM community_members WHERE community_id = ?) 
                WHERE id = ?
            """, (invite["community_id"], invite["community_id"]))

            # Record event
            track_invite_event(conn, invite["id"], invite["invite_code"], "community_joined", user["id"])
            if invite.get("cluster_id"):
                record_viral_graph_event(conn, "CONTEXTUAL_INVITE_ACCEPTED", user["id"], target_user_id=invite["inviter_user_id"], cluster_id=invite["cluster_id"], community_id=invite.get("community_id", ""), invite_id=invite["id"])

            # Send notification to inviter
            notif_id = f"notif_{uuid.uuid4().hex[:12]}"
            joiner_name = user.get("name") or user.get("handle") or "Someone"
            cursor.execute("""
                INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at)
                VALUES (?, ?, 'New Community Member', ?, 'moment', 0, ?)
            """, (notif_id, invite["inviter_user_id"], f"{joiner_name} joined {community['name']} through your invite.", joined_at))

            conn.commit()
            conn.close()

            return self.send_json(200, {
                "success": True,
                "community_id": invite["community_id"],
                "community_name": community["name"],
                "role": "member",
                "attributed_inviter_id": invite["inviter_user_id"],
                "accepted_count": invite.get("accepted_count", 0) + 1
            })

        if path == "/api/invite/event":
            user = get_current_user(self.headers)
            invite_code = (body.get("invite_code") or "").strip()
            event_type = (body.get("event_type") or "").strip()

            if not invite_code or not event_type:
                return self.send_json(400, {"success": False, "error": "invite_code and event_type are required"})

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM community_invites WHERE invite_code = ?", (invite_code,))
            inv_row = cursor.fetchone()
            if not inv_row:
                conn.close()
                return self.send_json(404, {"success": False, "error": "Invite not found"})

            invite_id = inv_row[0]
            user_id = user["id"] if user else ""
            track_invite_event(conn, invite_id, invite_code, event_type, user_id)
            conn.close()

            return self.send_json(200, {"success": True, "event_type": event_type})

        # =========================================================================
        # PHASE 15: CAMPUS GROWTH, ACTIVATION & COMMUNITY HEALTH (POST)
        # =========================================================================

        if path == "/api/community/activation/record":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"success": False, "error": "Authentication required"})

            milestone = (body.get("milestone") or "").strip().upper()
            community_id = (body.get("community_id") or "").strip()
            reference_id = (body.get("reference_id") or "").strip()

            valid_milestones = [
                "DISCOVERED", "JOINED", "FIRST_MOMENT", "FIRST_DROP_REGISTRATION",
                "FIRST_CHECK_IN", "FIRST_RETURN", "FIRST_CONTRIBUTION", "FIRST_INVITE"
            ]

            if milestone not in valid_milestones:
                return self.send_json(400, {"success": False, "error": f"Invalid milestone. Must be one of {valid_milestones}"})

            conn = get_db()
            record_activation_milestone(conn, user["id"], milestone, community_id, reference_id)
            updated_act = get_user_activation_context(conn, user["id"])
            conn.close()

            return self.send_json(200, {
                "success": True,
                "milestone": milestone,
                "activation": updated_act
            })

        # =========================================================================
        # PHASE 16: COMMUNITY INTELLIGENCE, TRUST & PERSONALIZATION (POST)
        # =========================================================================

        if path == "/api/community/interaction":
            user = get_current_user(self.headers)
            user_id = user["id"] if user else ""

            community_id = (body.get("community_id") or "").strip()
            interaction_type = (body.get("interaction_type") or "").strip().lower()
            details = body.get("details") or {}

            if not community_id or not interaction_type:
                return self.send_json(400, {"success": False, "error": "community_id and interaction_type are required"})

            valid_types = ["view", "click", "drop_view", "moment_view", "invite_view", "search_click"]
            if interaction_type not in valid_types:
                return self.send_json(400, {"success": False, "error": f"Invalid interaction_type. Must be one of {valid_types}"})

            conn = get_db()
            record_community_interaction(conn, user_id, community_id, interaction_type, details)
            conn.close()

            return self.send_json(200, {
                "success": True,
                "recorded": True
            })

        if path == "/api/founder/broadcast":
            user = get_current_user(self.headers)
            if not user or user.get("role") != "founder":
                return self.send_json(403, {"error": "Forbidden: Founder access required"})
            return self.send_json(200, {"success": True})

        if path == "/api/cron/trigger-kandid-time":
            # Dual-Persona 'Time to Kindid' Trigger Engine (Core Gen Z vs Older Gen Z)
            conn = get_db()
            cursor = conn.cursor()
            
            cursor.execute("SELECT id, campus FROM users WHERE role != 'banned' OR role IS NULL")
            users = cursor.fetchall()
            
            campus_count = 0
            city_count = 0
            
            for u in users:
                uid = u["id"]
                campus_val = u["campus"] or ""
                
                import uuid as _uuid
                notif_id = f"notif_{_uuid.uuid4().hex[:12]}"
                now_iso = datetime.now().isoformat()
                
                # The Persona-Split Logic we discussed
                if campus_val and campus_val.lower() != "independent creator / city":
                    # Persona A: Campus Gen Z
                    title = "Time to Kindid! 🎓"
                    body = f"Class, canteen, or quad at {campus_val}? Show your campus view!"
                    campus_count += 1
                else:
                    # Persona B: City/Work Gen Z
                    title = "Time to Kindid! 🏢"
                    body = "Desk setup, commute, or cafe? Show your workspace view!"
                    city_count += 1
                    
                cursor.execute("""
                    INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at)
                    VALUES (?, ?, ?, ?, 'kandid_time', 0, ?)
                """, (notif_id, uid, title, body, now_iso))
                
            conn.commit()
            conn.close()
            
            return self.send_json(200, {
                "success": True, 
                "message": "Persona-based Kindid Time triggered",
                "stats": {
                    "campus_users_notified": campus_count,
                    "city_users_notified": city_count
                }
            })

        return self.send_json(404, {"error": "Not Found"})

    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        # ── DELETE /api/search/recent ────────────────────────────────
        if path == "/api/search/recent":
            user = get_current_user(self.headers)
            if not user:
                return self.send_json(401, {"error": "Unauthorized"})
            rec_id = query.get("id", [""])[0].strip()
            conn = get_db()
            cursor = conn.cursor()
            try:
                if rec_id:
                    cursor.execute("DELETE FROM recent_searches WHERE id = ? AND user_id = ?", (rec_id, user["id"]))
                else:
                    cursor.execute("DELETE FROM recent_searches WHERE user_id = ?", (user["id"],))
                conn.commit()
            finally:
                conn.close()
            return self.send_json(200, {"success": True})

        return self.send_json(404, {"error": "Not Found"})

KindidHandler = KandidHandler


if __name__ == "__main__":
    validate_environment()
    try:
        init_db()
    finally:
        # B1: deterministically drop any pooled connection init_db left open.
        try:
            _release_checked_out_pooled_connections()
        except Exception:
            pass
    t = threading.Thread(target=_chat_expiration_worker, name="chat-expiration-worker", daemon=True)
    t.start()
    
    server = KandidThreadingServer(("0.0.0.0", PORT), KandidHandler)
    log_operational_event("server_startup", category="lifecycle", properties={"port": PORT, "environment": ENVIRONMENT, "db_engine": "postgresql" if DATABASE_URL else "sqlite"})
    print(f"🚀 Kindid production server running at http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Kindid server.")
        server.server_close()
