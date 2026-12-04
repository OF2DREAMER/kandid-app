#!/usr/bin/env python3
"""Release identity and content-derived asset versioning for Kindid.

Two deliberately separate concepts:

``build commit``
    The exact Git commit this process was built from. Render injects
    ``RENDER_GIT_COMMIT`` on every deploy; that value is the only accepted
    source of build identity.

``product version``
    The human/API version string (for example ``v5.2.2``). It is *not* a build
    identifier and is never substituted for one.

When the environment variable is absent or unusable, the build commit is
reported as ``unknown``. Nothing is guessed and no SHA is invented.

Asset query keys are derived from asset *content*: identical bytes always give
identical keys, and any content change gives a new key. Keys are read from disk
and are deterministic, never random and never incremented by hand.
"""

import hashlib
import os
import re
import threading

BUILD_COMMIT_ENV = "RENDER_GIT_COMMIT"
BUILD_COMMIT_UNKNOWN = "unknown"
BUILD_COMMIT_SOURCE = BUILD_COMMIT_ENV
BUILD_COMMIT_SOURCE_UNAVAILABLE = "unavailable"

BUILD_META_NAME = "build-commit"
ASSET_VERSION_LENGTH = 12

# A build identity is a complete SHA-1 (40) or SHA-256 (64) digest. Abbreviated
# or truncated values are rejected rather than guessed at.
_COMMIT_ID_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_SAFE_META_VALUE_RE = re.compile(r"^[0-9a-zA-Z][0-9a-zA-Z._-]{0,63}$")

# Same-origin mutable assets referenced from the SPA shell, with or without an
# existing query string: src="/app_core.js?v=3.4.1", href="/style.css".
_ASSET_REF_RE = re.compile(
    r'(?P<prefix>\b(?:src|href)=")'
    r'(?P<path>/[^"?#\s]+?\.(?:js|css))'
    r'(?P<query>\?[^"]*)?'
    r'(?P<suffix>")'
)

_BUILD_META_RE = re.compile(
    r'\n[ \t]*<meta name="' + BUILD_META_NAME + r'" content="[^"]*">'
)

_version_cache = {}
_version_cache_lock = threading.Lock()


def normalize_build_commit(value):
    """Return a lower-case commit id, or ``None`` when the value is unusable."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or not _COMMIT_ID_RE.match(candidate):
        return None
    return candidate.lower()


def get_build_commit(environ=None):
    """Build commit for this process: a verified SHA, else ``unknown``."""
    env = os.environ if environ is None else environ
    return normalize_build_commit(env.get(BUILD_COMMIT_ENV)) or BUILD_COMMIT_UNKNOWN


def get_build_commit_source(environ=None):
    """Where the build commit came from, so ``unknown`` is never ambiguous."""
    env = os.environ if environ is None else environ
    if normalize_build_commit(env.get(BUILD_COMMIT_ENV)):
        return BUILD_COMMIT_SOURCE
    return BUILD_COMMIT_SOURCE_UNAVAILABLE


def asset_content_version(fs_path, length=ASSET_VERSION_LENGTH):
    """SHA-256 of an asset's bytes, truncated to a stable cache-key length."""
    digest = hashlib.sha256()
    with open(fs_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(131072), b""):
            digest.update(chunk)
    return digest.hexdigest()[:length]


def get_asset_version(fs_path, length=ASSET_VERSION_LENGTH):
    """``asset_content_version`` memoized on (path, size, mtime) for cheap serving."""
    try:
        stat = os.stat(fs_path)
    except OSError:
        return None
    cache_key = (os.path.abspath(fs_path), stat.st_size, stat.st_mtime_ns, length)
    with _version_cache_lock:
        cached = _version_cache.get(cache_key)
    if cached:
        return cached
    try:
        version = asset_content_version(fs_path, length=length)
    except OSError:
        return None
    with _version_cache_lock:
        _version_cache[cache_key] = version
    return version


def _safe_meta_value(value):
    text = "" if value is None else str(value).strip()
    if not _SAFE_META_VALUE_RE.match(text):
        return BUILD_COMMIT_UNKNOWN
    return text


def build_meta_tag(commit=None):
    """``<meta name="build-commit" content="...">`` for the SPA shell."""
    resolved = get_build_commit() if commit is None else _safe_meta_value(commit)
    return '<meta name="%s" content="%s">' % (BUILD_META_NAME, resolved)


def render_index_html(html_text, static_dir, commit=None):
    """Return the SPA shell with build identity and content-derived asset keys.

    The file on disk keeps human-readable fallback query values. This function is
    the single place where *served* HTML receives its real keys, so every route
    that serves the shell (``/``, invite links, OG previews) stays consistent.

    Assets that are not present on disk are left exactly as written: a version is
    never invented for a file the server cannot hash.
    """
    def _replace(match):
        asset_path = match.group("path")
        fs_path = os.path.join(static_dir, asset_path.lstrip("/"))
        if not os.path.isfile(fs_path):
            return match.group(0)
        version = get_asset_version(fs_path)
        if not version:
            return match.group(0)
        return "%s%s?v=%s%s" % (
            match.group("prefix"),
            asset_path,
            version,
            match.group("suffix"),
        )

    rendered = _ASSET_REF_RE.sub(_replace, html_text)
    tag = build_meta_tag(commit)

    if _BUILD_META_RE.search(rendered):
        rendered = _BUILD_META_RE.sub("\n  " + tag, rendered, count=1)
    elif "</title>" in rendered:
        rendered = rendered.replace("</title>", "</title>\n  " + tag, 1)
    elif "<head>" in rendered:
        rendered = rendered.replace("<head>", "<head>\n  " + tag, 1)

    return rendered
