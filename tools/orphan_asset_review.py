#!/usr/bin/env python3
"""
Kindid — grouped orphan-asset review queue (READ-ONLY companion, local only).

Phase 2 of the orphan-asset workflow: humans review `stale_candidate` assets
one by one and export a versioned manifest. Nothing here deletes assets, calls
Cloudinary, touches the application database, or approves anything
automatically.

It deliberately REUSES the existing reporter for all classification:
`tools/orphan_asset_report.py` supplies the read-only connections, the
classifier, the URL matching rules and the report schema. There is no second
classifier in this file.

What it does
------------
  preview    group stale_candidate assets by publish_attempt_id, list the
             ambiguous investigation section and the excluded counts
  show       print one group's full evidence
  decide     record one asset-level decision after a FRESH validation run
  export     re-validate and write a versioned, digest-sealed JSON manifest
  validate   check a manifest's structure and integrity digest

Decisions are stored as local review artifacts (JSON), never in the app DB.

Exit codes: 0 ok, 2 database/artifact error, 3 ledger table missing,
4 refused (stale/ineligible/changed metadata), 5 malformed or tampered
manifest, 6 usage error.

Usage
-----
  python3 tools/orphan_asset_review.py preview
  python3 tools/orphan_asset_review.py show --attempt pubatt_abcd1234
  python3 tools/orphan_asset_review.py decide ma_1a2b3c4d \\
      --decision approved_for_future_cleanup --reviewer alice
  python3 tools/orphan_asset_review.py export --reviewer alice --out review.json
  python3 tools/orphan_asset_review.py validate review.json
"""

import argparse
import hashlib
import hmac
import importlib.util
import json
import math
import os
import re
import sys
from datetime import datetime
from urllib.parse import urlsplit

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
REPORTER_PATH = os.path.join(TOOL_DIR, "orphan_asset_report.py")
DEFAULT_STATE_PATH = os.path.join(TOOL_DIR, "review-artifacts", "orphan_review_state.json")

MANIFEST_FORMAT_VERSION = 1
STATE_FORMAT_VERSION = 1
APPROVAL_SCOPE = "future_cleanup_review_only"
DECISIONS = ("approved_for_future_cleanup", "rejected", "needs_investigation")
APPROVABLE_CLASSIFICATION = "stale_candidate"
ELIGIBLE_REVIEW_CLASSIFICATIONS = ("stale_candidate", "ambiguous")

MANIFEST_CANONICALIZATION = "json.dumps(excluding 'integrity', sort_keys=True, separators=(',',':'))"
MANIFEST_TOP_LEVEL_FIELDS = (
    "manifest_format_version",
    "approval_scope",
    "immediate_deletion_authorized",
    "deletion_performed",
    "notice",
    "created_at",
    "reviewer",
    "source_report",
    "counts",
    "approved",
    "rejected",
    "needs_investigation",
    "integrity",
)
MANIFEST_SECTIONS = (
    ("approved", "approved_for_future_cleanup"),
    ("rejected", "rejected"),
    ("needs_investigation", "needs_investigation"),
)
MANIFEST_RECORD_FIELDS = (
    "ledger_id",
    "public_id",
    "resource_type",
    "publish_attempt_id",
    "client_post_id",
    "decision",
    "reviewer",
    "decided_at",
    "classification",
    "evidence",
)
MANIFEST_RESOURCE_TYPES = ("image", "video", "raw")
MANIFEST_COUNT_KEYS = ("approved", "rejected", "needs_investigation")
UTC_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_UTC_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _load_reporter():
    spec = importlib.util.spec_from_file_location("orphan_asset_report", REPORTER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


R = _load_reporter()

# Single source of truth for classifications: the reporter's own list.
SUPPORTED_CLASSIFICATIONS = tuple(R.CLASSIFICATIONS)


class ReviewError(Exception):
    def __init__(self, message, exit_code=2):
        super().__init__(message)
        self.exit_code = exit_code


# ---------------------------------------------------------------------------
# Canonical JSON + digests
# ---------------------------------------------------------------------------
def canonical_json(payload):
    """Deterministic JSON: sorted keys, compact separators, UTF-8 text."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(payload):
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def manifest_digest(manifest):
    body = {key: value for key, value in manifest.items() if key != "integrity"}
    return sha256_hex(body)


# ---------------------------------------------------------------------------
# Read-only reader (delegates to the reporter)
# ---------------------------------------------------------------------------
def open_reader(db_file=None, database_url=None, driver="auto"):
    database_url = R.resolve_database_url(database_url)
    if database_url:
        conn, label = R._connect_postgres_readonly(
            database_url, None if driver in (None, "auto") else driver
        )
        return conn, label, True
    conn, label = R._connect_sqlite_readonly(R.resolve_db_file(db_file))
    return conn, label, False


def fresh_report(db_file=None, database_url=None, driver="auto", min_age_hours=None, now=None):
    """Run the EXISTING reporter against the live database (read-only)."""
    min_age = R.DEFAULT_MIN_AGE_HOURS if min_age_hours is None else float(min_age_hours)
    conn, label, is_postgres = open_reader(db_file, database_url, driver)
    try:
        return R.build_report(conn, label, is_postgres, min_age, now=now)
    except R.ReportError as exc:
        raise ReviewError(str(exc), exc.exit_code)
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Local review artifacts
# ---------------------------------------------------------------------------
def load_state(path):
    if not os.path.exists(path):
        return {"format_version": STATE_FORMAT_VERSION, "decisions": {}}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception as exc:
        raise ReviewError("review state file is unreadable: %s" % exc, 2)
    if not isinstance(payload, dict) or payload.get("format_version") != STATE_FORMAT_VERSION:
        raise ReviewError("review state file has an unsupported format", 2)
    decisions = payload.get("decisions")
    if not isinstance(decisions, dict):
        raise ReviewError("review state file is malformed (decisions)", 2)
    expected = payload.get("state_digest")
    if expected != sha256_hex({"format_version": STATE_FORMAT_VERSION, "decisions": decisions}):
        raise ReviewError("review state file failed its integrity check (tampered?)", 2)
    return payload


def save_state(path, decisions):
    payload = {
        "format_version": STATE_FORMAT_VERSION,
        "decisions": decisions,
        "state_digest": sha256_hex({"format_version": STATE_FORMAT_VERSION, "decisions": decisions}),
    }
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)
    return payload


# ---------------------------------------------------------------------------
# Queue construction (no independent classification)
# ---------------------------------------------------------------------------
def build_queue(report, decisions=None, state=None):
    decisions = decisions if decisions is not None else (state or {}).get("decisions", {})
    assets = report.get("assets", [])
    groups = {}
    investigation = []
    excluded = []
    counts = {
        "eligible": 0,
        "approved": 0,
        "rejected": 0,
        "needs_investigation": 0,
        "excluded": 0,
    }

    for asset in assets:
        classification = asset.get("classification")
        ledger_id = asset.get("ledger_id")
        decision = decisions.get(ledger_id, {}).get("decision", "")
        if classification == "stale_candidate":
            counts["eligible"] += 1
        elif classification == "ambiguous":
            investigation.append(dict(asset))
        else:
            counts["excluded"] += 1
            excluded.append(dict(asset))

        if decision == "approved_for_future_cleanup":
            counts["approved"] += 1
        elif decision == "rejected":
            counts["rejected"] += 1
        elif decision == "needs_investigation":
            counts["needs_investigation"] += 1

        if classification != "stale_candidate":
            continue
        attempt = asset.get("publish_attempt_id") or "(unknown)"
        group = groups.setdefault(
            attempt,
            {
                "publish_attempt_id": attempt,
                "user_ids": set(),
                "client_post_ids": set(),
                "asset_types": set(),
                "resource_types": set(),
                "post_ids": set(),
                "assets": [],
            },
        )
        group["user_ids"].add(asset.get("user_id") or "")
        if asset.get("client_post_id"):
            group["client_post_ids"].add(asset["client_post_id"])
        group["asset_types"].add(asset.get("asset_type") or "other")
        group["resource_types"].add(asset.get("resource_type") or "")
        if asset.get("post_id"):
            group["post_ids"].add(asset["post_id"])
        group["assets"].append(dict(asset))

    # Winning-attempt context per client key, from the same fresh report.
    winner_by_client = {}
    for asset in assets:
        if asset.get("classification") == "referenced" and asset.get("client_post_id"):
            winner_by_client.setdefault(
                (asset.get("user_id"), asset.get("client_post_id")), asset.get("publish_attempt_id")
            )

    grouped = []
    for attempt, group in groups.items():
        winning_attempts = sorted(
            {
                winner_by_client.get((asset.get("user_id"), asset.get("client_post_id")), "")
                for asset in group["assets"]
            }
            - {""}
        )
        grouped.append(
            {
                "publish_attempt_id": attempt,
                "user_ids": sorted(group["user_ids"]),
                "client_post_ids": sorted(group["client_post_ids"]),
                "asset_count": len(group["assets"]),
                "asset_types": sorted(group["asset_types"]),
                "resource_types": sorted(group["resource_types"]),
                "post_ids": sorted(group["post_ids"]),
                "winning_attempt_ids": winning_attempts,
                "classifications": sorted({a.get("classification") for a in group["assets"]}),
                "assets": group["assets"],
            }
        )
    grouped.sort(key=lambda g: (g["publish_attempt_id"] == "(unknown)", g["publish_attempt_id"]))

    return {
        "generated_at": report.get("generated_at"),
        "source": report.get("source"),
        "min_age_hours": report.get("min_age_hours"),
        "report_digest": sha256_hex(report),
        "counts": counts,
        "groups": grouped,
        "investigation": investigation,
        "excluded": excluded,
    }


def render_queue(queue):
    counts = queue["counts"]
    lines = ["Kindid orphan-asset review queue (READ-ONLY)"]
    lines.append("  source:    %s" % queue["source"])
    lines.append("  generated: %s" % queue["generated_at"])
    lines.append("  min age:   %.2fh" % queue["min_age_hours"])
    lines.append("")
    lines.append("Counts")
    lines.append("  eligible (stale_candidate) : %d" % counts["eligible"])
    lines.append("  approved                   : %d" % counts["approved"])
    lines.append("  rejected                   : %d" % counts["rejected"])
    lines.append("  needs investigation        : %d" % counts["needs_investigation"])
    lines.append("  excluded (referenced/recent): %d" % counts["excluded"])
    lines.append("")
    if not queue["groups"]:
        lines.append("No stale candidates: the approval queue is empty.")
    for group in queue["groups"]:
        lines.append("Group %s  assets=%d" % (group["publish_attempt_id"], group["asset_count"]))
        lines.append("  users=%s client_post_ids=%s" % (
            ", ".join(group["user_ids"]) or "-",
            ", ".join(group["client_post_ids"]) or "-",
        ))
        lines.append("  types=%s resources=%s" % (
            ", ".join(group["asset_types"]) or "-",
            ", ".join(group["resource_types"]) or "-",
        ))
        lines.append("  posts=%s winning_attempts=%s" % (
            ", ".join(group["post_ids"]) or "-",
            ", ".join(group["winning_attempt_ids"]) or "-",
        ))
        for asset in group["assets"]:
            lines.append("    %s  %-6s %-6s bytes=%s public_id=%s" % (
                asset["ledger_id"], asset["asset_type"], asset["resource_type"],
                asset.get("bytes", 0), asset.get("public_id") or "-",
            ))
            lines.append("      url=%s" % (asset.get("delivery_url") or "-"))
    if queue["investigation"]:
        lines.append("")
        lines.append("Investigation section (ambiguous: NEVER approvable) - %d" % len(queue["investigation"]))
        for asset in queue["investigation"]:
            lines.append("  %s  %s" % (asset["ledger_id"], "; ".join(asset.get("evidence") or [])))
    if queue["excluded"]:
        lines.append("")
        lines.append("Excluded (referenced/recent) - %d" % len(queue["excluded"]))
        for asset in queue["excluded"]:
            lines.append("  %s  %s" % (asset["ledger_id"], asset["classification"]))
    lines.append("")
    lines.append("Per-asset decisions only: a group is never approved as a whole.")
    lines.append("No deletion, no Cloudinary call, no database write was performed.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Decisions with fresh validation
# ---------------------------------------------------------------------------
def _asset_index(report):
    return {asset.get("ledger_id"): asset for asset in report.get("assets", [])}


def _eligible_for_decision(asset, decision):
    if decision == "approved_for_future_cleanup":
        return asset.get("classification") == APPROVABLE_CLASSIFICATION
    return asset.get("classification") in ELIGIBLE_REVIEW_CLASSIFICATIONS


def decide(
    ledger_id,
    decision,
    reviewer,
    report,
    decisions,
    now=None,
):
    """Validate against a FRESH report and record one asset-level decision."""
    if decision not in DECISIONS:
        raise ReviewError("unknown decision %r" % (decision,), 6)
    reviewer = (reviewer or "").strip()
    if not reviewer or "\n" in reviewer or len(reviewer) > 120:
        raise ReviewError("a reviewer identifier is required (1-120 chars, single line)", 6)

    asset = _asset_index(report).get(ledger_id)
    if not asset:
        raise ReviewError(
            "asset %s is not in the current ledger report; refusing to record a decision" % ledger_id, 4
        )

    previous = decisions.get(ledger_id)
    if previous:
        if previous.get("public_id") != asset.get("public_id"):
            raise ReviewError(
                "asset %s public_id changed since the previous decision; needs investigation" % ledger_id, 4
            )
        if previous.get("resource_type") != asset.get("resource_type"):
            raise ReviewError(
                "asset %s resource_type changed since the previous decision; needs investigation" % ledger_id, 4
            )

    if not _eligible_for_decision(asset, decision):
        raise ReviewError(
            "asset %s is classified %r; only %s assets can be approved"
            % (ledger_id, asset.get("classification"), APPROVABLE_CLASSIFICATION), 4
        )

    if previous and previous.get("decision") == decision:
        return {"already_recorded": True, "record": previous}

    now = now or datetime.utcnow()
    record = {
        "ledger_id": ledger_id,
        "public_id": asset.get("public_id") or "",
        "resource_type": asset.get("resource_type") or "",
        "asset_type": asset.get("asset_type") or "",
        "publish_attempt_id": asset.get("publish_attempt_id") or "",
        "client_post_id": asset.get("client_post_id") or "",
        "post_id": asset.get("post_id") or "",
        "delivery_url": asset.get("delivery_url") or "",
        "created_at": asset.get("created_at") or "",
        "bytes": asset.get("bytes", 0),
        "classification": asset.get("classification"),
        "evidence": list(asset.get("evidence") or []),
        "decision": decision,
        "reviewer": reviewer,
        "decided_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    decisions[ledger_id] = record
    return {"already_recorded": False, "record": record}


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------
def build_manifest(report, queue, decisions, reviewer, min_age_hours=None, now=None):
    reviewer = (reviewer or "").strip()
    if not reviewer:
        raise ReviewError("a reviewer identifier is required for the manifest", 6)
    now = now or datetime.utcnow()
    index = _asset_index(report)

    approved, rejected, investigating, problems = [], [], [], []
    for ledger_id, record in sorted(decisions.items()):
        asset = index.get(ledger_id)
        if record.get("decision") == "approved_for_future_cleanup":
            if not asset:
                problems.append("%s: no longer present in the ledger report" % ledger_id)
                continue
            if asset.get("classification") != APPROVABLE_CLASSIFICATION:
                problems.append(
                    "%s: classification changed to %r" % (ledger_id, asset.get("classification"))
                )
                continue
            if asset.get("public_id") != record.get("public_id"):
                problems.append("%s: public_id changed" % ledger_id)
                continue
            if asset.get("resource_type") != record.get("resource_type"):
                problems.append("%s: resource_type changed" % ledger_id)
                continue
            approved.append(record)
        elif record.get("decision") == "rejected":
            rejected.append(record)
        elif record.get("decision") == "needs_investigation":
            investigating.append(record)

    if problems:
        raise ReviewError(
            "refusing to export: approval evidence is stale (%s)" % "; ".join(problems), 4
        )

    manifest = {
        "manifest_format_version": MANIFEST_FORMAT_VERSION,
        "approval_scope": APPROVAL_SCOPE,
        "immediate_deletion_authorized": False,
        "deletion_performed": False,
        "notice": (
            "Approval authorizes FUTURE cleanup review only. It does not authorize immediate "
            "deletion of any asset, and the integrity digest is not a digital signature or "
            "proof of reviewer identity."
        ),
        "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reviewer": reviewer,
        "source_report": {
            "digest": queue["report_digest"],
            "generated_at": report.get("generated_at"),
            "source": report.get("source"),
            "min_age_hours": float(
                report.get("min_age_hours") if min_age_hours is None else min_age_hours
            ),
        },
        "counts": {
            "approved": len(approved),
            "rejected": len(rejected),
            "needs_investigation": len(investigating),
        },
        "approved": approved,
        "rejected": rejected,
        "needs_investigation": investigating,
        "integrity": {
            "algorithm": "sha256",
            "canonicalization": MANIFEST_CANONICALIZATION,
        },
    }
    manifest["integrity"]["digest"] = manifest_digest(manifest)
    problems = validate_manifest(manifest)
    if problems:
        raise ReviewError(
            "refusing to export: manifest failed semantic validation (%s)"
            % "; ".join(problems[:5]),
            4,
        )
    return manifest


def _is_text(value):
    return isinstance(value, str)


def _is_nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def _is_trimmed_text(value):
    return isinstance(value, str) and value == value.strip() and bool(value)


def _is_hex_digest(value):
    return isinstance(value, str) and bool(_HEX_DIGEST_RE.match(value))


def _is_integer(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_utc_timestamp(value):
    if not isinstance(value, str) or not _UTC_TIMESTAMP_RE.match(value):
        return False
    try:
        datetime.strptime(value, UTC_TIMESTAMP_FORMAT)
    except ValueError:
        return False
    return True


def _validate_manifest_record(section, decision, record, problems):
    """Strict per-record checks. `section` is the key the record came from."""
    if not isinstance(record, dict):
        problems.append("%s entry is not an object" % section)
        return
    ledger_id = record.get("ledger_id")
    label = "%s entry %r" % (section, ledger_id if isinstance(ledger_id, str) else "?")
    for field in MANIFEST_RECORD_FIELDS:
        if field not in record:
            problems.append("%s is missing %s" % (label, field))
    for field in (
        "ledger_id",
        "public_id",
        "resource_type",
        "publish_attempt_id",
        "decision",
        "classification",
    ):
        if field in record and not _is_nonempty_text(record.get(field)):
            problems.append("%s has an invalid %s" % (label, field))
    if "resource_type" in record and record.get("resource_type") not in MANIFEST_RESOURCE_TYPES:
        problems.append("%s has an unsupported resource_type" % label)
    if "client_post_id" in record:
        value = record.get("client_post_id")
        # client_post_id is nullable in the ledger schema, so an investigation or
        # rejection record may legitimately carry "". An APPROVED record may not:
        # it must be identifiable as one capture.
        if not _is_text(value):
            problems.append("%s has an invalid client_post_id" % label)
        elif section == "approved" and not _is_nonempty_text(value):
            problems.append("%s has an empty client_post_id" % label)
    if "reviewer" in record and not _is_trimmed_text(record.get("reviewer")):
        problems.append("%s has an invalid reviewer" % label)
    if "decided_at" in record and not _is_utc_timestamp(record.get("decided_at")):
        problems.append("%s has an invalid decided_at" % label)
    classification = record.get("classification")
    if "classification" in record and classification not in SUPPORTED_CLASSIFICATIONS:
        problems.append("%s has an unsupported classification" % label)
    if section == "approved" and classification != APPROVABLE_CLASSIFICATION:
        problems.append(
            "%s must be classified %r" % (label, APPROVABLE_CLASSIFICATION)
        )
    if "decision" in record and record.get("decision") != decision:
        problems.append("%s carries the wrong decision" % label)
    if "evidence" in record:
        evidence = record.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            problems.append("%s has an invalid evidence list" % label)
        else:
            for item in evidence:
                if not _is_nonempty_text(item):
                    problems.append("%s has an empty or non-text evidence item" % label)
                    break


def _validate_manifest_source_report(source, problems):
    if not isinstance(source, dict):
        problems.append("source_report must be an object")
        return
    if "digest" not in source or not _is_hex_digest(source.get("digest")):
        problems.append("source_report.digest must be 64 lowercase hexadecimal characters")
    if not _is_utc_timestamp(source.get("generated_at")):
        problems.append("source_report.generated_at must be an ISO-8601 UTC timestamp")
    age = source.get("min_age_hours")
    if not _is_finite_number(age) or age <= 0:
        problems.append("source_report.min_age_hours must be a finite positive number")
    if not _is_nonempty_text(source.get("source")):
        problems.append("source_report.source must be a non-empty string")


def _validate_manifest_counts(counts, section_lengths, problems):
    if not isinstance(counts, dict):
        problems.append("counts must be an object")
        return
    for key in MANIFEST_COUNT_KEYS:
        if key not in counts:
            problems.append("counts is missing %r" % key)
        elif not _is_integer(counts.get(key)) or counts.get(key) < 0:
            problems.append("counts[%r] must be a non-negative integer" % key)
    for key in sorted(set(counts) - set(MANIFEST_COUNT_KEYS)):
        problems.append("counts has an unexpected field %r" % key)
    for key in MANIFEST_COUNT_KEYS:
        if _is_integer(counts.get(key)) and key in section_lengths:
            if counts.get(key) != section_lengths[key]:
                problems.append(
                    "counts[%r] does not match the %s section" % (key, key)
                )


def _validate_manifest_unique(manifest, problems):
    """Duplicate or conflicting asset identity is never silently merged."""
    seen_ids = {}
    seen_assets = {}
    public_id_types = {}
    for section, _decision in MANIFEST_SECTIONS:
        records = manifest.get(section)
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            ledger_id = record.get("ledger_id")
            if _is_nonempty_text(ledger_id):
                if ledger_id in seen_ids:
                    problems.append(
                        "duplicate ledger_id %r (%s and %s)"
                        % (ledger_id, seen_ids[ledger_id], section)
                    )
                else:
                    seen_ids[ledger_id] = section
            public_id = record.get("public_id")
            resource_type = record.get("resource_type")
            if _is_nonempty_text(public_id) and _is_nonempty_text(resource_type):
                key = (public_id, resource_type)
                if key in seen_assets:
                    problems.append(
                        "duplicate asset identity %s/%s (%s and %s)"
                        % (public_id, resource_type, seen_assets[key], section)
                    )
                else:
                    seen_assets[key] = section
                types = public_id_types.setdefault(public_id, set())
                types.add(resource_type)
                if len(types) > 1:
                    problems.append(
                        "public_id %r is listed with conflicting resource types" % public_id
                    )


def validate_manifest(manifest):
    """Return a list of problems; empty means semantically valid and untampered.

    Validation is fail-closed and ordered: structure/types, field constraints,
    section records, uniqueness, counts, integrity structure, then the digest.
    A recomputed digest can never bypass the semantic checks above it.
    """
    problems = []
    if not isinstance(manifest, dict):
        return ["manifest is not a JSON object"]

    # 1. Top-level structure and primitive types.
    for field in MANIFEST_TOP_LEVEL_FIELDS:
        if field not in manifest:
            problems.append("missing top-level field %r" % field)
    for field in sorted(set(manifest) - set(MANIFEST_TOP_LEVEL_FIELDS)):
        problems.append("unexpected top-level field %r" % field)

    version = manifest.get("manifest_format_version")
    if not _is_integer(version) or version != MANIFEST_FORMAT_VERSION:
        problems.append("unsupported manifest_format_version")
        return list(dict.fromkeys(problems))

    if manifest.get("approval_scope") != APPROVAL_SCOPE:
        problems.append("approval_scope must be %r" % APPROVAL_SCOPE)
    for field in ("immediate_deletion_authorized", "deletion_performed"):
        if field in manifest and manifest.get(field) is not False:
            problems.append("%s must be false" % field)
    if "reviewer" in manifest and not _is_trimmed_text(manifest.get("reviewer")):
        problems.append("reviewer must be a non-empty, trimmed string")
    if "notice" in manifest and not _is_nonempty_text(manifest.get("notice")):
        problems.append("notice must be a non-empty string")
    if "created_at" in manifest and not _is_utc_timestamp(manifest.get("created_at")):
        problems.append("created_at must be an ISO-8601 UTC timestamp")

    # 2. Source report provenance.
    if "source_report" in manifest:
        _validate_manifest_source_report(manifest.get("source_report"), problems)

    # 3. Section records.
    section_lengths = {}
    for section, decision in MANIFEST_SECTIONS:
        records = manifest.get(section)
        if not isinstance(records, list):
            if section in manifest:
                problems.append("section %r must be a list" % section)
            continue
        section_lengths[section] = len(records)
        for record in records:
            _validate_manifest_record(section, decision, record, problems)

    # 4. Uniqueness / conflicting identity.
    _validate_manifest_unique(manifest, problems)

    # 5. Counts must agree with the sections.
    if "counts" in manifest:
        _validate_manifest_counts(manifest.get("counts"), section_lengths, problems)

    # 6. Integrity structure, then the digest itself.
    integrity = manifest.get("integrity")
    if not isinstance(integrity, dict) or not integrity.get("digest"):
        problems.append("missing integrity digest")
    else:
        for field in ("algorithm", "canonicalization", "digest"):
            if field not in integrity:
                problems.append("integrity is missing %s" % field)
        for field in sorted(set(integrity) - {"algorithm", "canonicalization", "digest"}):
            problems.append("integrity has an unexpected field %r" % field)
        if integrity.get("algorithm") != "sha256":
            problems.append("integrity.algorithm must be 'sha256'")
        if integrity.get("canonicalization") != MANIFEST_CANONICALIZATION:
            problems.append("integrity.canonicalization is not the documented canonicalization")
        if not _is_hex_digest(integrity.get("digest")):
            problems.append("integrity.digest must be 64 lowercase hexadecimal characters")
        else:
            expected = manifest_digest(manifest)
            if not hmac.compare_digest(integrity.get("digest"), expected):
                problems.append("integrity digest mismatch (manifest was modified)")

    return list(dict.fromkeys(problems))


# ---------------------------------------------------------------------------
# Database-bound preflight (read-only; never authorizes deletion)
# ---------------------------------------------------------------------------
PREFLIGHT_DEFAULT_MAX_AGE_HOURS = 24.0
PREFLIGHT_MIN_MAX_AGE_HOURS = 1.0
PREFLIGHT_MAX_MAX_AGE_HOURS = 72.0
PREFLIGHT_CLOCK_SKEW_SECONDS = 300
# Version 2 (receipt-trust remediation): strict field sets, enum-validated
# verified records, duplicate-identity rejection, an explicit identity basis,
# freshness enforcement and manifest binding via `verify-receipt`. Version-1
# receipts are rejected (`unsupported receipt_format_version`) because they
# lack these guarantees and are never migrated: a receipt is transient
# evidence and must be regenerated by a fresh preflight.
RECEIPT_FORMAT_VERSION = 2
RECEIPT_CANONICALIZATION = "json.dumps(excluding 'integrity', sort_keys=True, separators=(',',':'))"
# Receipts record eligibility observed at preflight time only. This is the
# complete set of eligibility values a receipt may carry; nothing else is valid.
RECEIPT_ELIGIBILITY_VALUES = ("eligible_at_preflight",)
RECEIPT_RESOURCE_TYPES = ("image", "video", "raw")
RECEIPT_TOP_LEVEL_FIELDS = (
    "receipt_format_version", "generated_at", "manifest", "approval_scope",
    "deletion_authorized", "deletion_performed", "database", "snapshot", "reporter",
    "policy", "approved_count", "verified", "race_warning", "notice", "integrity",
)
RECEIPT_MANIFEST_FIELDS = ("digest", "format_version", "created_at", "reviewer")
RECEIPT_DATABASE_FIELDS = (
    "backend", "driver", "server_version", "database_identity", "identity_basis",
    "ledger_asset_count", "note",
)
RECEIPT_SNAPSHOT_FIELDS = {
    "sqlite": (
        "backend", "driver", "isolation", "read_only", "statements_share_snapshot",
        "observed_query_only",
    ),
    "postgres": (
        "backend", "driver", "isolation", "read_only", "statements_share_snapshot",
        "observed_transaction_isolation", "observed_transaction_read_only",
    ),
}
RECEIPT_POLICY_FIELDS = ("min_age_hours", "max_approval_age_hours", "clock_skew_seconds")
RECEIPT_REPORTER_FIELDS = ("source", "source_digest", "generated_at", "min_age_hours")
RECEIPT_VERIFIED_FIELDS = (
    "ledger_id", "public_id", "resource_type", "publish_attempt_id", "client_post_id",
    "classification", "evidence", "age_hours", "created_at", "decided_at", "decided_by",
    "eligibility",
)
RECEIPT_INTEGRITY_FIELDS = ("algorithm", "canonicalization", "digest")
RECEIPT_MAX_CLOCK_SKEW_SECONDS = 3600
RACE_WARNING = (
    "A successful preflight verifies database eligibility at the time of its read snapshot "
    "only. A post reference can appear after preflight and before a hypothetical Cloudinary "
    "deletion. The database and Cloudinary do not share an atomic transaction: preflight "
    "narrows the race but cannot eliminate it. Any future deletion worker must re-run "
    "preflight immediately before each individual delete and must not trust a previously "
    "generated receipt indefinitely."
)


def _format_utc(moment):
    return moment.strftime(UTC_TIMESTAMP_FORMAT)


def _parse_utc(value):
    if not _is_utc_timestamp(value):
        return None
    return datetime.strptime(value, UTC_TIMESTAMP_FORMAT)


def receipt_digest(receipt):
    body = {key: value for key, value in receipt.items() if key != "integrity"}
    return sha256_hex(body)


def _begin_read_snapshot(conn, is_postgres, driver_label):
    """Start ONE read-only transaction for the whole preflight.

    Every report query and identity check then observes the same snapshot.
    Returns the observed-evidence dict that goes into the receipt.
    """
    evidence = {"driver": driver_label}
    if not is_postgres:
        try:
            conn.isolation_level = None
            conn.execute("BEGIN")
            row = conn.execute("PRAGMA query_only").fetchone()
        except Exception as exc:
            raise ReviewError("could not start a consistent SQLite read snapshot: %s" % exc, 2)
        if not row or not row[0]:
            raise ReviewError("SQLite connection is not query-only; refusing preflight", 2)
        evidence.update({
            "backend": "sqlite",
            "isolation": "sqlite deferred read transaction",
            "read_only": True,
            "statements_share_snapshot": True,
            "observed_query_only": True,
        })
        return evidence

    if "psycopg2" in driver_label:
        try:
            conn.set_session(isolation_level="REPEATABLE READ", readonly=True, autocommit=False)
        except Exception as exc:
            raise ReviewError("could not start a repeatable-read snapshot: %s" % exc, 2)
    else:
        try:
            conn.autocommit = False
            conn.cursor().execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        except Exception as exc:
            raise ReviewError("could not start a repeatable-read snapshot: %s" % exc, 2)

    try:
        cursor = conn.cursor()
        cursor.execute("SHOW transaction_isolation")
        isolation = str(R._scalar(cursor.fetchone()) or "")
        cursor.execute("SHOW transaction_read_only")
        read_only = str(R._scalar(cursor.fetchone()) or "")
    except Exception as exc:
        raise ReviewError("could not verify the PostgreSQL snapshot: %s" % exc, 2)
    if isolation.replace("_", " ").strip().lower() != "repeatable read":
        raise ReviewError(
            "PostgreSQL did not enter REPEATABLE READ (got %r); refusing preflight" % isolation, 2
        )
    if read_only.strip().lower() not in ("on", "true", "1"):
        raise ReviewError(
            "PostgreSQL transaction is not read-only (got %r); refusing preflight" % read_only, 2
        )
    evidence.update({
        "backend": "postgres",
        "isolation": "repeatable read",
        "read_only": True,
        "statements_share_snapshot": True,
        "observed_transaction_isolation": isolation,
        "observed_transaction_read_only": read_only,
    })
    return evidence


def _server_version(conn, is_postgres):
    try:
        cursor = conn.cursor()
        if is_postgres:
            cursor.execute("SHOW server_version")
        else:
            cursor.execute("SELECT sqlite_version()")
        row = cursor.fetchone()
        return str(R._scalar(row) or "unknown")
    except Exception:
        return "unknown"


def _postgres_identity_parts(database_url):
    """Return (host, port, database) for hashing only; never logged or stored raw."""
    text = database_url or ""
    parsed = urlsplit(text)
    if parsed.scheme in ("postgres", "postgresql"):
        try:
            port = parsed.port
        except ValueError:
            port = None
        return parsed.hostname or "", str(port or 5432), (parsed.path or "").lstrip("/")
    # libpq keyword/value DSN ("host=... port=... dbname=..."); credentials are ignored.
    values = {}
    for token in text.split():
        if "=" in token:
            key, value = token.split("=", 1)
            values[key.strip().lower()] = value.strip().strip("'")
    return values.get("host", ""), values.get("port", "5432"), values.get("dbname", "")


def _preflight_fingerprint(report, is_postgres, driver_label, db_file, database_url, server_version):
    """Non-secret database context: hashed identity, no host/user/password/DSN/path in clear."""
    if is_postgres:
        backend = "postgres"
        host, port, database_name = _postgres_identity_parts(database_url)
        identity = "postgres:%s:%s/%s" % (host, port, database_name)
        identity_basis = (
            "sha256(host:port/database) truncated to 128 bits; the host and port are "
            "hashed, never stored in clear"
        )
        note = (
            "Non-secret context fingerprint: a truncated hash of host, port and database "
            "name, plus the number of ledger rows in the report. Including the host and "
            "port means two servers with the same database name do not collide. The "
            "receipt contains no host, user, credential, DSN, connection string or "
            "filesystem path in clear. It distinguishes database contexts only "
            "approximately (two databases behind the same host/port/name look identical) "
            "and is not a cryptographic database identity, not proof of the server's "
            "identity and not proof that the data read is the data a reviewer expects."
        )
    else:
        backend = "sqlite"
        identity = "sqlite:" + os.path.abspath(db_file or "")
        identity_basis = (
            "sha256(absolute sqlite path) truncated to 128 bits; moving or copying the "
            "database file changes the fingerprint"
        )
        note = (
            "Non-secret context fingerprint: a truncated hash of the absolute SQLite "
            "path, plus the number of ledger rows in the report. It contains no "
            "credential, DSN or connection string, but it is path-dependent: the same "
            "database moved or copied to another path gets a different fingerprint, and "
            "a different database placed at the same path is indistinguishable. It "
            "distinguishes database contexts only approximately and is not a "
            "cryptographic database identity."
        )
    return {
        "backend": backend,
        "driver": driver_label,
        "server_version": server_version,
        "database_identity": sha256_hex({"identity": identity})[:32],
        "identity_basis": identity_basis,
        "ledger_asset_count": len(report.get("assets") or []),
        "note": note,
    }


def _preflight_verify(manifest, report, now, min_age, max_age, failures):
    """Compare every approved manifest record against the FRESH report. No skipping."""
    assets = report.get("assets") or []
    counts = {}
    for asset in assets:
        ledger_id = asset.get("ledger_id")
        counts[ledger_id] = counts.get(ledger_id, 0) + 1
    index = {asset.get("ledger_id"): asset for asset in assets}
    verified = []
    for record in manifest["approved"]:
        ledger_id = record["ledger_id"]
        asset = index.get(ledger_id)
        if asset is None:
            failures.append("%s: no longer present in the ledger" % ledger_id)
            continue
        if counts.get(ledger_id, 0) != 1:
            failures.append(
                "%s: %d ledger rows share this ledger id (identity is not unique)"
                % (ledger_id, counts.get(ledger_id, 0))
            )
            continue
        classification = asset.get("classification")
        if classification != APPROVABLE_CLASSIFICATION:
            failures.append(
                "%s: classified %r, not %r" % (ledger_id, classification, APPROVABLE_CLASSIFICATION)
            )
            continue
        changed = [
            field
            for field in ("public_id", "resource_type", "publish_attempt_id", "client_post_id")
            if (record.get(field) or "") != (asset.get(field) or "")
        ]
        if changed:
            failures.append(
                "%s: %s changed since the manifest was exported" % (ledger_id, ", ".join(changed))
            )
            continue

        created = R.parse_created_at(asset.get("created_at"))
        if created is None:
            failures.append("%s: created_at %r cannot be parsed" % (ledger_id, asset.get("created_at")))
            continue
        age_hours = round((now - created).total_seconds() / 3600.0, 2)
        if age_hours < min_age:
            failures.append(
                "%s: age %.2fh is below the %.2fh minimum" % (ledger_id, age_hours, min_age)
            )
            continue

        decided = _parse_utc(record.get("decided_at"))
        if decided is None:
            failures.append("%s: decided_at is not a valid UTC timestamp" % ledger_id)
            continue
        if (decided - now).total_seconds() > PREFLIGHT_CLOCK_SKEW_SECONDS:
            failures.append("%s: decision is future-dated beyond clock skew" % ledger_id)
            continue
        decision_age = (now - decided).total_seconds() / 3600.0
        if decision_age > max_age:
            failures.append(
                "%s: approval is %.2fh old, above the %.2fh maximum"
                % (ledger_id, decision_age, max_age)
            )
            continue

        verified.append({
            "ledger_id": ledger_id,
            "public_id": asset.get("public_id") or "",
            "resource_type": asset.get("resource_type") or "",
            "publish_attempt_id": asset.get("publish_attempt_id") or "",
            "client_post_id": asset.get("client_post_id") or "",
            "classification": classification,
            "evidence": list(asset.get("evidence") or []),
            "age_hours": age_hours,
            "created_at": asset.get("created_at") or "",
            "decided_at": record.get("decided_at"),
            "decided_by": record.get("reviewer"),
            "eligibility": "eligible_at_preflight",
        })
    return verified


def build_preflight_receipt(manifest, report, verified, snapshot, fingerprint, policy, now):
    receipt = {
        "receipt_format_version": RECEIPT_FORMAT_VERSION,
        "generated_at": _format_utc(now),
        "manifest": {
            "digest": manifest["integrity"]["digest"],
            "format_version": manifest["manifest_format_version"],
            "created_at": manifest["created_at"],
            "reviewer": manifest["reviewer"],
        },
        "approval_scope": APPROVAL_SCOPE,
        "deletion_authorized": False,
        "deletion_performed": False,
        "database": fingerprint,
        "snapshot": snapshot,
        "reporter": {
            "source": report.get("source"),
            "source_digest": sha256_hex(report),
            "generated_at": report.get("generated_at"),
            "min_age_hours": policy["min_age_hours"],
        },
        "policy": policy,
        "approved_count": len(verified),
        "verified": verified,
        "race_warning": RACE_WARNING,
        "notice": (
            "This receipt records eligibility observed at preflight time only. It is not a "
            "deletion authorization, not a digital signature and not proof of reviewer identity."
        ),
        "integrity": {
            "algorithm": "sha256",
            "canonicalization": RECEIPT_CANONICALIZATION,
        },
    }
    receipt["integrity"]["digest"] = receipt_digest(receipt)
    problems = validate_receipt(receipt, now=now)
    if problems:
        raise ReviewError(
            "internal preflight receipt validation failed: %s" % "; ".join(problems[:5]), 2
        )
    return receipt


def _field_set_problems(payload, allowed, label):
    problems = ["%s is missing %s" % (label, field) for field in allowed if field not in payload]
    for field in sorted(set(payload) - set(allowed)):
        problems.append("%s has an unknown field %r" % (label, field))
    return problems


def _is_short_digest(value):
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(character in "0123456789abcdef" for character in value)
    )


def validate_receipt(receipt, now=None):
    """Strictly validate a preflight receipt: integrity, semantics and freshness.

    Unlike the manifest validator, this rejects unknown fields, wrong enums,
    duplicate identities and receipts outside their recorded approval window.
    ``now`` defaults to the current UTC time; callers validating a receipt that
    was produced at a pinned time must pass that time explicitly.
    """
    problems = []
    if not isinstance(receipt, dict):
        return ["receipt is not a JSON object"]
    version = receipt.get("receipt_format_version")
    if not _is_integer(version) or version != RECEIPT_FORMAT_VERSION:
        return ["unsupported receipt_format_version"]
    now = now or datetime.utcnow()

    problems.extend(_field_set_problems(receipt, RECEIPT_TOP_LEVEL_FIELDS, "receipt"))
    generated = _parse_utc(receipt.get("generated_at"))
    if generated is None:
        problems.append("generated_at must be an ISO-8601 UTC timestamp")
    if receipt.get("approval_scope") != APPROVAL_SCOPE:
        problems.append("approval_scope must be %r" % APPROVAL_SCOPE)
    for field in ("deletion_authorized", "deletion_performed"):
        if receipt.get(field) is not False:
            problems.append("%s must be false" % field)

    manifest_meta = receipt.get("manifest")
    if not isinstance(manifest_meta, dict):
        problems.append("manifest must be an object")
    else:
        problems.extend(_field_set_problems(manifest_meta, RECEIPT_MANIFEST_FIELDS, "manifest"))
        if not _is_hex_digest(manifest_meta.get("digest")):
            problems.append("manifest.digest must be 64 lowercase hexadecimal characters")
        if not _is_integer(manifest_meta.get("format_version")):
            problems.append("manifest.format_version must be an integer")
        elif manifest_meta["format_version"] != MANIFEST_FORMAT_VERSION:
            problems.append("unsupported manifest.format_version (expected %d)" % MANIFEST_FORMAT_VERSION)
        if _parse_utc(manifest_meta.get("created_at")) is None:
            problems.append("manifest.created_at must be an ISO-8601 UTC timestamp")
        if not _is_nonempty_text(manifest_meta.get("reviewer")):
            problems.append("manifest.reviewer must be a non-empty string")

    database = receipt.get("database")
    backend = None
    if not isinstance(database, dict):
        problems.append("database must be an object")
    else:
        problems.extend(_field_set_problems(database, RECEIPT_DATABASE_FIELDS, "database"))
        backend = database.get("backend")
        if backend not in ("sqlite", "postgres"):
            problems.append("database.backend must be 'sqlite' or 'postgres'")
        if not _is_nonempty_text(database.get("driver")):
            problems.append("database.driver must be a non-empty string")
        if not _is_nonempty_text(database.get("server_version")):
            problems.append("database.server_version must be a non-empty string")
        if not _is_short_digest(database.get("database_identity")):
            problems.append("database.database_identity must be 32 lowercase hexadecimal characters")
        if not _is_nonempty_text(database.get("identity_basis")):
            problems.append("database.identity_basis must be a non-empty string")
        if not _is_integer(database.get("ledger_asset_count")) or database.get("ledger_asset_count") < 0:
            problems.append("database.ledger_asset_count must be a non-negative integer")
        if not _is_nonempty_text(database.get("note")):
            problems.append("database.note must be a non-empty string")

    snapshot = receipt.get("snapshot")
    if not isinstance(snapshot, dict):
        problems.append("snapshot must be an object")
    else:
        expected_snapshot_fields = RECEIPT_SNAPSHOT_FIELDS.get(snapshot.get("backend"))
        if expected_snapshot_fields is None:
            problems.append("snapshot.backend must be 'sqlite' or 'postgres'")
        else:
            problems.extend(_field_set_problems(snapshot, expected_snapshot_fields, "snapshot"))
            if backend is not None and snapshot.get("backend") != backend:
                problems.append("snapshot.backend does not match database.backend")
            if snapshot.get("statements_share_snapshot") is not True or snapshot.get("read_only") is not True:
                problems.append("snapshot must record a shared read-only snapshot")
            if not _is_nonempty_text(snapshot.get("isolation")):
                problems.append("snapshot.isolation must be a non-empty string")
            if snapshot.get("backend") == "sqlite" and snapshot.get("observed_query_only") is not True:
                problems.append("snapshot.observed_query_only must be true")
            if snapshot.get("backend") == "postgres":
                observed_isolation = str(
                    snapshot.get("observed_transaction_isolation") or ""
                ).replace("_", " ").strip().lower()
                if observed_isolation != "repeatable read":
                    problems.append("snapshot.observed_transaction_isolation must be 'repeatable read'")
                observed_read_only = str(
                    snapshot.get("observed_transaction_read_only") or ""
                ).strip().lower()
                if observed_read_only not in ("on", "true", "1"):
                    problems.append("snapshot.observed_transaction_read_only must be read-only")

    policy = receipt.get("policy")
    policy_ok = False
    min_age = max_age = skew_seconds = None
    if not isinstance(policy, dict):
        problems.append("policy must be an object")
    else:
        problems.extend(_field_set_problems(policy, RECEIPT_POLICY_FIELDS, "policy"))
        min_age = policy.get("min_age_hours")
        max_age = policy.get("max_approval_age_hours")
        skew_seconds = policy.get("clock_skew_seconds")
        min_age_ok = _is_finite_number(min_age) and min_age >= 0
        max_age_ok = _is_finite_number(max_age) and (
            PREFLIGHT_MIN_MAX_AGE_HOURS <= max_age <= PREFLIGHT_MAX_MAX_AGE_HOURS
        )
        skew_ok = (
            _is_finite_number(skew_seconds)
            and 0 <= skew_seconds <= RECEIPT_MAX_CLOCK_SKEW_SECONDS
        )
        if not min_age_ok:
            problems.append("policy.min_age_hours must be a non-negative number")
        if not max_age_ok:
            problems.append("policy.max_approval_age_hours is outside the supported range")
        if not skew_ok:
            problems.append(
                "policy.clock_skew_seconds must be a number between 0 and %d"
                % RECEIPT_MAX_CLOCK_SKEW_SECONDS
            )
        policy_ok = bool(min_age_ok and max_age_ok and skew_ok)

    reporter = receipt.get("reporter")
    if not isinstance(reporter, dict):
        problems.append("reporter must be an object")
    else:
        problems.extend(_field_set_problems(reporter, RECEIPT_REPORTER_FIELDS, "reporter"))
        if not _is_nonempty_text(reporter.get("source")):
            problems.append("reporter.source must be a non-empty string")
        if not _is_hex_digest(reporter.get("source_digest")):
            problems.append("reporter.source_digest must be 64 lowercase hexadecimal characters")
        if _parse_utc(reporter.get("generated_at")) is None:
            problems.append("reporter.generated_at must be an ISO-8601 UTC timestamp")
        if not _is_finite_number(reporter.get("min_age_hours")):
            problems.append("reporter.min_age_hours must be a number")
        elif policy_ok and float(reporter["min_age_hours"]) != float(min_age):
            problems.append("reporter.min_age_hours does not match policy.min_age_hours")

    if policy_ok and generated is not None:
        if (generated - now).total_seconds() > float(skew_seconds):
            problems.append("receipt generated_at is future-dated beyond the recorded clock skew")
        age_hours = (now - generated).total_seconds() / 3600.0
        if age_hours > float(max_age):
            problems.append(
                "receipt is %.2fh old, above the recorded %.2fh approval window; re-run preflight"
                % (age_hours, float(max_age))
            )

    verified = receipt.get("verified")
    if not isinstance(verified, list):
        problems.append("verified must be a list")
    else:
        approved_count = receipt.get("approved_count")
        if not _is_integer(approved_count) or approved_count < 0:
            problems.append("approved_count must be a non-negative integer")
        elif approved_count != len(verified):
            problems.append("approved_count does not match the verified list")
        seen_ledger_ids = set()
        seen_identities = set()
        resource_type_by_public_id = {}
        for index, record in enumerate(verified):
            label = "verified[%d]" % index
            if not isinstance(record, dict):
                problems.append("%s is not an object" % label)
                continue
            problems.extend(_field_set_problems(record, RECEIPT_VERIFIED_FIELDS, label))
            record_ok = True
            for field in ("ledger_id", "public_id", "publish_attempt_id", "client_post_id",
                          "decided_by"):
                if not _is_nonempty_text(record.get(field)):
                    problems.append("%s.%s must be a non-empty string" % (label, field))
                    record_ok = False
            resource_type = record.get("resource_type")
            if resource_type not in RECEIPT_RESOURCE_TYPES:
                problems.append(
                    "%s.resource_type must be one of %s"
                    % (label, ", ".join(RECEIPT_RESOURCE_TYPES))
                )
                record_ok = False
            if record.get("classification") != APPROVABLE_CLASSIFICATION:
                problems.append(
                    "%s.classification must be %r" % (label, APPROVABLE_CLASSIFICATION)
                )
                record_ok = False
            if record.get("eligibility") not in RECEIPT_ELIGIBILITY_VALUES:
                problems.append(
                    "%s.eligibility must be one of %s"
                    % (label, ", ".join(RECEIPT_ELIGIBILITY_VALUES))
                )
                record_ok = False
            if not _is_finite_number(record.get("age_hours")) or record.get("age_hours") < 0:
                problems.append("%s.age_hours must be a non-negative number" % label)
                record_ok = False
            if not isinstance(record.get("created_at"), str):
                problems.append("%s.created_at must be a string" % label)
                record_ok = False
            decided = _parse_utc(record.get("decided_at"))
            if decided is None:
                problems.append("%s.decided_at must be an ISO-8601 UTC timestamp" % label)
                record_ok = False
            evidence = record.get("evidence")
            if (not isinstance(evidence, list) or not evidence
                    or not all(_is_nonempty_text(item) for item in evidence)):
                problems.append(
                    "%s.evidence must be a non-empty list of non-empty strings" % label
                )
                record_ok = False
            if not record_ok:
                continue
            ledger_id = record["ledger_id"]
            if ledger_id in seen_ledger_ids:
                problems.append("%s.ledger_id duplicates an earlier verified asset" % label)
            seen_ledger_ids.add(ledger_id)
            identity = (record["public_id"], resource_type)
            if identity in seen_identities:
                problems.append(
                    "%s duplicates the identity %s/%s" % (label, record["public_id"], resource_type)
                )
            seen_identities.add(identity)
            previous_resource_type = resource_type_by_public_id.setdefault(
                record["public_id"], resource_type
            )
            if previous_resource_type != resource_type:
                problems.append(
                    "%s gives public_id %r a conflicting resource_type"
                    % (label, record["public_id"])
                )
            if policy_ok and decided is not None:
                if (decided - now).total_seconds() > float(skew_seconds):
                    problems.append(
                        "%s.decided_at is future-dated beyond the recorded clock skew" % label
                    )
                decision_age_hours = (now - decided).total_seconds() / 3600.0
                if decision_age_hours > float(max_age):
                    problems.append(
                        "%s approval is %.2fh old, above the recorded %.2fh window"
                        % (label, decision_age_hours, float(max_age))
                    )

    if not _is_nonempty_text(receipt.get("race_warning")):
        problems.append("race_warning must be a non-empty string")
    elif "cannot eliminate" not in receipt["race_warning"]:
        problems.append("race_warning must state that preflight cannot eliminate the race")
    if not _is_nonempty_text(receipt.get("notice")):
        problems.append("notice must be a non-empty string")

    integrity = receipt.get("integrity")
    if not isinstance(integrity, dict) or not integrity.get("digest"):
        problems.append("missing receipt integrity digest")
    else:
        problems.extend(_field_set_problems(integrity, RECEIPT_INTEGRITY_FIELDS, "integrity"))
        if integrity.get("algorithm") != "sha256":
            problems.append("receipt integrity.algorithm must be 'sha256'")
        if integrity.get("canonicalization") != RECEIPT_CANONICALIZATION:
            problems.append("receipt integrity.canonicalization is not the documented canonicalization")
        if not _is_hex_digest(integrity.get("digest")):
            problems.append("receipt integrity.digest must be 64 lowercase hexadecimal characters")
        else:
            expected = receipt_digest(receipt)
            if not hmac.compare_digest(integrity.get("digest"), expected):
                problems.append("receipt integrity digest mismatch (receipt was modified)")
    return list(dict.fromkeys(problems))


def receipt_binding_problems(manifest, receipt):
    """Compare a validated receipt with the manifest it claims to cover."""
    problems = []
    metadata = receipt.get("manifest") or {}
    if metadata.get("digest") != manifest["integrity"]["digest"]:
        problems.append("receipt manifest digest does not match the supplied manifest")
    if metadata.get("format_version") != manifest["manifest_format_version"]:
        problems.append("receipt manifest format_version does not match the supplied manifest")
    if metadata.get("created_at") != manifest["created_at"]:
        problems.append("receipt manifest created_at does not match the supplied manifest")
    if metadata.get("reviewer") != manifest["reviewer"]:
        problems.append("receipt manifest reviewer does not match the supplied manifest")

    approved = {record["ledger_id"]: record for record in manifest["approved"]}
    verified = {record["ledger_id"]: record for record in receipt["verified"]}
    for ledger_id in sorted(set(approved) - set(verified)):
        problems.append("approved asset %s is missing from the receipt" % ledger_id)
    for ledger_id in sorted(set(verified) - set(approved)):
        problems.append("receipt verifies %s, which the manifest does not approve" % ledger_id)
    for ledger_id in sorted(set(approved) & set(verified)):
        expected = approved[ledger_id]
        actual = verified[ledger_id]
        for field in ("public_id", "resource_type", "publish_attempt_id", "client_post_id",
                      "classification", "decided_at"):
            if (expected.get(field) or "") != (actual.get(field) or ""):
                problems.append("%s: receipt %s does not match the manifest" % (ledger_id, field))
        if (actual.get("decided_by") or "") != (expected.get("reviewer") or ""):
            problems.append("%s: receipt reviewer does not match the manifest decision" % ledger_id)
    if receipt.get("approved_count") != manifest["counts"]["approved"]:
        problems.append("receipt approved_count does not match the manifest approved count")
    return problems


def run_preflight(manifest, db_file=None, database_url=None, driver="auto",
                  min_age_hours=None, max_approval_age_hours=None, now=None):
    """Re-validate a manifest against a fresh, single-snapshot database report."""
    problems = validate_manifest(manifest)
    if problems:
        raise ReviewError(
            "manifest failed semantic validation: %s" % "; ".join(problems[:5]), 5
        )
    now = now or datetime.utcnow()
    min_age = R.DEFAULT_MIN_AGE_HOURS if min_age_hours is None else float(min_age_hours)
    if min_age < 0:
        raise ReviewError("--min-age-hours must be >= 0", 6)
    max_age = (
        PREFLIGHT_DEFAULT_MAX_AGE_HOURS
        if max_approval_age_hours is None
        else float(max_approval_age_hours)
    )
    if not (PREFLIGHT_MIN_MAX_AGE_HOURS <= max_age <= PREFLIGHT_MAX_MAX_AGE_HOURS):
        raise ReviewError(
            "--max-approval-age-hours must be between %.0f and %.0f hours"
            % (PREFLIGHT_MIN_MAX_AGE_HOURS, PREFLIGHT_MAX_MAX_AGE_HOURS), 6
        )

    failures = []
    created = _parse_utc(manifest["created_at"])
    if (now - created).total_seconds() > max_age * 3600.0:
        failures.append(
            "manifest: created_at is older than the %.2fh approval window" % max_age
        )
    if (created - now).total_seconds() > PREFLIGHT_CLOCK_SKEW_SECONDS:
        failures.append("manifest: created_at is future-dated beyond clock skew")

    try:
        conn, label, is_postgres = open_reader(db_file, database_url, driver)
    except R.ReportError as exc:
        raise ReviewError(str(exc), exc.exit_code)
    snapshot = None
    fingerprint = None
    verified = []
    report = None
    try:
        snapshot = _begin_read_snapshot(conn, is_postgres, label)
        try:
            report = R.build_report(conn, label, is_postgres, min_age, now)
        except R.ReportError as exc:
            raise ReviewError(str(exc), exc.exit_code)
        fingerprint = _preflight_fingerprint(
            report, is_postgres, label, db_file, database_url, _server_version(conn, is_postgres)
        )
        verified = _preflight_verify(manifest, report, now, min_age, max_age, failures)
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass

    if failures:
        detail = "; ".join(failures[:8])
        if len(failures) > 8:
            detail += "; (%d more)" % (len(failures) - 8)
        raise ReviewError("preflight refused: %s" % detail, 4)

    policy = {
        "min_age_hours": min_age,
        "max_approval_age_hours": max_age,
        "clock_skew_seconds": PREFLIGHT_CLOCK_SKEW_SECONDS,
    }
    return build_preflight_receipt(manifest, report, verified, snapshot, fingerprint, policy, now)


def _write_json_atomic(path, payload):
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _state_path(args):
    return getattr(args, "state", None) or DEFAULT_STATE_PATH


def _cmd_preview(args):
    report = fresh_report(getattr(args, "db_file", None), getattr(args, "database_url", None), getattr(args, "driver", "auto"), getattr(args, "min_age_hours", None))
    state = load_state(_state_path(args))
    queue = build_queue(report, state=state)
    if getattr(args, "json", False):
        print(json.dumps(queue, indent=2, sort_keys=True))
    else:
        print(render_queue(queue))
    return 0


def _cmd_show(args):
    report = fresh_report(getattr(args, "db_file", None), getattr(args, "database_url", None), getattr(args, "driver", "auto"), getattr(args, "min_age_hours", None))
    state = load_state(_state_path(args))
    queue = build_queue(report, state=state)
    group = next((g for g in queue["groups"] if g["publish_attempt_id"] == args.attempt), None)
    if not group:
        raise ReviewError("no stale-candidate group for attempt %r" % args.attempt, 4)
    if getattr(args, "json", False):
        print(json.dumps(group, indent=2, sort_keys=True))
        return 0
    print("Group %s (READ-ONLY)" % group["publish_attempt_id"])
    print("  users:          %s" % (", ".join(group["user_ids"]) or "-"))
    print("  client_post_ids:%s" % (", ".join(group["client_post_ids"]) or "-"))
    print("  asset types:    %s" % (", ".join(group["asset_types"]) or "-"))
    print("  resource types: %s" % (", ".join(group["resource_types"]) or "-"))
    print("  posts:          %s" % (", ".join(group["post_ids"]) or "-"))
    print("  winning attempt:%s" % (", ".join(group["winning_attempt_ids"]) or "-"))
    for asset in group["assets"]:
        print("  - %s (%s/%s, %s bytes)" % (
            asset["ledger_id"], asset["asset_type"], asset["resource_type"], asset.get("bytes", 0)))
        print("    public_id: %s" % (asset.get("public_id") or "-"))
        print("    url:       %s" % (asset.get("delivery_url") or "-"))
        print("    uploaded:  %s" % (asset.get("created_at") or "-"))
        print("    client:    %s   post: %s" % (
            asset.get("client_post_id") or "-", asset.get("post_id") or "-"))
        print("    decided:   %s" % (
            state["decisions"].get(asset["ledger_id"], {}).get("decision", "none")))
        for reason in asset.get("evidence") or []:
            print("    evidence:  %s" % reason)
    return 0


def _cmd_decide(args):
    report = fresh_report(getattr(args, "db_file", None), getattr(args, "database_url", None), getattr(args, "driver", "auto"), getattr(args, "min_age_hours", None))
    path = _state_path(args)
    state = load_state(path)
    decisions = state["decisions"]
    result = decide(args.asset_id, args.decision, args.reviewer, report, decisions)
    if not result["already_recorded"]:
        save_state(path, decisions)
    record = result["record"]
    print("decision: %s" % record["decision"])
    print("asset:    %s (%s/%s)" % (record["ledger_id"], record["asset_type"], record["resource_type"]))
    print("public_id:%s" % record["public_id"])
    print("attempt:  %s   client: %s" % (record["publish_attempt_id"], record["client_post_id"] or "-"))
    print("reviewer: %s   at: %s" % (record["reviewer"], record["decided_at"]))
    print("note:     %s" % (
        "already recorded (no duplicate entry)" if result["already_recorded"] else "recorded locally"))
    print("approval scope: %s (does not authorize deletion)" % (
        APPROVAL_SCOPE if record["decision"] == "approved_for_future_cleanup" else "n/a"))
    return 0


def _cmd_export(args):
    report = fresh_report(getattr(args, "db_file", None), getattr(args, "database_url", None), getattr(args, "driver", "auto"), getattr(args, "min_age_hours", None))
    state = load_state(_state_path(args))
    decisions = state["decisions"]
    if not decisions:
        raise ReviewError("no review decisions recorded; nothing to export", 4)

    queue = build_queue(report, state=state)

    # Fresh eligibility check for every approved asset before exporting.
    index = _asset_index(report)
    stale = [
        ledger_id
        for ledger_id, record in decisions.items()
        if record.get("decision") == "approved_for_future_cleanup"
        and (
            ledger_id not in index
            or index[ledger_id].get("classification") != APPROVABLE_CLASSIFICATION
        )
    ]
    if stale:
        raise ReviewError(
            "refusing to export: approved assets are no longer clean candidates (%s)"
            % ", ".join(sorted(stale)), 4
        )

    manifest = build_manifest(report, queue, decisions, args.reviewer, getattr(args, "min_age_hours", None))
    problems = validate_manifest(manifest)
    if problems:
        raise ReviewError("internal manifest validation failed: %s" % "; ".join(problems), 5)

    payload = json.dumps(manifest, indent=2, sort_keys=True)
    if args.out:
        directory = os.path.dirname(os.path.abspath(args.out))
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.write("\n")
        print("manifest written: %s" % args.out)
    else:
        print(payload)
    print("approved=%d rejected=%d needs_investigation=%d" % (
        manifest["counts"]["approved"], manifest["counts"]["rejected"],
        manifest["counts"]["needs_investigation"]))
    print("digest: %s" % manifest["integrity"]["digest"])
    print("approval scope: %s (no deletion is authorized)" % manifest["approval_scope"])
    return 0


def _cmd_validate(args):
    try:
        with open(args.manifest, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except Exception as exc:
        raise ReviewError("manifest is unreadable or not JSON: %s" % exc, 5)
    problems = validate_manifest(manifest)
    if problems:
        for problem in problems:
            print("INVALID: %s" % problem, file=sys.stderr)
        return 5
    print("manifest OK")
    print("  format:   %s" % manifest["manifest_format_version"])
    print("  scope:    %s" % manifest["approval_scope"])
    print("  reviewer: %s" % manifest["reviewer"])
    print("  created:  %s" % manifest["created_at"])
    print("  digest:   %s" % manifest["integrity"]["digest"])
    print("  counts:   %s" % json.dumps(manifest["counts"], sort_keys=True))
    print("  note:     approval does not authorize immediate deletion")
    return 0


def _load_json(path, label):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except Exception as exc:
        raise ReviewError("%s is unreadable or not JSON: %s" % (label, exc), 5)


def _same_path(left, right):
    """True when two paths name the same file, existing or not yet created."""
    try:
        if os.path.exists(left) and os.path.exists(right):
            return os.path.samefile(left, right)
    except OSError:
        pass
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


def _looks_like_receipt(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:
        return False
    return (
        isinstance(payload, dict)
        and payload.get("receipt_format_version") == RECEIPT_FORMAT_VERSION
    )


def _cmd_verify_receipt(args):
    manifest = _load_json(args.manifest, "manifest")
    receipt = _load_json(args.receipt, "receipt")
    problems = validate_manifest(manifest)
    if problems:
        raise ReviewError(
            "manifest failed semantic validation: %s" % "; ".join(problems[:5]), 5
        )
    problems = validate_receipt(receipt)
    if problems:
        raise ReviewError(
            "receipt failed strict validation: %s" % "; ".join(problems[:8]), 5
        )
    problems = receipt_binding_problems(manifest, receipt)
    if problems:
        raise ReviewError(
            "receipt does not match the manifest: %s" % "; ".join(problems[:8]), 4
        )
    print("receipt matches manifest (READ-ONLY verification)")
    print("  manifest digest: %s" % manifest["integrity"]["digest"])
    print("  verified:        %d" % receipt["approved_count"])
    print("  receipt window:  inside the recorded %.2fh policy"
          % receipt["policy"]["max_approval_age_hours"])
    print("  deletion authorized: false")
    print("note: this is not a deletion authorization; re-run preflight immediately before any delete")
    return 0


def _cmd_preflight(args):
    manifest = _load_json(args.manifest, "manifest")
    path = getattr(args, "receipt_out", None) or (args.manifest + ".preflight.json")
    if _same_path(path, args.manifest):
        raise ReviewError("--receipt-out must not be the manifest path", 6)
    if (os.path.exists(path) and not getattr(args, "force", False)
            and not _looks_like_receipt(path)):
        raise ReviewError(
            "refusing to overwrite existing file %s (not a preflight receipt); "
            "pass --force to replace it" % path, 6
        )
    receipt = run_preflight(
        manifest,
        db_file=getattr(args, "db_file", None),
        database_url=getattr(args, "database_url", None),
        driver=getattr(args, "driver", "auto"),
        min_age_hours=getattr(args, "min_age_hours", None),
        max_approval_age_hours=getattr(args, "max_approval_age_hours", None),
    )
    try:
        _write_json_atomic(path, receipt)
    except Exception as exc:
        raise ReviewError("could not write the preflight receipt: %s" % exc, 2)
    print("preflight PASS (eligibility at read-snapshot time only)")
    print("  manifest digest: %s" % receipt["manifest"]["digest"])
    print("  database:        %s" % receipt["database"]["driver"])
    print("  snapshot:        %s" % receipt["snapshot"]["isolation"])
    print("  approved:        %d verified" % receipt["approved_count"])
    print("  min age:         %.2fh" % receipt["policy"]["min_age_hours"])
    print("  max approval:    %.2fh" % receipt["policy"]["max_approval_age_hours"])
    print("  receipt:         %s" % path)
    print("  digest:          %s" % receipt["integrity"]["digest"])
    print("  deletion authorized: false")
    print("warning: %s" % RACE_WARNING)
    return 0


def _add_common_options(parser, suppressed=False):
    """Options valid both before and after the subcommand.

    Sub-parser copies use SUPPRESS so an omitted value never overwrites one
    given before the subcommand.
    """
    def default(value):
        return argparse.SUPPRESS if suppressed else value

    parser.add_argument("--db-file", default=default(None),
                        help="SQLite database file (default: data/kandid.db)")
    parser.add_argument("--database-url", default=default(None),
                        help="PostgreSQL URL (default: $DATABASE_URL)")
    parser.add_argument("--driver", choices=("auto", "psycopg2", "pg8000"),
                        default=default("auto"))
    parser.add_argument("--min-age-hours", type=float, default=default(None))
    parser.add_argument("--state", default=default(None), help="local review state file")
    parser.add_argument("--reviewer", default=default(None),
                        help="reviewer identifier (required for decide/export)")
    parser.add_argument("--json", action="store_true", default=default(False),
                        help="machine-readable output (preview/show)")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Grouped, read-only orphan-asset review queue (never deletes).",
    )
    _add_common_options(parser)
    sub = parser.add_subparsers(dest="command")

    preview = sub.add_parser("preview", help="grouped queue preview")
    _add_common_options(preview, suppressed=True)

    show = sub.add_parser("show", help="detailed evidence for one group")
    _add_common_options(show, suppressed=True)
    show.add_argument("--attempt", required=True)

    decide_cmd = sub.add_parser("decide", help="record one asset-level decision after fresh validation")
    _add_common_options(decide_cmd, suppressed=True)
    decide_cmd.add_argument("asset_id")
    decide_cmd.add_argument("--decision", required=True, choices=DECISIONS)

    export = sub.add_parser("export", help="write a digest-sealed review manifest")
    _add_common_options(export, suppressed=True)
    export.add_argument("--out", default=None)

    validate = sub.add_parser("validate", help="validate a manifest's integrity")
    validate.add_argument("manifest")

    preflight = sub.add_parser(
        "preflight", help="re-validate a manifest against the live database (READ-ONLY)")
    _add_common_options(preflight, suppressed=True)
    preflight.add_argument("manifest")
    preflight.add_argument("--receipt-out", default=None,
                           help="receipt path (default: <manifest>.preflight.json)")
    preflight.add_argument("--max-approval-age-hours", type=float, default=None,
                           help="maximum approval age in hours (default 24, range 1-72)")
    preflight.add_argument("--force", action="store_true",
                           help="replace an existing --receipt-out file that is not a preflight receipt")

    verify_receipt = sub.add_parser(
        "verify-receipt",
        help="verify a preflight receipt against its manifest (READ-ONLY)",
    )
    verify_receipt.add_argument("manifest")
    verify_receipt.add_argument("receipt")

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 6
    if getattr(args, "reviewer", None) is None:
        args.reviewer = os.environ.get("KANDID_REVIEWER") or ""

    R.load_env_file()
    handlers = {
        "preview": _cmd_preview,
        "show": _cmd_show,
        "decide": _cmd_decide,
        "export": _cmd_export,
        "validate": _cmd_validate,
        "preflight": _cmd_preflight,
        "verify-receipt": _cmd_verify_receipt,
    }
    try:
        return handlers[args.command](args)
    except ReviewError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return exc.exit_code
    except R.ReportError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return exc.exit_code
    except Exception as exc:  # pragma: no cover
        print("ERROR: unexpected failure: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
