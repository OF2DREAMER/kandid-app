#!/usr/bin/env python3
"""P0 regression tests for access-log redaction and profile exception hiding.

Covers the four corrective findings:
  F-01-R1  Path normalization variants (backslashes, duplicate slashes, dot segments,
           encoded/repeated separators, absolute and scheme-relative targets).
  F-01-R2  Fragments and unusual queries (encoded '=', semicolons, duplicate keys,
           nested redirects, malformed escapes).
  F-01-R3  Bounded decoding (1..10 rounds, unresolved deeper encoding) and
           coordinate redaction, including encoded keys and values.
  F-02-R1  Profile route exceptions stay generic when log_operational_event itself
           throws, the connection is closed, and no secondary logging exception leaks.

Tests use the real KandidHandler over a local HTTP server and a disposable SQLite
database. No production services are contacted.
"""

import contextlib
import io
import json
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import quote

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server  # noqa: E402

SENTINEL = "P0_SECRET_SENTINEL_7f3a9c"
LOG_HELPER_SENTINEL = "P0_LOG_HELPER_SECRET_b4e2d1"
COORD_LAT = "12.971698"
COORD_LON = "77.594612"


def _encode_rounds(value, rounds):
    encoded = value
    for _ in range(rounds):
        encoded = quote(encoded, safe="")
    return encoded


class _TrackingConnection:
    def __init__(self, real_conn):
        self._real = real_conn
        self.close_count = 0
        self.closed = False

    def cursor(self):
        return self._real.cursor()

    def close(self):
        self.close_count += 1
        if not self.closed:
            self._real.close()
            self.closed = True

    def __getattr__(self, name):
        return getattr(self._real, name)


class _FailingConnection:
    def __init__(self, error):
        self.error = error
        self.close_count = 0

    def cursor(self):
        raise self.error

    def close(self):
        self.close_count += 1


class P0AccessLogAndProfileErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_p0_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kandid_p0.db")
        server.init_db()

        conn = server.get_db()
        conn.execute(
            "INSERT OR REPLACE INTO users "
            "(id, email, handle, name, password_hash, salt, profile_visibility) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("u_p0_public", "p0public@example.test", "p0_public", "P0 Public", "hash", "salt", "public"),
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS campus_events (id TEXT PRIMARY KEY, title TEXT DEFAULT '')"
        )
        conn.commit()
        conn.close()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.KandidHandler)
        cls.host, cls.port = "127.0.0.1", cls.httpd.server_address[1]
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        finally:
            server.DB_FILE = cls._orig_db
            server.DATABASE_URL = cls._orig_url
            shutil.rmtree(cls._tmpdir, ignore_errors=True)

    # ---- helpers ---------------------------------------------------------
    def _raw_request(self, target, method="GET", timeout=10, port=None):
        request_port = self.port if port is None else port
        request = (
            f"{method} {target} HTTP/1.1\r\n"
            f"Host: {self.host}:{request_port}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("latin-1")
        with socket.create_connection((self.host, request_port), timeout=timeout) as sock:
            sock.sendall(request)
            chunks = []
            while True:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
        return b"".join(chunks)

    def _capture_request(self, target, method="GET", port=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            raw = self._raw_request(target, method, port=port)
        return raw, out.getvalue() + err.getvalue()

    def _assert_common_log(self, logs, forbidden):
        self.assertIn("GET ", logs)
        self.assertIn("HTTP/", logs)
        lowered = logs.lower()
        for value in forbidden:
            self.assertNotIn(value.lower(), lowered, f"leaked {value!r} in logs: {logs!r}")

    def _status_from_raw(self, raw):
        first = raw.split(b"\r\n", 1)[0]
        parts = first.split(b" ")
        self.assertGreaterEqual(len(parts), 2, first)
        return int(parts[1])

    def _json_body_from_raw(self, raw):
        body = raw.partition(b"\r\n\r\n")[2]
        return json.loads(body.decode("utf-8"))

    # ---- F-01-R1: path normalization and target forms --------------------
    def test_01_f01_r1_path_normalization_and_unusual_targets_do_not_leak(self):
        cases = [
            ("backslash_invite", f"/invite\\{SENTINEL}"),
            ("backslash_i", f"/i\\{SENTINEL}"),
            ("encoded_backslash_invite", f"/invite%5C{SENTINEL}"),
            ("duplicate_slash_invite", f"//invite/{SENTINEL}"),
            ("triple_slash_invite", f"///invite/{SENTINEL}"),
            ("internal_duplicate_slashes", f"/api//invite//preview//{SENTINEL}"),
            ("dot_segment_before_invite", f"/foo/../invite/{SENTINEL}"),
            ("dot_segment_after_invite", f"/invite/../{SENTINEL}"),
            ("dotdot_inside_preview", f"/api/invite/preview/../{SENTINEL}"),
            ("encoded_dot_segment", f"/foo/%2e%2e/invite/{SENTINEL}"),
            ("encoded_separator_invite", f"/invite%2F{SENTINEL}"),
            ("double_encoded_separator", f"/invite%252F{SENTINEL}"),
            ("semicolon_invite_segment", f"/invite;bypass=1/{SENTINEL}"),
            ("absolute_http_invite", f"http://example.test/invite/{SENTINEL}"),
            ("absolute_https_preview", f"https://example.test/api/invite/preview?code={SENTINEL}"),
            ("scheme_relative_invite", f"//example.test/invite/{SENTINEL}"),
            ("scheme_relative_plain", f"//example.test/{SENTINEL}"),
            ("encoded_absolute_url", "/" + _encode_rounds(f"x/http://example.test/invite/{SENTINEL}", 2)),
            ("encoded_invite_word", f"/%69nvite/{SENTINEL}"),
            ("mixed_case_invite", f"/InViTe/{SENTINEL}"),
            ("i_path", f"/i/{SENTINEL}"),
            ("preview_path", f"/api/invite/preview/{SENTINEL}"),
        ]
        for name, target in cases:
            with self.subTest(case=name):
                _raw, logs = self._capture_request(target)
                self._assert_common_log(logs, [SENTINEL])
                self.assertIn("[redacted]", logs)

    # ---- F-01-R2: fragments and unusual query forms ----------------------
    def test_02_f01_r2_fragments_and_unusual_queries_do_not_leak(self):
        cases = [
            ("fragment_only_token", f"/api/feed#token={SENTINEL}"),
            ("fragment_invite", f"/api/feed#/invite/{SENTINEL}"),
            ("fragment_after_query", f"/invite/{SENTINEL}#fragment"),
            ("encoded_fragment", f"/api/feed?q=x%23token%3D{SENTINEL}"),
            ("encoded_equals_token", f"/api/feed?token%3D{SENTINEL}"),
            ("encoded_equals_mixed_key", f"/api/feed?%74oken%3D{SENTINEL}"),
            ("semicolon_leading_token", f"/api/feed?;token={SENTINEL}"),
            ("semicolon_leading_code", f"/api/feed?;code={SENTINEL}"),
            ("semicolon_between_pairs", f"/api/feed?circle=nearby;token={SENTINEL}"),
            ("mixed_case_keys", f"/api/feed?ToKeN={SENTINEL}&CoDe={SENTINEL}"),
            ("duplicate_token_keys", f"/api/feed?token={SENTINEL}&token={SENTINEL}"),
            ("duplicate_mixed_keys", f"/api/feed?Token={SENTINEL}&token={SENTINEL}&circle=nearby"),
            ("invite_code_key", f"/api/feed?invite_code={SENTINEL}"),
            ("reset_token_key", f"/api/feed?reset_token={SENTINEL}"),
            ("nested_redirect_invite", f"/api/feed?next=%2Finvite%2F{SENTINEL}"),
            ("nested_redirect_https", f"/api/feed?redirect=https%3A%2F%2Fexample.test%2Finvite%2F{SENTINEL}"),
            ("nested_redirect_encoded_3x", f"/api/feed?next={_encode_rounds('/invite/' + SENTINEL, 3)}"),
            ("nested_redirect_query_token", f"/api/feed?next=%2Fapi%2Ffeed%3Ftoken%3D{SENTINEL}"),
            ("nested_encoded_amp", f"/api/feed?q=x%26token%3D{SENTINEL}"),
            ("whitespace_encoded_value", f"/api/feed?q={SENTINEL}%20tail"),
            ("backslash_delimited_value", f"/api/feed?token\\={SENTINEL}"),
            ("backslash_in_value", f"/api/feed?q={SENTINEL}\\tail"),
            ("malformed_percent", f"/api/feed?token=%ZZ{SENTINEL}"),
            ("malformed_percent_path", f"/invite/%ZZ{SENTINEL}"),
            ("empty_sensitive_value_adjacent_safe", f"/api/feed?token=&circle=nearby"),
        ]
        for name, target in cases:
            with self.subTest(case=name):
                _raw, logs = self._capture_request(target)
                self._assert_common_log(logs, [SENTINEL])

    # ---- F-01-R3: bounded decoding and coordinate redaction --------------
    def test_03_f01_r3_bounded_decode_1_to_10_rounds(self):
        for rounds in range(1, 11):
            with self.subTest(rounds=rounds):
                invite_target = "/" + _encode_rounds("invite/" + SENTINEL, rounds)
                _raw, logs = self._capture_request(invite_target)
                self._assert_common_log(logs, [SENTINEL])

                token_target = "/api/feed?token=" + _encode_rounds(SENTINEL, rounds)
                _raw, logs = self._capture_request(token_target)
                self._assert_common_log(logs, [SENTINEL])

                key_target = "/api/feed?" + _encode_rounds("token", rounds) + "=" + SENTINEL
                _raw, logs = self._capture_request(key_target)
                self._assert_common_log(logs, [SENTINEL])

    def test_04_f01_r3_unresolved_encoding_beyond_limit_fails_closed(self):
        for rounds in (11, 12, 15):
            with self.subTest(rounds=rounds):
                for target in (
                    "/" + _encode_rounds("invite/" + SENTINEL, rounds),
                    "/api/feed?token=" + _encode_rounds(SENTINEL, rounds),
                    "/api/invite/preview/" + _encode_rounds(SENTINEL, rounds),
                ):
                    _raw, logs = self._capture_request(target)
                    self._assert_common_log(logs, [SENTINEL])
                    self.assertIn("[redacted]", logs)

    def test_05_f01_r3_coordinate_redaction_encoded_and_normal(self):
        targets = [
            f"/api/feed?circle=nearby&lat={COORD_LAT}&lon={COORD_LON}&accuracy=20",
            f"/api/feed?circle=nearby&%6cat={COORD_LAT}&%6con={COORD_LON}&accuracy=20",
            f"/api/feed?circle=nearby&{_encode_rounds('lat', 3)}={_encode_rounds(COORD_LAT, 3)}"
            f"&{_encode_rounds('lon', 3)}={_encode_rounds(COORD_LON, 3)}",
            f"/api/feed?next=%2Fapi%2Ffeed%3Flat%3D{COORD_LAT}%26lon%3D{COORD_LON}",
            f"/api/feed?lat={_encode_rounds(COORD_LAT, 10)}&lon={_encode_rounds(COORD_LON, 10)}",
            f"/api/feed#lat={COORD_LAT}&lon={COORD_LON}",
            f"/api/feed?lat\\={COORD_LAT}&lon\\={COORD_LON}",
        ]
        for target in targets:
            with self.subTest(target=target):
                _raw, logs = self._capture_request(target)
                self._assert_common_log(logs, [SENTINEL, COORD_LAT, COORD_LON])
                self.assertIn("[redacted]", logs)

    def test_06_safe_ordinary_request_information_remains_readable(self):
        target = "/api/feed?circle=nearby&limit=20"
        raw, logs = self._capture_request(target)
        self.assertEqual(self._status_from_raw(raw), 200)
        self.assertIn(f"GET {target} HTTP/1.1", logs)
        self.assertIn("/api/feed", logs)
        self.assertIn("circle=nearby", logs)
        self.assertIn("limit=20", logs)

        raw, logs = self._capture_request("/api/invite/preview?code=" + SENTINEL)
        self.assertIn("GET /api/invite/preview?code=[redacted] HTTP/1.1", logs)
        self.assertNotIn(SENTINEL, logs)

        self.assertEqual(server.sanitize_request_line_for_log("OPTIONS * HTTP/1.1"), "OPTIONS * HTTP/1.1")

    # ---- F-02-R1: profile error handling and logging failure -------------
    def _profile_request(self, target="/api/user/profile?user_id=u_p0_public"):
        return self._capture_request(target)

    def test_07_profile_normal_200_401_404_and_connection_close(self):
        cases = [
            ("/api/user/profile?user_id=u_p0_public", 200),
            ("/api/user/profile", 401),
            ("/api/user/profile?user_id=missing_p0_user", 404),
        ]
        original_get_db = server.get_db
        for target, expected_status in cases:
            with self.subTest(target=target):
                created = []

                def _tracked_get_db():
                    tracking = _TrackingConnection(original_get_db())
                    created.append(tracking)
                    return tracking

                with patch("server.get_db", side_effect=_tracked_get_db):
                    raw, logs = self._profile_request(target)
                self.assertEqual(self._status_from_raw(raw), expected_status)
                self.assertEqual(len(created), 1)
                self.assertEqual(created[0].close_count, 1)
                self.assertTrue(created[0].closed)
                self.assertNotIn("Traceback", logs)
        raw, _logs = self._profile_request("/health")
        self.assertEqual(self._status_from_raw(raw), 200)

    def test_08_profile_exception_hides_secret_and_cleans_connection(self):
        error = RuntimeError(
            f"PROFILE_DB_SECRET {SENTINEL} SELECT * FROM users /srv/kandid/server.py"
        )
        failing = _FailingConnection(error)
        with patch("server.get_db", return_value=failing):
            raw, logs = self._profile_request("/api/user/profile?user_id=u_p0_public")
        self.assertEqual(self._status_from_raw(raw), 500)
        self.assertEqual(
            self._json_body_from_raw(raw),
            {"success": False, "error": "Internal server error"},
        )
        self.assertEqual(failing.close_count, 1)
        response_text = raw.decode("utf-8", errors="replace").lower()
        for value in (
            SENTINEL, "PROFILE_DB_SECRET", "Select *", "server.py",
            "Traceback", "RuntimeError",
        ):
            self.assertNotIn(value.lower(), response_text)
        lowered = logs.lower()
        for value in (SENTINEL, "PROFILE_DB_SECRET", "Select *", "server.py", "Traceback"):
            self.assertNotIn(value.lower(), lowered, logs)
        self.assertIn("profile_route_exception", logs)
        self.assertIn('"exception_type": "RuntimeError"', logs)

    def test_09_profile_exception_when_logging_helper_throws(self):
        error = RuntimeError(
            f"PROFILE_DB_SECRET {SENTINEL} SELECT * FROM users /srv/kandid/server.py"
        )
        failing = _FailingConnection(error)
        with patch("server.get_db", return_value=failing), patch(
            "server.log_operational_event",
            side_effect=RuntimeError(f"logging helper failed {LOG_HELPER_SENTINEL}"),
        ):
            raw, logs = self._profile_request("/api/user/profile?user_id=u_p0_public")
        self.assertEqual(self._status_from_raw(raw), 500)
        self.assertEqual(
            self._json_body_from_raw(raw),
            {"success": False, "error": "Internal server error"},
        )
        self.assertEqual(failing.close_count, 1)
        lowered = logs.lower()
        for value in (
            SENTINEL, LOG_HELPER_SENTINEL, "PROFILE_DB_SECRET", "Select *",
            "server.py", "Traceback", "RuntimeError",
        ):
            self.assertNotIn(value.lower(), lowered, logs)
        raw_health, _logs = self._profile_request("/health")
        self.assertEqual(self._status_from_raw(raw_health), 200)

    def test_10_outer_exception_boundary_survives_logging_helper_failure(self):
        outer_error = RuntimeError(
            f"OUTER_FAULT_SECRET {SENTINEL} SELECT * FROM private /srv/kandid/server.py"
        )

        class _OuterFaultHandler(server.KandidHandler):
            def do_GET(self):
                if self.path.startswith("/api/__p0_outer_fault"):
                    raise outer_error
                return super().do_GET()

        fault_httpd = ThreadingHTTPServer(("127.0.0.1", 0), _OuterFaultHandler)
        fault_port = fault_httpd.server_address[1]
        fault_thread = threading.Thread(target=fault_httpd.serve_forever, daemon=True)
        fault_thread.start()
        try:
            with patch(
                "server.log_operational_event",
                side_effect=RuntimeError(f"outer logging failed {LOG_HELPER_SENTINEL}"),
            ):
                raw, logs = self._capture_request(
                    "/api/__p0_outer_fault?id=abc", port=fault_port
                )
        finally:
            fault_httpd.shutdown()
            fault_httpd.server_close()
        self.assertEqual(self._status_from_raw(raw), 500)
        self.assertEqual(raw.count(b"HTTP/1."), 1)
        self.assertEqual(
            self._json_body_from_raw(raw),
            {"success": False, "error": "Internal server error"},
        )
        response_text = raw.decode("utf-8", errors="replace").lower()
        lowered = logs.lower()
        for value in (
            SENTINEL, "OUTER_FAULT_SECRET", LOG_HELPER_SENTINEL,
            "Select *", "server.py", "Traceback", "RuntimeError",
        ):
            self.assertNotIn(value.lower(), response_text)
            self.assertNotIn(value.lower(), lowered, logs)
        raw_health, _logs = self._profile_request("/health")
        self.assertEqual(self._status_from_raw(raw_health), 200)

    # ---- F-01-R1: encoded absolute URLs and authority/userinfo credentials --
    def test_11_f01_r1_encoded_absolute_url_authority_userinfo_fails_closed(self):
        secret = "P0_ABS_URL_USERINFO_SECRET_c41d9e7a"
        invite_code = "P0_ABS_URL_INVITE_SECRET_8b2f6d3c"

        def _encode_all(value):
            return "".join(f"%{byte:02X}" for byte in value.encode("utf-8"))

        cases = [
            ("exact_repro", f"/%68ttp:%2F%2Fuser:{secret}@example.test/invite/{invite_code}"),
            ("encoded_scheme_and_separators", "/" + _encode_all(f"http://user:{secret}@example.test/invite/{invite_code}")),
            ("username_only", f"/%68ttp:%2F%2F{secret}@example.test/invite/{invite_code}"),
            ("username_password", f"/%68ttp:%2F%2Fuser:{secret}@example.test/invite/{invite_code}"),
            ("empty_username_password", f"/%68ttp:%2F%2F:{secret}@example.test/invite/{invite_code}"),
            ("encoded_userinfo_delimiters", f"/%68ttp:%2F%2Fuser%3A{secret}%40example.test%2Finvite%2F{invite_code}"),
            ("host_token", f"/%68ttp:%2F%2F{secret}.example.test/invite/{invite_code}"),
            ("authority_before_encoding", f"http://user:{secret}@example.test/invite/{invite_code}"),
            ("scheme_relative_userinfo", f"//user:{secret}@example.test/invite/{invite_code}"),
            ("encoded_scheme_relative", f"/%2F%2Fuser:{secret}@example.test/invite/{invite_code}"),
            ("encoded_leading_backslashes", f"/%5C%5Cuser:{secret}@example.test/invite/{invite_code}"),
            ("mixed_backslash_absolute_url", f"/%68ttp:%5C%2Fuser:{secret}@example.test/invite/{invite_code}"),
            ("duplicate_slashes_before_scheme", f"/x//http://user:{secret}@example.test/invite/{invite_code}"),
            ("ambiguous_userinfo_segment", f"/user:{secret}@example.test/invite/{invite_code}"),
            ("encoded_ambiguous_userinfo_segment", f"/user%3A{secret}%40example.test%2Finvite%2F{invite_code}"),
            ("slashless_scheme_segment", f"/mailto:{secret}@example.test/invite/{invite_code}"),
            ("malformed_scheme_percent", f"/%ZZhttp:%2F%2Fuser:{secret}@example.test/invite/{invite_code}"),
            ("malformed_authority_percent", f"/%68ttp:%2%2Fuser:{secret}@example.test/invite/{invite_code}"),
            ("nested_partial_3_rounds", "/" + _encode_rounds(f"http://user:{secret}@example.test/invite/{invite_code}", 3)),
        ]
        all_encoded_url = _encode_all(f"http://user:{secret}@example.test/invite/{invite_code}")
        for rounds in (1, 2, 10, 11, 15):
            cases.append(
                (f"nested_all_encoded_{rounds}_rounds", "/" + _encode_rounds(all_encoded_url, rounds - 1))
            )

        for name, target in cases:
            with self.subTest(case=name):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self._raw_request(target)
                emitted_stderr = err.getvalue()
                emitted_logs = out.getvalue() + emitted_stderr
                access_lines = [
                    line for line in emitted_stderr.splitlines()
                    if '"GET ' in line and ' HTTP/1.1"' in line
                ]
                self.assertEqual(len(access_lines), 1, emitted_stderr)
                logged_target = access_lines[0].split('"GET ', 1)[1].split(' HTTP/1.1"', 1)[0]
                self.assertEqual(logged_target, "[redacted]", emitted_stderr)
                self.assertNotIn(secret.lower(), emitted_logs.lower())
                self.assertNotIn(invite_code.lower(), emitted_logs.lower())
                self.assertNotIn(secret.lower(), emitted_stderr.lower())
                self.assertIn("[redacted]", emitted_stderr)

        # Safe ordinary feed request logging remains readable and unchanged.
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self._raw_request("/api/feed?circle=nearby&limit=20")
        self.assertIn(
            '"GET /api/feed?circle=nearby&limit=20 HTTP/1.1"',
            err.getvalue(),
        )



class P0AccessLogChildProcessTests(unittest.TestCase):
    """Real KandidHandler TCP tests using a child process's real stdout/stderr."""

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_p0_child_")
        child_code = (
            "import os, sys\n"
            "sys.path.insert(0, os.getcwd())\n"
            "import server\n"
            "server.DATABASE_URL = ''\n"
            "server.DB_FILE = os.environ['P0_CHILD_DB']\n"
            "server.init_db()\n"
            "from http.server import ThreadingHTTPServer\n"
            "httpd = ThreadingHTTPServer(('127.0.0.1', 0), server.KandidHandler)\n"
            "print('P0_CHILD_READY %d' % httpd.server_address[1], flush=True)\n"
            "httpd.serve_forever()\n"
        )
        env = os.environ.copy()
        env.update({
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPYCACHEPREFIX": os.path.join(cls._tmpdir, "pycache"),
            "ENVIRONMENT": "test",
            "DATABASE_URL": "",
            "P0_CHILD_DB": os.path.join(cls._tmpdir, "child.db"),
        })
        cls._proc = subprocess.Popen(
            [sys.executable, "-u", "-c", child_code],
            cwd=PROJECT_DIR,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        port = None
        deadline = time.time() + 10
        while time.time() < deadline:
            line = cls._proc.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if text.startswith("P0_CHILD_READY "):
                port = int(text.split()[1])
                break
        if port is None:
            cls._proc.kill()
            cls._proc.wait(timeout=5)
            shutil.rmtree(cls._tmpdir, ignore_errors=True)
            raise RuntimeError("child KandidHandler server did not start")
        cls.host = "127.0.0.1"
        cls.port = port
        cls._stderr_q = queue.Queue()
        cls._stdout_q = queue.Queue()
        for pipe, q in ((cls._proc.stderr, cls._stderr_q), (cls._proc.stdout, cls._stdout_q)):
            threading.Thread(target=cls._read_lines, args=(pipe, q), daemon=True).start()

    @staticmethod
    def _read_lines(pipe, q):
        try:
            for raw in iter(pipe.readline, b""):
                q.put(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        except (OSError, ValueError):
            return

    @classmethod
    def tearDownClass(cls):
        try:
            if cls._proc.poll() is None:
                cls._proc.terminate()
                try:
                    cls._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    cls._proc.kill()
                    cls._proc.wait(timeout=5)
        finally:
            for pipe in (cls._proc.stdout, cls._proc.stderr):
                try:
                    pipe.close()
                except OSError:
                    pass
            shutil.rmtree(cls._tmpdir, ignore_errors=True)

    @staticmethod
    def _drain(q, target):
        while True:
            try:
                target.append(q.get_nowait())
            except queue.Empty:
                return

    @staticmethod
    def _fresh_values(tag):
        safe_tag = re.sub(r"[^A-Za-z0-9_]", "_", tag).upper()
        return {
            "secret": f"P0_{safe_tag}_SECRET_{secrets.token_hex(12)}",
            "invite": f"P0_{safe_tag}_INVITE_{secrets.token_hex(12)}",
            "token": f"P0_{safe_tag}_TOKEN_{secrets.token_hex(12)}",
            "lower": "".join(
                secrets.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(24)
            ),
        }

    def _request(self, raw_request):
        with socket.create_connection((self.host, self.port), timeout=3) as sock:
            sock.settimeout(3)
            sock.sendall(raw_request)
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            chunks = []
            while True:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
        raw_response = b"".join(chunks)
        stderr_lines = []
        stdout_lines = []
        access_re = re.compile(r'\] ".*" \d{3} ')
        deadline = time.time() + 3
        while time.time() < deadline:
            self._drain(self._stderr_q, stderr_lines)
            self._drain(self._stdout_q, stdout_lines)
            if any(access_re.search(line) for line in stderr_lines):
                break
            time.sleep(0.02)
        time.sleep(0.05)
        self._drain(self._stderr_q, stderr_lines)
        self._drain(self._stdout_q, stdout_lines)
        return raw_response, stdout_lines, stderr_lines

    def _standard_request(self, target, method="GET"):
        return (
            f"{method} {target} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("latin-1")

    def _assert_no_sentinels(self, values, raw_response, stdout_lines, stderr_lines, label):
        blobs = {
            "stderr": "\n".join(stderr_lines),
            "stdout": "\n".join(stdout_lines),
            "response": raw_response.decode("utf-8", errors="replace"),
        }
        for value_name, value in values.items():
            needle = value.lower()
            for sink, blob in blobs.items():
                self.assertNotIn(
                    needle,
                    blob.lower(),
                    f"{label}: {value_name} leaked in {sink}: {blob[:600]}",
                )

    @staticmethod
    def _access_lines(stderr_lines):
        pattern = re.compile(r'\] ".*" \d{3} ')
        return [line for line in stderr_lines if pattern.search(line)]

    @staticmethod
    def _access_target_and_status(access_line):
        match = re.search(r'\] "([^ ]+) ([^"]+) ([^"]+)" (\d{3}) ', access_line)
        if not match:
            raise AssertionError(f"unparseable access line: {access_line}")
        return match.group(2), int(match.group(4))

    @staticmethod
    def _status_from_raw(raw_response):
        first_line = raw_response.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
        match = re.match(r"HTTP/\d(?:\.\d)?\s+(\d{3})\b", first_line)
        if not match:
            raise AssertionError(f"no HTTP status in response: {raw_response[:300]!r}")
        return int(match.group(1))

    def test_12_f01_r1_parser_error_logging_is_generic_and_sentinel_free(self):
        def make_target(values, authority="user"):
            return (
                f"/%68ttp:%2F%2F{authority}:{values['secret']}@example.test"
                f"/invite/{values['invite']}?token={values['token']}"
            )

        cases = []

        def add_case(name, request_builder, expected_status):
            values = self._fresh_values(name)
            cases.append((name, request_builder(values), values, expected_status))

        add_case(
            "exact_encoded_absolute_url_extra_word",
            lambda v: (
                f"GET /%68ttp:%2F%2Fuser:{v['secret']}@example.test"
                f"/invite/{v['invite']}?token={v['token']} EXTRA HTTP/1.1\r\n"
                "Host: example.test\r\n\r\n"
            ),
            400,
        )
        add_case(
            "raw_absolute_url_extra_word",
            lambda v: (
                f"GET http://user:{v['secret']}@example.test/invite/{v['invite']}?token={v['token']} EXTRA HTTP/1.1\r\n"
                "Host: example.test\r\n\r\n"
            ),
            400,
        )
        add_case(
            "username_only_authority_extra_word",
            lambda v: (
                f"GET /%68ttp:%2F%2F{v['secret']}@example.test/invite/{v['invite']}?token={v['token']} EXTRA HTTP/1.1\r\n"
                "Host: example.test\r\n\r\n"
            ),
            400,
        )
        add_case(
            "password_only_authority_extra_word",
            lambda v: (
                f"GET /%68ttp:%2F%2F:{v['secret']}@example.test/invite/{v['invite']}?token={v['token']} EXTRA HTTP/1.1\r\n"
                "Host: example.test\r\n\r\n"
            ),
            400,
        )
        add_case(
            "http_1_0_extra_word",
            lambda v: (
                f"GET /%68ttp:%2F%2Fuser:{v['secret']}@example.test/invite/{v['invite']}?token={v['token']} EXTRA HTTP/1.0\r\n"
                "Host: example.test\r\n\r\n"
            ),
            400,
        )
        add_case(
            "invalid_percent_encoding_extra_word",
            lambda v: (
                f"GET /%ZZhttp:%2F%2Fuser:{v['secret']}@example.test/invite/{v['invite']}?token={v['token']} EXTRA HTTP/1.1\r\n"
                "Host: example.test\r\n\r\n"
            ),
            400,
        )
        add_case(
            "multiple_extra_words",
            lambda v: (
                f"GET {make_target(v)} ONE TWO THREE HTTP/1.1\r\n"
                "Host: example.test\r\n\r\n"
            ),
            400,
        )
        add_case(
            "invalid_http_version",
            lambda v: (
                f"GET {make_target(v)} HTTP/9.9\r\n"
                "Host: example.test\r\n\r\n"
            ),
            505,
        )
        add_case(
            "unsupported_method",
            lambda v: (
                f"BREW {make_target(v)} HTTP/1.1\r\n"
                "Host: example.test\r\n\r\n"
            ),
            501,
        )
        add_case(
            "very_long_malformed_target_over_4096",
            lambda v: (
                f"GET /api/feed/{v['secret']}?pad=" + ("A" * 4200)
                + f"&invite={v['invite']}&token={v['token']} EXTRA HTTP/1.1\r\n"
                "Host: example.test\r\n\r\n"
            ),
            400,
        )
        add_case(
            "oversized_header_line",
            lambda v: (
                "GET /api/feed?circle=nearby HTTP/1.1\r\n"
                "Host: example.test\r\n"
                f"X-Pad: {v['secret']}{v['invite']}{v['token']}" + ("A" * 66000) + "\r\n\r\n"
            ),
            431,
        )
        add_case(
            "target_line_over_65536",
            lambda v: (
                "GET /" + ("A" * 66000)
                + f"/{v['secret']}?invite={v['invite']}&token={v['token']} HTTP/1.1\r\n"
                "Host: example.test\r\n\r\n"
            ),
            414,
        )

        for name, raw_request, values, expected_status in cases:
            with self.subTest(case=name):
                raw_response, stdout_lines, stderr_lines = self._request(
                    raw_request.encode("latin-1")
                )
                stderr_text = "\n".join(stderr_lines)
                stdout_text = "\n".join(stdout_lines)
                self._assert_no_sentinels(
                    values, raw_response, stdout_lines, stderr_lines, name
                )
                self.assertIn("HTTP request error", stderr_text, stderr_text)
                self.assertNotIn("Bad request syntax (", stderr_text)
                self.assertNotIn("Bad request version (", stderr_text)
                self.assertNotIn("Invalid HTTP version (", stderr_text)
                self.assertNotIn("Unsupported method", stderr_text)
                self.assertNotIn("AttributeError", stdout_text)
                self.assertEqual(
                    self._status_from_raw(raw_response), expected_status, raw_response[:300]
                )

    def test_13_f01_r1_ambiguous_valid_targets_redact_complete_target(self):
        cases = []

        def add_case(name, target_builder):
            values = self._fresh_values(name)
            cases.append((name, target_builder(values), values))

        add_case("bare_username_at_host", lambda v: f"/{v['secret']}@example.test/invite/{v['invite']}")
        add_case("bare_password_at_host", lambda v: f"/:{v['secret']}@example.test/invite/{v['invite']}")
        add_case("multiple_at_raw", lambda v: f"/user@{v['secret']}@example.test/invite/{v['invite']}")
        add_case("multiple_at_colon_raw", lambda v: f"/:{v['secret']}@evil@example.test/invite/{v['invite']}")
        add_case("encoded_at", lambda v: f"/{v['secret']}%40example.test/invite/{v['invite']}")
        add_case("encoded_colon_and_at_lower", lambda v: f"/%3a{v['secret']}%40example.test%2finvite%2f{v['invite']}")
        add_case("encoded_colon_and_at_upper", lambda v: f"/%3A{v['secret']}%40example.test%2Finvite%2F{v['invite']}")
        add_case("mixed_backslash_encoded", lambda v: f"/{v['secret']}@example.test%5Cinvite%5C{v['invite']}")
        add_case("mixed_backslash_raw", lambda v: f"/{v['secret']}@example.test\\invite\\{v['invite']}")
        add_case("leading_encoded_backslash", lambda v: f"/%5C{v['secret']}@example.test/invite/{v['invite']}")
        add_case(
            "userinfo_invite_and_query_token",
            lambda v: f"/{v['secret']}@example.test/invite/{v['invite']}?token={v['token']}",
        )
        add_case(
            "colon_userinfo_invite_and_query_token",
            lambda v: f"/:{v['secret']}@example.test/invite/{v['invite']}?token={v['token']}",
        )
        for rounds in (1, 2, 3, 10, 11, 15):
            add_case(
                f"nested_username_at_{rounds}_rounds",
                lambda v, r=rounds: "/"
                + _encode_rounds(f"{v['secret']}@example.test/invite/{v['invite']}", r)
                + f"?token={v['token']}",
            )
        for rounds in (1, 10, 11, 15):
            add_case(
                f"nested_password_at_{rounds}_rounds",
                lambda v, r=rounds: "/"
                + _encode_rounds(f":{v['secret']}@example.test/invite/{v['invite']}", r)
                + f"?token={v['token']}",
            )

        for name, target, values in cases:
            with self.subTest(case=name):
                raw_response, stdout_lines, stderr_lines = self._request(
                    self._standard_request(target)
                )
                self._assert_no_sentinels(
                    values, raw_response, stdout_lines, stderr_lines, name
                )
                access_lines = self._access_lines(stderr_lines)
                self.assertEqual(len(access_lines), 1, "\n".join(stderr_lines))
                logged_target, status = self._access_target_and_status(access_lines[0])
                self.assertEqual(logged_target, "[redacted]", access_lines[0])
                self.assertIn(status, (400, 404), access_lines[0])

        values = self._fresh_values("safe_invite_and_token")
        target = f"/invite/{values['invite']}?token={values['token']}"
        raw_response, stdout_lines, stderr_lines = self._request(self._standard_request(target))
        self._assert_no_sentinels(values, raw_response, stdout_lines, stderr_lines, "safe_invite")
        access_lines = self._access_lines(stderr_lines)
        self.assertEqual(len(access_lines), 1, "\n".join(stderr_lines))
        logged_target, _status = self._access_target_and_status(access_lines[0])
        self.assertEqual(logged_target, "/invite/[redacted]?token=[redacted]", access_lines[0])

    def test_14_safe_routes_remain_readable(self):
        safe_routes = [
            ("GET", "/health", 200),
            ("GET", "/api/feed?circle=nearby&limit=20", 200),
            ("GET", "/api/feed?circle=nearby&limit=20&sort=recent_desc", 200),
            ("GET", "/api/public/config", 200),
            ("GET", "/robots.txt", 200),
            ("GET", "/about", 200),
            ("OPTIONS", "*", 200),
        ]
        for method, target, expected_status in safe_routes:
            with self.subTest(method=method, target=target):
                raw_response, _stdout_lines, stderr_lines = self._request(
                    self._standard_request(target, method=method)
                )
                access_lines = self._access_lines(stderr_lines)
                self.assertEqual(len(access_lines), 1, "\n".join(stderr_lines))
                logged_target, status = self._access_target_and_status(access_lines[0])
                self.assertEqual(logged_target, target, access_lines[0])
                self.assertEqual(status, expected_status, access_lines[0])
                self.assertEqual(self._status_from_raw(raw_response), expected_status)
                self.assertNotIn("HTTP request error", "\n".join(stderr_lines))

        values = self._fresh_values("safe_invite_preview")
        target = f"/api/invite/preview?code={values['invite']}"
        raw_response, stdout_lines, stderr_lines = self._request(self._standard_request(target))
        self._assert_no_sentinels(values, raw_response, stdout_lines, stderr_lines, "preview")
        access_lines = self._access_lines(stderr_lines)
        self.assertEqual(len(access_lines), 1, "\n".join(stderr_lines))
        logged_target, _status = self._access_target_and_status(access_lines[0])
        self.assertEqual(logged_target, "/api/invite/preview?code=[redacted]", access_lines[0])

    def test_15_f01_r1_slashless_invite_markers_are_redacted(self):
        invite_cases = [
            ("slashless_invite", lambda v: f"/invite{v['invite']}", "/[redacted]", 404),
            ("slashless_i", lambda v: f"/i{v['invite']}", "/[redacted]", 404),
            ("slashless_upper_invite", lambda v: f"/INVITE{v['invite']}", "/[redacted]", 404),
            ("slashless_upper_i", lambda v: f"/I{v['invite']}", "/[redacted]", 404),
            ("slashless_mixed_invite", lambda v: f"/Invite{v['invite']}", "/[redacted]", 404),
            ("segmented_invite", lambda v: f"/invite/{v['invite']}", "/invite/[redacted]", 200),
            ("segmented_i", lambda v: f"/i/{v['invite']}", "/i/[redacted]", 200),
            (
                "api_invite_preview",
                lambda v: f"/api/invite/preview?code={v['invite']}",
                "/api/invite/preview?code=[redacted]",
                404,
            ),
            (
                "slashless_invite_token_secret",
                lambda v: f"/invite{v['invite']}?token={v['token']}&secret={v['secret']}",
                "/[redacted]?token=[redacted]&secret=[redacted]",
                404,
            ),
            (
                "slashless_i_token_secret",
                lambda v: f"/i{v['invite']}?token={v['token']}&secret={v['secret']}",
                "/[redacted]?token=[redacted]&secret=[redacted]",
                404,
            ),
        ]
        for name, target_builder, expected_logged, expected_status in invite_cases:
            with self.subTest(case=name):
                values = self._fresh_values(name)
                target = target_builder(values)
                raw_response, stdout_lines, stderr_lines = self._request(
                    self._standard_request(target)
                )
                self._assert_no_sentinels(
                    values, raw_response, stdout_lines, stderr_lines, name
                )
                access_lines = self._access_lines(stderr_lines)
                self.assertEqual(len(access_lines), 1, "\n".join(stderr_lines))
                logged_target, status = self._access_target_and_status(access_lines[0])
                self.assertEqual(logged_target, expected_logged, access_lines[0])
                self.assertEqual(status, expected_status, access_lines[0])
                self.assertEqual(self._status_from_raw(raw_response), expected_status)
                if "token=" in target:
                    self.assertIn("token=[redacted]", logged_target, access_lines[0])
                    self.assertIn("secret=[redacted]", logged_target, access_lines[0])

        ordinary_routes = [
            ("/info", 404),
            ("/items", 404),
            ("/api/items", 404),
            ("/api/community/invites", 401),
            ("/privacy", 200),
            ("/about", 200),
            ("/index.html", 301),
            ("/invite-policy", 404),
            ("/invites", 404),
            ("/i18n", 404),
        ]
        for target, expected_status in ordinary_routes:
            with self.subTest(ordinary=target):
                raw_response, _stdout_lines, stderr_lines = self._request(
                    self._standard_request(target)
                )
                access_lines = self._access_lines(stderr_lines)
                self.assertEqual(len(access_lines), 1, "\n".join(stderr_lines))
                logged_target, status = self._access_target_and_status(access_lines[0])
                self.assertEqual(logged_target, target, access_lines[0])
                self.assertEqual(status, expected_status, access_lines[0])
                self.assertEqual(self._status_from_raw(raw_response), expected_status)

    def test_16_f01_r1_slashless_invite_lowercase_encoded_and_separator_suffixes_fail_closed(self):
        cases = []

        def add_case(name, builder, expected_logged, expected_status=404):
            values = self._fresh_values(name)
            cases.append((name, builder(values), values, expected_logged, expected_status))

        add_case("lowercase_invite", lambda v: f"/invite{v['lower']}", "/[redacted]")
        add_case("lowercase_i", lambda v: f"/i{v['lower']}", "/[redacted]")
        add_case("short_lowercase_invite", lambda v: f"/invite{v['lower'][:2]}", "/[redacted]")
        add_case("short_lowercase_i", lambda v: f"/i{v['lower'][:2]}", "/[redacted]")
        add_case("long_lowercase_invite", lambda v: f"/invite{v['lower'] * 3}", "/[redacted]")
        add_case("long_lowercase_i", lambda v: f"/i{v['lower'] * 3}", "/[redacted]")
        add_case("hyphen_invite", lambda v: f"/invite-{v['lower']}", "/[redacted]")
        add_case("hyphen_i", lambda v: f"/i-{v['lower']}", "/[redacted]")
        add_case("dot_invite", lambda v: f"/invite.{v['lower']}", "/[redacted]")
        add_case("dot_i", lambda v: f"/i.{v['lower']}", "/[redacted]")
        add_case("tilde_invite", lambda v: f"/invite~{v['lower']}", "/[redacted]")
        add_case("tilde_i", lambda v: f"/i~{v['lower']}", "/[redacted]")
        add_case("mixed_marker_lowercase_suffix", lambda v: f"/InViTe{v['lower']}", "/[redacted]")
        add_case("uppercase_marker_lowercase_suffix", lambda v: f"/INVITE{v['lower']}", "/[redacted]")
        add_case("encoded_marker_prefix_invite", lambda v: "/%69%6E%76%69%74%65" + v["lower"], "/[redacted]")
        add_case("encoded_marker_prefix_i", lambda v: "/%69" + v["lower"], "/[redacted]")
        add_case(
            "encoded_marker_uppercase_prefix",
            lambda v: "/%49%4E%56%49%54%45" + v["lower"],
            "/[redacted]",
        )
        add_case(
            "encoded_lowercase_suffix_invite",
            lambda v: "/invite" + quote(v["lower"], safe=""),
            "/[redacted]",
        )
        add_case(
            "encoded_lowercase_suffix_i",
            lambda v: "/i" + quote(v["lower"], safe=""),
            "/[redacted]",
        )
        add_case("encoded_hyphen_separator", lambda v: "/invite%2D" + v["lower"], "/[redacted]")
        add_case("encoded_dot_separator_i", lambda v: "/i%2E" + v["lower"], "/[redacted]")
        add_case(
            "double_encoded_suffix_invite",
            lambda v: "/invite" + quote(quote(v["lower"], safe=""), safe=""),
            "/[redacted]",
        )
        add_case(
            "double_encoded_suffix_i",
            lambda v: "/i" + quote(quote(v["lower"], safe=""), safe=""),
            "/[redacted]",
        )
        add_case(
            "double_encoded_marker_and_suffix",
            lambda v: "/" + quote(quote("invite" + v["lower"], safe=""), safe=""),
            "/[redacted]",
        )
        add_case(
            "after_community_segment_invite",
            lambda v: f"/community/invite{v['lower']}",
            "/community/[redacted]",
        )
        add_case(
            "after_api_segment_i",
            lambda v: f"/api/i{v['lower']}",
            "/api/[redacted]",
        )
        add_case(
            "after_api_segment_invite",
            lambda v: f"/api/invite{v['lower']}",
            "/api/[redacted]",
        )
        add_case(
            "after_two_segments_i",
            lambda v: f"/foo/bar/i{v['lower']}",
            "/foo/bar/[redacted]",
        )
        add_case(
            "lowercase_invite_with_token_secret",
            lambda v: f"/invite{v['lower']}?token={v['token']}&secret={v['secret']}",
            "/[redacted]?token=[redacted]&secret=[redacted]",
        )
        add_case(
            "lowercase_i_with_token_secret",
            lambda v: f"/i{v['lower']}?token={v['token']}&secret={v['secret']}",
            "/[redacted]?token=[redacted]&secret=[redacted]",
        )
        add_case(
            "encoded_lowercase_invite_with_query",
            lambda v: "/invite" + quote(v["lower"], safe="")
            + f"?token={v['token']}&secret={v['secret']}",
            "/[redacted]?token=[redacted]&secret=[redacted]",
        )

        for name, target, values, expected_logged, expected_status in cases:
            with self.subTest(case=name):
                raw_response, stdout_lines, stderr_lines = self._request(
                    self._standard_request(target)
                )
                self._assert_no_sentinels(
                    values, raw_response, stdout_lines, stderr_lines, name
                )
                access_lines = self._access_lines(stderr_lines)
                self.assertEqual(len(access_lines), 1, "\n".join(stderr_lines))
                logged_target, status = self._access_target_and_status(access_lines[0])
                self.assertEqual(logged_target, expected_logged, access_lines[0])
                self.assertEqual(status, expected_status, access_lines[0])
                self.assertEqual(self._status_from_raw(raw_response), status, raw_response[:300])
                if "token=" in target:
                    self.assertIn("token=[redacted]", logged_target, access_lines[0])
                    self.assertIn("secret=[redacted]", logged_target, access_lines[0])

        utf8_cases = [
            ("raw_utf8_suffix_invite", lambda v: f"/invite{v['lower']}\u00e9"),
            ("raw_utf8_suffix_i", lambda v: f"/i{v['lower']}\u00e9"),
            (
                "percent_encoded_utf8_suffix_invite",
                lambda v: "/invite" + quote(v["lower"] + "\u00e9", safe=""),
            ),
            (
                "percent_encoded_utf8_suffix_i",
                lambda v: "/i" + quote(v["lower"] + "\u00e9", safe=""),
            ),
        ]
        for name, target_builder in utf8_cases:
            with self.subTest(case=name):
                values = self._fresh_values(name)
                target = target_builder(values)
                raw_request = (
                    f"GET {target} HTTP/1.1\r\n"
                    f"Host: {self.host}:{self.port}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("utf-8")
                raw_response, stdout_lines, stderr_lines = self._request(raw_request)
                self._assert_no_sentinels(
                    values, raw_response, stdout_lines, stderr_lines, name
                )
                access_lines = self._access_lines(stderr_lines)
                self.assertEqual(len(access_lines), 1, "\n".join(stderr_lines))
                logged_target, status = self._access_target_and_status(access_lines[0])
                self.assertEqual(logged_target, "[redacted]", access_lines[0])
                self.assertEqual(self._status_from_raw(raw_response), status)

    def test_17_required_ordinary_i_and_invite_paths_remain_readable(self):
        ordinary_routes = [
            ("/info", 404),
            ("/items", 404),
            ("/api/items", 404),
            ("/api/community/invites", 401),
            ("/privacy", 200),
            ("/about", 200),
            ("/index.html", 301),
            ("/invite-policy", 404),
            ("/invites", 404),
            ("/i18n", 404),
        ]
        for target, expected_status in ordinary_routes:
            with self.subTest(ordinary=target):
                raw_response, _stdout_lines, stderr_lines = self._request(
                    self._standard_request(target)
                )
                access_lines = self._access_lines(stderr_lines)
                self.assertEqual(len(access_lines), 1, "\n".join(stderr_lines))
                logged_target, status = self._access_target_and_status(access_lines[0])
                self.assertEqual(logged_target, target, access_lines[0])
                self.assertEqual(status, expected_status, access_lines[0])
                self.assertEqual(self._status_from_raw(raw_response), expected_status)


if __name__ == "__main__":
    unittest.main(verbosity=2)
