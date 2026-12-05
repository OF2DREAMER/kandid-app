#!/usr/bin/env python3
"""Read-only verification that production serves an expected Git commit's assets.

Proves, without any write access, that the deployed static surface is byte-for-
byte the surface of one specific commit:

    python3 scripts/verify_deploy.py <expected_commit_sha>

What it checks
--------------
1. ``/health`` reports the expected build commit (``commit`` field).
2. Every asset in ``MANIFEST`` matches the Git blob for that exact commit.
3. The SPA shell (``/``) carries the expected ``build-commit`` meta tag and
   content-derived ``?v=`` keys for every local JS/CSS asset it references.
4. Paths that must redirect (``/index.html`` -> ``/``) and paths that must stay
   closed (``/requirements.txt`` -> 403) still behave that way.

Rules
-----
* Read-only: only HTTP GET requests, and only local ``git cat-file`` reads.
* A missing, errored or unexpected response is always a failure, never a skip.
* An expected 301/403 is an access-control assertion, never an asset match.
* Exit code 0 only when every check passes.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "https://kandid-app-1.onrender.com"
DEFAULT_TIMEOUT = 20.0
DEFAULT_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

EXIT_OK = 0
EXIT_MISMATCH = 1
EXIT_USAGE = 2

COMMIT_ARG_RE = re.compile(r"^[0-9a-fA-F]{40}$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an assertion to observe, never something to follow silently."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)
BUILD_META_RE = re.compile(r'<meta name="build-commit" content="([^"]*)"')
ASSET_REF_RE = re.compile(
    r'(?P<prefix>\b(?:src|href)=")'
    r'(?P<path>/[^"?#\s]+?\.(?:js|css))'
    r'(?P<query>\?[^"]*)?'
    r'(?P<suffix>")'
)
ASSET_QUERY_RE = re.compile(r'(\b(?:src|href)="/[^"?#\s]+?\.(?:js|css))\?[^"]*(")')
BUILD_META_STRIP_RE = re.compile(r'\n[ \t]*<meta name="build-commit" content="[^"]*">')


class Entry:
    """One thing production must serve for the expected commit."""

    def __init__(self, url_path, blob_path, kind, expect_status=200, expect_location=None):
        self.url_path = url_path
        self.blob_path = blob_path
        self.kind = kind
        self.expect_status = expect_status
        self.expect_location = expect_location


MANIFEST = (
    Entry("/", "index.html", "generated_index"),
    Entry("/app_core.js", "app_core.js", "asset"),
    Entry("/style.css", "style.css", "asset"),
    Entry("/tailwind.compiled.css", "tailwind.compiled.css", "asset"),
    Entry("/observability.js", "observability.js", "asset"),
    Entry("/admin.js", "admin.js", "asset"),
    Entry("/manifest.json", "manifest.json", "asset"),
    Entry("/robots.txt", "robots.txt", "asset"),
    Entry("/sitemap.xml", "sitemap.xml", "asset"),
    Entry("/favicon.svg", "favicon.svg", "asset"),
    Entry("/icon-192.png", "icon-192.png", "asset"),
    Entry("/sw.js", "sw.js", "asset"),
)

ACCESS_CONTROL = (
    Entry("/index.html", "index.html", "redirect", expect_status=301, expect_location="/"),
    Entry("/requirements.txt", "requirements.txt", "forbidden", expect_status=403),
)


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def normalize_shell(text):
    """Strip the build identity tag and asset keys so served bytes compare to the blob."""
    return ASSET_QUERY_RE.sub(r"\1\2", BUILD_META_STRIP_RE.sub("", text))


def asset_version_from_bytes(data):
    return sha256_hex(data)[:12]


def git_blob(repo, commit, path):
    """Return a blob's bytes, or raise RuntimeError with a clear message."""
    result = subprocess.run(
        ["git", "-C", repo, "cat-file", "blob", "%s:%s" % (commit, path)],
        capture_output=True,
    )
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError("cannot read %s at %s: %s" % (path, commit[:12], message[-1] if message else "unknown error"))
    return result.stdout


def commit_exists(repo, commit):
    result = subprocess.run(
        ["git", "-C", repo, "cat-file", "-e", "%s^{commit}" % commit],
        capture_output=True,
    )
    return result.returncode == 0


def http_get(base_url, url_path, timeout):
    """GET a path with response caching disabled. Returns (status, headers, body)."""
    url = base_url.rstrip("/") + url_path
    request = urllib.request.Request(
        url,
        headers={
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "User-Agent": "kindid-verify-deploy/1.0",
        },
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers or {}), error.read()
    except urllib.error.URLError as error:
        raise RuntimeError("cannot reach %s: %s" % (url, error.reason))


class Report:
    def __init__(self):
        self.failures = []
        self.checks = 0

    def ok(self, label, detail=""):
        self.checks += 1
        print("  OK    %-34s %s" % (label, detail))

    def fail(self, label, reason):
        self.checks += 1
        self.failures.append((label, reason))
        print("  FAIL  %-34s %s" % (label, reason))


def check_health(report, base_url, expected, timeout):
    try:
        status, _, body = http_get(base_url, "/health", timeout)
    except RuntimeError as error:
        report.fail("/health", str(error))
        return
    if status != 200:
        report.fail("/health", "expected HTTP 200, got %d" % status)
        return
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        report.fail("/health", "response is not JSON")
        return
    if "commit" not in payload:
        report.fail("/health", "no 'commit' field: deploy predates build identity")
        return
    reported = str(payload.get("commit", "")).strip().lower()
    if reported == expected:
        report.ok("/health commit", expected)
    elif reported in ("", "unknown"):
        report.fail("/health commit", "reports %r (build identity unavailable in the deployed env)" % reported)
    else:
        report.fail("/health commit", "reports %s, expected %s" % (reported, expected))
    if payload.get("version") and str(payload.get("version")).lower() == expected:
        report.fail("/health version", "product version equals the commit id; identity fields are conflated")


def check_asset(report, base_url, entry, expected, repo, timeout):
    label = entry.url_path
    try:
        blob = git_blob(repo, expected, entry.blob_path)
    except RuntimeError as error:
        report.fail(label, str(error))
        return
    try:
        status, headers, body = http_get(base_url, entry.url_path, timeout)
    except RuntimeError as error:
        report.fail(label, str(error))
        return
    if status != 200:
        report.fail(label, "expected HTTP 200, got %d (asset missing or not public)" % status)
        return
    if body == blob:
        report.ok(label, "%d bytes, sha256=%s" % (len(body), sha256_hex(body)[:12]))
        return
    report.fail(
        label,
        "content differs: served %d bytes sha256=%s, commit has %d bytes sha256=%s"
        % (len(body), sha256_hex(body)[:12], len(blob), sha256_hex(blob)[:12]),
    )


def check_generated_index(report, base_url, entry, expected, repo, timeout):
    label = entry.url_path
    try:
        blob = git_blob(repo, expected, entry.blob_path)
    except RuntimeError as error:
        report.fail(label, str(error))
        return
    try:
        status, _, body = http_get(base_url, entry.url_path, timeout)
    except RuntimeError as error:
        report.fail(label, str(error))
        return
    if status != 200:
        report.fail(label, "expected HTTP 200, got %d" % status)
        return
    try:
        served_text = body.decode("utf-8")
        expected_text = blob.decode("utf-8")
    except UnicodeDecodeError:
        report.fail(label, "shell is not valid UTF-8")
        return

    meta = BUILD_META_RE.search(served_text)
    if not meta:
        report.fail(label + " build meta", "no <meta name=\"build-commit\"> in served shell")
    elif meta.group(1).strip().lower() == expected:
        report.ok(label + " build meta", expected)
    else:
        report.fail(label + " build meta", "reports %r, expected %s" % (meta.group(1), expected))

    served_keys = {}
    for match in ASSET_REF_RE.finditer(served_text):
        asset_path = match.group("path")
        query = match.group("query") or ""
        served_keys[asset_path] = query

    if not served_keys:
        report.fail(label + " asset keys", "shell references no local JS/CSS assets")
    for asset_path, query in sorted(served_keys.items()):
        try:
            asset_blob = git_blob(repo, expected, asset_path.lstrip("/"))
        except RuntimeError as error:
            report.fail(label + " asset key " + asset_path, str(error))
            continue
        expected_key = "?v=" + asset_version_from_bytes(asset_blob)
        if query == expected_key:
            report.ok(label + " key " + asset_path, expected_key)
        elif not query:
            report.fail(label + " key " + asset_path, "no content-derived ?v= key in served HTML")
        else:
            report.fail(
                label + " key " + asset_path,
                "served %s, content %s (stale cache key)" % (query, expected_key),
            )

    if normalize_shell(served_text) == normalize_shell(expected_text):
        report.ok(label + " body", "matches commit after identity normalization")
    else:
        served_norm = normalize_shell(served_text)
        expected_norm = normalize_shell(expected_text)
        report.fail(
            label + " body",
            "differs from commit beyond build identity: served %d bytes sha256=%s, commit %d bytes sha256=%s"
            % (len(served_norm), sha256_hex(served_norm.encode())[:12],
               len(expected_norm), sha256_hex(expected_norm.encode())[:12]),
        )


def check_access_control(report, base_url, entry, timeout):
    label = entry.url_path
    try:
        status, headers, _ = http_get(base_url, entry.url_path, timeout)
    except RuntimeError as error:
        report.fail(label, str(error))
        return
    if status != entry.expect_status:
        report.fail(label, "expected HTTP %d, got %d" % (entry.expect_status, status))
        return
    if entry.kind == "redirect":
        location = str(headers.get("Location", "")).rstrip("/") or "/"
        if location == entry.expect_location:
            report.ok(label, "%d -> %s" % (status, location))
        else:
            report.fail(label, "301 to %r, expected %r" % (location, entry.expect_location))
        return
    report.ok(label, "%d (access control intact)" % status)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Verify production serves an expected commit (read-only).")
    parser.add_argument("commit", help="expected full 40-character commit SHA")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="production origin (default: %s)" % DEFAULT_BASE_URL)
    parser.add_argument("--repo", default=DEFAULT_REPO, help="local git repository (default: this project)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="per-request timeout in seconds")
    args = parser.parse_args(argv)

    if not COMMIT_ARG_RE.match(args.commit):
        print("error: %r is not a full 40-character commit SHA" % args.commit, file=sys.stderr)
        return EXIT_USAGE
    expected = args.commit.lower()

    # A repository can be a normal checkout, a worktree (where .git is a file)
    # or a bare repo, so ask Git rather than stat a path.
    git_probe = subprocess.run(
        ["git", "-C", args.repo, "rev-parse", "--git-dir"],
        capture_output=True,
    )
    if git_probe.returncode != 0:
        print("error: %s is not a git repository" % args.repo, file=sys.stderr)
        return EXIT_USAGE
    if not commit_exists(args.repo, expected):
        print("error: commit %s not found in %s" % (expected, args.repo), file=sys.stderr)
        return EXIT_USAGE

    print("Verifying %s against %s" % (args.base_url, expected))
    report = Report()

    print("build identity")
    check_health(report, args.base_url, expected, args.timeout)

    print("static assets")
    for entry in MANIFEST:
        if entry.kind == "asset":
            check_asset(report, args.base_url, entry, expected, args.repo, args.timeout)
        elif entry.kind == "generated_index":
            check_generated_index(report, args.base_url, entry, expected, args.repo, args.timeout)

    print("access control")
    for entry in ACCESS_CONTROL:
        check_access_control(report, args.base_url, entry, args.timeout)

    print("")
    if report.failures:
        print("FAILED: %d of %d checks did not pass" % (len(report.failures), report.checks))
        for label, reason in report.failures:
            print("  - %s: %s" % (label, reason))
        return EXIT_MISMATCH
    print("PASSED: %d checks; production matches %s" % (report.checks, expected))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
