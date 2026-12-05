"""Nearby geographic eligibility policy.

Pure functions only: no database access, no HTTP, no module-level state that
changes at request time. The HTTP handler in ``server.py`` owns the SQL; this
module owns validation, distance, radius tier selection, cursor integrity and
the privacy rules that decide what a client is allowed to see.

Privacy invariants (enforced by the callers and asserted by the tests):

* A post's precise coordinates are stored privately and are never serialised
  into an API response, a log line, a cursor, or a cache key. Public output is
  limited to a coarse distance bucket and a city-level label.
* A viewer's coordinates live for the duration of one query only. They are not
  persisted, logged, or encoded into the opaque cursor.
* Same-city fallback is city-level only. It is labelled as such and never
  presented as a measured distance.
"""

import base64
import hashlib
import json
import math
import re

# Bumped whenever eligibility, ordering, radius or cursor semantics change.
# Part of the cursor payload and of the client cache identity, so a stale
# cursor or cached page can never be reinterpreted under new rules.
NEARBY_ELIGIBILITY_VERSION = "nearby-geo-v1"

# Adaptive radius tiers, in kilometres, in ascending order.
#
# 1 km  - the same venue or campus block: "here right now".
# 5 km  - the surrounding neighbourhood / city sector.
# 25 km - the wider metro area, the outermost genuinely-local ring.
#
# The tiers are bounded on purpose: Nearby never runs an unbounded search.
# The first tier whose cumulative eligible-post count fills one page wins, and
# that tier is frozen into the cursor so pagination cannot change radius
# halfway through a walk.
NEARBY_RADIUS_TIERS_KM = (1.0, 5.0, 25.0)
NEARBY_MAX_RADIUS_KM = NEARBY_RADIUS_TIERS_KM[-1]

# A viewer fix worse than this is not "nearby": 5 km of horizontal error cannot
# support a 1 km radius tier. Rejected instead of silently degrading.
NEARBY_MAX_ACCURACY_M = 5000.0

# Upper bound on rows examined for one radius tier. Keeps a dense city from
# turning distance ordering into an unbounded scan. Ordering is applied in
# Python because neither SQLite nor the current PostgreSQL schema carries a
# geospatial extension, so the bound is explicit and documented.
NEARBY_MAX_SCAN_PER_TIER = 2000

NEARBY_CURSOR_MAX_LEN = 512

# Viewer coordinates are snapped to a fixed grid before any query runs, so two
# requests from positions inside the same cell are indistinguishable to the
# server. 0.005 degrees of latitude is roughly 555 m: fine enough for a 1 km
# "here right now" tier, coarse enough that repeated probing around a post
# cannot resolve its position. Combined with the per-identity rate limit this
# bounds how much a client can learn from many queries.
NEARBY_VIEWER_GRID_DEG = 0.005

# Worst-case distance between the real fix and the snapped cell centre. Half a
# cell is 0.0025 degrees; as latitude that is 278 m, and longitude is never
# wider than that, so a corner displacement is at most sqrt(278^2 + 278^2) =
# 393 m. Rounded up to 0.4 km so the bound is conservative everywhere (the
# longitude term only shrinks away from the equator).
NEARBY_VIEWER_GRID_MAX_DISPLACEMENT_KM = 0.4

EARTH_RADIUS_KM = 6371.0

CITY_SCOPE = "city"
RADIUS_SCOPE = "radius"
LOCATION_REQUIRED_SCOPE = "location_required"

_ENTITY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_TIMESTAMP_RE = re.compile(r"^[0-9T:\-+ .Z]{10,40}$")


class InvalidLocation(ValueError):
    """Raised when a location value is present but cannot be trusted."""


def _finite(value):
    """Return ``value`` as a finite float, or ``None`` when it is not one."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _blank(value):
    return value is None or (isinstance(value, str) and value.strip() == "")


def _validate_pair(lat, lon):
    if lat is None or lon is None:
        raise InvalidLocation("latitude and longitude must both be present")
    if not -90.0 <= lat <= 90.0:
        raise InvalidLocation("latitude out of range")
    if not -180.0 <= lon <= 180.0:
        raise InvalidLocation("longitude out of range")
    return lat, lon


def parse_viewer_location(lat_raw, lon_raw, accuracy_raw=None):
    """Validate a viewer-supplied location.

    Returns ``None`` when no location was supplied at all (the caller then
    answers with the explicit ``location_required`` scope rather than guessing
    a location or falling back to a circle label).

    Raises :class:`InvalidLocation` when a value is present but unusable, so an
    out-of-range or non-numeric coordinate is rejected instead of being
    coerced into a plausible one.
    """
    if _blank(lat_raw) and _blank(lon_raw):
        return None
    lat = _finite(lat_raw)
    lon = _finite(lon_raw)
    if lat is None or lon is None:
        raise InvalidLocation("latitude and longitude must be finite numbers")
    _validate_pair(lat, lon)

    accuracy = 0.0
    if not _blank(accuracy_raw):
        parsed = _finite(accuracy_raw)
        if parsed is None or parsed < 0:
            raise InvalidLocation("accuracy must be a non-negative number")
        accuracy = parsed
    if accuracy > NEARBY_MAX_ACCURACY_M:
        raise InvalidLocation("location accuracy is too imprecise for Nearby")
    return {"lat": lat, "lon": lon, "accuracy": accuracy}


def snap_viewer_location(location):
    """Snap a validated viewer fix to the query grid.

    Returns a new dict; the raw fix is never stored, logged or echoed. Snapping
    only coarsens the query origin, so it can never widen eligibility: every
    returned post is still inside a radius measured from a plausible point
    within the viewer's own cell.
    """
    if not location:
        return None
    step = NEARBY_VIEWER_GRID_DEG
    lat = round(float(location["lat"]) / step) * step
    lon = round(float(location["lon"]) / step) * step
    return {
        "lat": max(-90.0, min(90.0, lat)),
        "lon": max(-180.0, min(180.0, lon)),
        "accuracy": float(location.get("accuracy") or 0.0),
    }


def viewer_uncertainty_km(accuracy_m):
    """Conservative bound on how far the query origin may be from the true fix.

    GPS accuracy is a radius, and snapping to the grid adds up to
    ``NEARBY_VIEWER_GRID_MAX_DISPLACEMENT_KM``. Adding both gives a distance
    that is guaranteed not to understate the real distance to a post, so a
    label computed from it can never claim tighter proximity than the fix
    supports, and an eligibility radius computed from it is never widened.
    """
    try:
        accuracy = float(accuracy_m or 0.0)
    except (TypeError, ValueError):
        accuracy = 0.0
    return max(0.0, accuracy) / 1000.0 + NEARBY_VIEWER_GRID_MAX_DISPLACEMENT_KM


def conservative_distance_km(distance_km, uncertainty_km):
    """Distance from the snapped origin plus every known source of slop."""
    return max(0.0, float(distance_km)) + max(0.0, float(uncertainty_km))


def coords_from_text(raw):
    """Parse a stored ``location_coords`` value into ``(lat, lon)``.

    Accepts ``"lat,lon"`` and the legacy JSON object form. Returns ``None`` for
    empty, malformed or out-of-range values: a post with unusable coordinates
    is excluded from distance results, never given invented ones.
    """
    if _blank(raw):
        return None
    if isinstance(raw, dict):
        lat = _finite(raw.get("lat", raw.get("latitude")))
        lon = _finite(raw.get("lon", raw.get("lng", raw.get("longitude"))))
    else:
        text = str(raw).strip()
        if text.startswith("{"):
            try:
                payload = json.loads(text)
            except (ValueError, TypeError):
                return None
            if not isinstance(payload, dict):
                return None
            lat = _finite(payload.get("lat", payload.get("latitude")))
            lon = _finite(payload.get("lon", payload.get("lng", payload.get("longitude"))))
        else:
            parts = [part for part in text.replace(";", ",").split(",")]
            if len(parts) < 2:
                return None
            lat = _finite(parts[0])
            lon = _finite(parts[1])
    if lat is None or lon is None:
        return None
    try:
        return _validate_pair(lat, lon)
    except InvalidLocation:
        return None


def parse_publish_coordinates(raw_coords, raw_accuracy=None):
    """Validate coordinates supplied with a capture.

    Returns ``None`` when the capture carries no coordinates (the post is then
    simply not eligible for distance-based Nearby), or ``(lat, lon, accuracy)``
    when it does. Malformed or out-of-range values raise
    :class:`InvalidLocation` so the capture is rejected rather than stored with
    a coordinate that would later be trusted.
    """
    if _blank(raw_coords):
        return None
    pair = coords_from_text(raw_coords)
    if pair is None:
        raise InvalidLocation("coordinates must be a valid lat,lon pair")
    accuracy = 0.0
    if not _blank(raw_accuracy):
        parsed = _finite(raw_accuracy)
        if parsed is None or parsed < 0 or parsed > NEARBY_MAX_ACCURACY_M:
            raise InvalidLocation("accuracy must be between 0 and 5000 metres")
        accuracy = parsed
    return pair[0], pair[1], accuracy


def coords_to_text(lat, lon):
    """Canonical private text form, kept for backward compatibility."""
    return "%.6f,%.6f" % (float(lat), float(lon))


def haversine_km(coords1, coords2):
    """Great-circle distance in kilometres between two ``(lat, lon)`` pairs."""
    if not coords1 or not coords2:
        return None
    lat1, lon1 = float(coords1[0]), float(coords1[1])
    lat2, lon2 = float(coords2[0]), float(coords2[1])
    if lat1 == lat2 and lon1 == lon2:
        return 0.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2)
    a = min(1.0, max(0.0, a))
    return EARTH_RADIUS_KM * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def bounding_box(lat, lon, radius_km):
    """SQL-friendly ``(min_lat, max_lat, min_lon, max_lon)`` prefilter.

    The box is a superset of the true circle; the exact haversine test is
    applied afterwards. Longitude is widened by ``1/cos(lat)`` and clamped at
    +/-180, where the caller may examine a wrapped band only by narrowing the
    radius -- Nearby radii never reach the antimeridian for real product data,
    and clamping can only exclude candidates, never include a wrong one.
    """
    lat = float(lat)
    lon = float(lon)
    radius_km = float(radius_km)
    delta_lat = math.degrees(radius_km / EARTH_RADIUS_KM)
    cos_lat = math.cos(math.radians(max(-89.9, min(89.9, lat))))
    delta_lon = math.degrees(radius_km / (EARTH_RADIUS_KM * max(cos_lat, 1e-6)))
    min_lat = max(-90.0, lat - delta_lat)
    max_lat = min(90.0, lat + delta_lat)
    min_lon = max(-180.0, lon - delta_lon)
    max_lon = min(180.0, lon + delta_lon)
    return min_lat, max_lat, min_lon, max_lon


def select_radius_tier(distances_km, limit):
    """Choose the smallest tier whose cumulative count fills one page.

    ``distances_km`` are the distances of every eligible candidate inside the
    largest tier. Returns ``(tier_index, radius_km)``; when even the largest
    tier is short of ``limit`` the largest tier is returned so the caller can
    fall back to same-city content.
    """
    if not distances_km:
        return len(NEARBY_RADIUS_TIERS_KM) - 1, NEARBY_MAX_RADIUS_KM
    ordered = sorted(float(d) for d in distances_km)
    for index, radius in enumerate(NEARBY_RADIUS_TIERS_KM):
        count = 0
        for distance in ordered:
            if distance <= radius:
                count += 1
                if count >= limit:
                    return index, radius
            else:
                break
    return len(NEARBY_RADIUS_TIERS_KM) - 1, NEARBY_MAX_RADIUS_KM


def distance_bucket(distance_km):
    """Coarse, privacy-safe label for a measured distance."""
    if distance_km is None:
        return "Same city"
    distance = float(distance_km)
    if distance < 1.0:
        return "Within 1 km"
    if distance < 5.0:
        return "1-5 km"
    if distance < 25.0:
        return "5-25 km"
    return "Nearby"


def normalize_city_label(label):
    """Normalise a city label for comparison and display.

    Handles the product's existing capture labels ("Near Quad . Supaul",
    "Near Supaul", "Supaul, Bihar") without inventing a location: it only ever
    strips decoration from a label that was already stored.
    """
    if _blank(label):
        return ""
    text = str(label).strip()
    text = text.replace("\u00b7", "|").replace("\u2022", "|")
    # "Near Quad . Supaul" / "Near Quad - Supaul" use spaced separators.
    text = re.sub(r"\s+[.\u2013\u2014-]\s+", "|", text)
    text = re.sub(r"^near\s+", "", text, flags=re.IGNORECASE).strip()
    if "|" in text:
        text = text.split("|")[-1].strip()
    if "," in text:
        text = text.split(",")[0].strip()
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def city_scope_hash(city):
    """Short opaque digest of a city label for the cursor payload.

    The cursor is client-visible. A digest keeps the viewer's coarse city out of
    it while still detecting a mid-pagination city change.
    """
    normalised = normalize_city_label(city).lower()
    if not normalised:
        return ""
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:12]


def public_location_label(city, scope, distance_km=None):
    """The only location string a Nearby response may carry."""
    parts = []
    city_label = normalize_city_label(city)
    if city_label:
        parts.append(city_label)
    if scope == CITY_SCOPE:
        parts.append("Same city")
    else:
        parts.append(distance_bucket(distance_km))
    return " \u00b7 ".join(parts)


def encode_nearby_cursor(payload):
    """Encode a validated cursor dict as an opaque URL-safe string."""
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_nearby_cursor(cursor_str):
    """Decode and validate a Nearby cursor.

    Returns ``None`` for anything malformed, oversized, from another
    eligibility version, from another radius tier set, or carrying an
    unparseable tie-breaker. A rejected cursor makes the caller serve the first
    page: it can only ever cause a restart, never an eligibility bypass,
    because the full predicate is re-applied on every page.
    """
    if _blank(cursor_str) or not isinstance(cursor_str, str):
        return None
    if len(cursor_str) > NEARBY_CURSOR_MAX_LEN:
        return None
    try:
        padded = cursor_str + "=" * (-len(cursor_str) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, TypeError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("v") != NEARBY_ELIGIBILITY_VERSION:
        return None
    mode = data.get("m")
    if mode not in (RADIUS_SCOPE, CITY_SCOPE):
        return None
    timestamp = data.get("ts")
    if not isinstance(timestamp, str) or not _TIMESTAMP_RE.match(timestamp):
        return None
    entity_id = data.get("id")
    if not isinstance(entity_id, str) or not _ENTITY_ID_RE.match(entity_id):
        return None

    cursor = {"v": NEARBY_ELIGIBILITY_VERSION, "m": mode, "ts": timestamp, "id": entity_id}
    if mode == RADIUS_SCOPE:
        tier = data.get("t")
        if not isinstance(tier, int) or isinstance(tier, bool):
            return None
        if not 0 <= tier < len(NEARBY_RADIUS_TIERS_KM):
            return None
        distance = _finite(data.get("d"))
        if distance is None or distance < 0 or distance > NEARBY_MAX_RADIUS_KM + 1.0:
            return None
        cursor["t"] = tier
        cursor["d"] = distance
    else:
        city_hash = data.get("ch")
        if not isinstance(city_hash, str) or not re.match(r"^[0-9a-f]{12}$", city_hash):
            return None
        cursor["ch"] = city_hash
    return cursor


def after_radius_cursor(distance_km, created_at, entity_id, cursor):
    """True when a radius-ordered row sorts strictly after the cursor row.

    Ordering is (distance asc, created_at desc, id desc); the compound
    tie-breaker keeps pages stable when several posts share a timestamp or a
    distance.
    """
    if not cursor or cursor.get("m") != RADIUS_SCOPE:
        return True
    cursor_distance = float(cursor.get("d") or 0.0)
    distance = float(distance_km)
    if abs(distance - cursor_distance) > 1e-9:
        return distance > cursor_distance
    cursor_ts = str(cursor.get("ts") or "")
    cursor_id = str(cursor.get("id") or "")
    timestamp = str(created_at or "")
    if timestamp != cursor_ts:
        return timestamp < cursor_ts
    return str(entity_id or "") < cursor_id


def after_city_cursor(created_at, entity_id, cursor):
    """True when a (created_at desc, id desc) row sorts after a city cursor."""
    if not cursor or cursor.get("m") != CITY_SCOPE:
        return True
    cursor_ts = str(cursor.get("ts") or "")
    cursor_id = str(cursor.get("id") or "")
    timestamp = str(created_at or "")
    if timestamp != cursor_ts:
        return timestamp < cursor_ts
    return str(entity_id or "") < cursor_id


def sort_radius_rows(rows):
    """Deterministic (distance asc, created_at desc, id desc) ordering."""
    rows.sort(key=lambda row: (str(row.get("created_at") or ""), str(row.get("id") or "")), reverse=True)
    rows.sort(key=lambda row: float(row.get("_distance_km") or 0.0))
    return rows


def sort_city_rows(rows):
    """Deterministic (created_at desc, id desc) ordering for city fallback."""
    rows.sort(key=lambda row: (str(row.get("created_at") or ""), str(row.get("id") or "")), reverse=True)
    return rows
