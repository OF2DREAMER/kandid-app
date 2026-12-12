#!/usr/bin/env python3
"""Regression tests for Phase A-1 CDN & static asset cache classification.

Covers:
1. Strict canonical `v=<12-hex>` validation on JS/CSS assets (valid, missing,
   empty, malformed, uppercase, stale, duplicate `v`, extra params, 200 & 304).
2. Explicit response classification and Vary: Origin / CORS boundary across
   versioned assets, unversioned assets, /uploads/*, /sw.js, SPA shell HTML,
   /invite/*, dynamic OG `/?moment=`, info HTML, admin routes, APIs, OPTIONS,
   private attachments, and 301/403/404/503 responses.
3. Rejection of unsafe explicit `_cache_control_override` values on API,
   authenticated, 403/404/503, and private-attachment responses while preserving
   restrictive `no-store` / `private, no-store` overrides.
4. `scripts/verify_deploy.py` compatibility on unversioned static asset paths.
"""

import hashlib
import http.client
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import release_identity
import server

ROOT = os.path.dirname(os.path.abspath(__file__))
ASSET_REF_RE = re.compile(r'(?:src|href)="(/[^"?#\s]+?\.(?:js|css))\?v=([0-9a-f]{12})"')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


class _StrictOverrideProbeHandler(server.KandidHandler):
    """Test subclass exercising hostile/accidental explicit Cache-Control overrides."""

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        override_val = qs.get("override", [None])[0]
        if parsed.path in (
            "/api/test/override-leak",
            "/api/chat/attachments/att_test_override",
            "/admin/test-override",
        ):
            code = int(qs.get("status", ["200"])[0])
            self.send_json(code, {"ok": True}, headers={"Cache-Control": override_val})
            return
        if parsed.path == "/test-error-override":
            code = int(qs.get("status", ["403"])[0])
            self.send_json(code, {"error": "blocked"}, headers={"Cache-Control": override_val})
            return
        if parsed.path == "/test-public-override":
            self._cache_control_override = override_val
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        return super().do_GET()


class CdnStaticCachingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_cdn_a1_")
        cls._orig_db = server.DB_FILE
        cls._orig_pg = server.DATABASE_URL
        cls._orig_env = server.ENVIRONMENT
        cls._orig_app_url = server.APP_URL

        cls._db_copy = os.path.join(cls._tmpdir, "test.db")
        if os.path.exists(server.DB_FILE):
            shutil.copy(server.DB_FILE, cls._db_copy)
        server.DATABASE_URL = ""
        server.DB_FILE = cls._db_copy
        server.ENVIRONMENT = "production"
        server.APP_URL = "https://kindid.in"
        server.init_db()

        # Seed one user + session + private chat attachment on disk inside STATIC_DIR/data/chat_attachments
        cls._att_id = "att_cdn_test_0001"
        cls._att_dir = os.path.join(ROOT, "data", "chat_attachments")
        os.makedirs(cls._att_dir, exist_ok=True)
        cls._att_file = os.path.join(cls._att_dir, f"{cls._att_id}.jpg")
        with open(cls._att_file, "wb") as f:
            f.write(b"\xff\xd8\xff\xe0" + b"\x00" * 32)

        cls._user_id = "u_cdn_test_1"
        cls._token = "tok_cdn_test_1"
        conn = sqlite3.connect(cls._db_copy)
        conn.execute(
            "INSERT OR REPLACE INTO users (id, email, handle, name, password_hash, salt, role, is_onboarded) "
            "VALUES (?, 'cdntest@kindid.in', 'cdntester', 'CDN Tester', 'h', 's', 'student', 1)",
            (cls._user_id,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO sessions (id, user_id, token, expires_at) "
            "VALUES ('s_cdn_1', ?, ?, '2099-01-01T00:00:00')",
            (cls._user_id, cls._token),
        )
        conn.execute(
            "INSERT OR REPLACE INTO chat_attachments (id, conversation_id, uploader_id, file_path, mime_type, file_size) "
            "VALUES (?, ?, ?, ?, 'image/jpeg', 36)",
            (cls._att_id, f"conv_{cls._user_id}:u_other", cls._user_id, cls._att_file),
        )
        conn.commit()
        conn.close()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _StrictOverrideProbeHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

        cls.app_js_ver = release_identity.get_asset_version(os.path.join(ROOT, "app_core.js"))
        cls.style_css_ver = release_identity.get_asset_version(os.path.join(ROOT, "style.css"))
        cls.tw_css_ver = release_identity.get_asset_version(os.path.join(ROOT, "tailwind.compiled.css"))
        cls.obs_js_ver = release_identity.get_asset_version(os.path.join(ROOT, "observability.js"))

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        finally:
            if os.path.exists(getattr(cls, "_att_file", "")):
                try:
                    os.remove(cls._att_file)
                except OSError:
                    pass
            server.DB_FILE = cls._orig_db
            server.DATABASE_URL = cls._orig_pg
            server.ENVIRONMENT = cls._orig_env
            server.APP_URL = cls._orig_app_url
            shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def _req_raw(self, path, method="GET", headers=None):
        req = urllib.request.Request(
            self.base + path,
            headers={"Connection": "close", **(headers or {})},
            method=method,
        )
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=15) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, hdrs, resp.headers, resp.read()
        except urllib.error.HTTPError as exc:
            hdrs = {k.lower(): v for k, v in exc.headers.items()}
            return exc.code, hdrs, exc.headers, exc.read()

    def _req(self, path, method="GET", headers=None):
        status, hdrs, _raw, body = self._req_raw(path, method=method, headers=headers)
        return status, hdrs, body

    # --- 1. Versioned JS/CSS (valid 12-hex matching disk bytes) ---
    def test_01_valid_versioned_js_and_css_are_immutable_without_vary_or_cors(self):
        _, _, shell_body = self._req("/")
        refs = ASSET_REF_RE.findall(shell_body.decode("utf-8"))
        self.assertGreaterEqual(len(refs), 4)

        for asset_path, ver in refs:
            for origin in (None, "https://kindid.in", "https://www.kindid.in", "https://evilkindid.in"):
                hdrs = {"Origin": origin} if origin else {}
                status, resp_hdrs, body = self._req(f"{asset_path}?v={ver}", headers=hdrs)
                self.assertEqual(status, 200, asset_path)
                self.assertGreater(len(body), 0)
                self.assertEqual(
                    resp_hdrs.get("cache-control"),
                    "public, max-age=31536000, immutable",
                    f"{asset_path} (origin={origin})",
                )
                self.assertIsNone(resp_hdrs.get("vary"), f"{asset_path} must not emit Vary: Origin")
                self.assertIsNone(resp_hdrs.get("access-control-allow-origin"))
                self.assertIsNone(resp_hdrs.get("access-control-allow-credentials"))

            # Conditional GET 304 preserves immutable and omits Vary/CORS too
            _, first_hdrs, _ = self._req(f"{asset_path}?v={ver}")
            etag = first_hdrs.get("etag")
            self.assertTrue(etag)
            s304, h304, b304 = self._req(
                f"{asset_path}?v={ver}",
                headers={"If-None-Match": etag, "Origin": "https://kindid.in"},
            )
            self.assertEqual(s304, 304)
            self.assertEqual(b304, b"")
            self.assertEqual(h304.get("cache-control"), "public, max-age=31536000, immutable")
            self.assertIsNone(h304.get("vary"))
            self.assertIsNone(h304.get("access-control-allow-origin"))

    # --- 2. Missing, malformed, stale, duplicate & extra `v` parameters ---
    def test_02_unversioned_js_and_css_stay_non_immutable_with_s_maxage_zero(self):
        for asset_path in ("/app_core.js", "/style.css", "/tailwind.compiled.css", "/observability.js"):
            status, hdrs, body = self._req(asset_path, headers={"Origin": "https://kindid.in"})
            self.assertEqual(status, 200, asset_path)
            self.assertEqual(hdrs.get("cache-control"), "public, max-age=86400, s-maxage=0")
            self.assertIsNone(hdrs.get("vary"))
            self.assertIsNone(hdrs.get("access-control-allow-origin"))
            with open(os.path.join(ROOT, asset_path.lstrip("/")), "rb") as f:
                self.assertEqual(body, f.read(), "verify_deploy.py raw byte contract")

    def test_03_malformed_stale_duplicate_and_extra_version_queries_never_cache(self):
        valid = self.app_js_ver
        stale = "0" * 12 if valid != "0" * 12 else "1" * 12
        bad_queries = [
            "v=",
            "v=3.4.1",
            f"v={valid.upper()}",          # uppercase hex rejected
            "v=abc",
            f"v={valid[:-1]}",             # 11 hex chars
            f"v={valid}0",                 # 13 hex chars
            "v=zzzzzzzzzzzz",              # non-hex 12 chars
            f"v={stale}",                  # valid 12-hex but stale hash
            f"v={valid}&v={stale}",        # duplicate v (valid first)
            f"v={stale}&v={valid}",        # duplicate v (stale first)
            f"v={valid}&v={valid}",        # duplicate identical v
            f"v={valid}&extra=1",          # extra param after valid v
            f"extra=1&v={valid}",          # extra param before valid v
            "foo=bar",                     # unrelated query param
        ]
        for q in bad_queries:
            status, hdrs, _ = self._req(f"/app_core.js?{q}", headers={"Origin": "https://kindid.in"})
            self.assertEqual(status, 200, q)
            self.assertEqual(hdrs.get("cache-control"), "no-cache, no-store, must-revalidate", f"query={q}")
            self.assertNotIn("immutable", hdrs.get("cache-control", ""), f"query={q}")
            self.assertIsNone(hdrs.get("vary"), f"query={q}")
            self.assertIsNone(hdrs.get("access-control-allow-origin"), f"query={q}")

        # Same strictness for CSS
        status_css, hdrs_css, _ = self._req(f"/style.css?v={self.style_css_ver}&v={stale}")
        self.assertEqual(status_css, 200)
        self.assertEqual(hdrs_css.get("cache-control"), "no-cache, no-store, must-revalidate")

    # --- 3. /uploads/* excluded from 1-year immutable & CORS preserved ---
    def test_04_uploads_excluded_from_immutable_and_keep_cors(self):
        status, hdrs, body = self._req(
            "/uploads/avatar_3319ed90193c9496.png",
            headers={"Origin": "https://kindid.in"},
        )
        self.assertEqual(status, 200)
        self.assertGreater(len(body), 0)
        self.assertEqual(hdrs.get("cache-control"), "public, max-age=300, s-maxage=0, must-revalidate")
        self.assertNotIn("immutable", hdrs.get("cache-control", ""))
        self.assertEqual(hdrs.get("vary"), "Origin")
        self.assertEqual(hdrs.get("access-control-allow-origin"), "https://kindid.in")
        self.assertEqual(hdrs.get("access-control-allow-credentials"), "true")

        # Untrusted origin rejected on uploads too
        status_bad, hdrs_bad, _ = self._req(
            "/uploads/avatar_3319ed90193c9496.png",
            headers={"Origin": "https://evilkindid.in"},
        )
        self.assertEqual(status_bad, 200)
        self.assertEqual(hdrs_bad.get("vary"), "Origin")
        self.assertIsNone(hdrs_bad.get("access-control-allow-origin"))
        self.assertIsNone(hdrs_bad.get("access-control-allow-credentials"))

        # Missing upload 404 is never cached
        s404, h404, _ = self._req("/uploads/nonexistent_file_check.png")
        self.assertEqual(s404, 404)
        self.assertEqual(h404.get("cache-control"), "no-cache, no-store, must-revalidate")
        self.assertEqual(h404.get("vary"), "Origin")

    # --- 4. Public static non-code assets & static informational HTML ---
    def test_05_public_icons_manifest_and_info_pages_cache_without_vary_or_cors(self):
        for p in ("/favicon.svg", "/icon-192.png", "/manifest.json", "/robots.txt", "/sitemap.xml"):
            s, h, _ = self._req(p, headers={"Origin": "https://kindid.in"})
            self.assertEqual(s, 200, p)
            self.assertEqual(h.get("cache-control"), "public, max-age=86400, s-maxage=300", p)
            self.assertIsNone(h.get("vary"), p)
            self.assertIsNone(h.get("access-control-allow-origin"), p)

        for p in ("/about", "/campuses", "/privacy", "/terms"):
            s, h, _ = self._req(p, headers={"Origin": "https://kindid.in"})
            self.assertEqual(s, 200, p)
            self.assertEqual(h.get("cache-control"), "public, max-age=300, must-revalidate", p)
            self.assertIsNone(h.get("vary"), p)
            self.assertIsNone(h.get("access-control-allow-origin"), p)

    # --- 5. /sw.js, SPA shell /, /invite/*, dynamic OG ---
    def test_06_sw_and_html_shell_policies(self):
        s_sw, h_sw, _ = self._req("/sw.js", headers={"Origin": "https://kindid.in"})
        self.assertEqual(s_sw, 200)
        self.assertEqual(h_sw.get("cache-control"), "no-cache, no-store, must-revalidate")
        self.assertIsNone(h_sw.get("vary"))
        self.assertIsNone(h_sw.get("access-control-allow-origin"))

        for shell_path in ("/", "/invite/abc123"):
            s, h, _ = self._req(shell_path, headers={"Origin": "https://kindid.in"})
            self.assertEqual(s, 200, shell_path)
            self.assertEqual(h.get("cache-control"), "public, max-age=0, must-revalidate", shell_path)
            self.assertTrue(h.get("etag"), shell_path)
            self.assertEqual(h.get("vary"), "Origin", shell_path)
            self.assertEqual(h.get("access-control-allow-origin"), "https://kindid.in")

            s_evil, h_evil, _ = self._req(shell_path, headers={"Origin": "https://evilkindid.in"})
            self.assertEqual(s_evil, 200)
            self.assertEqual(h_evil.get("vary"), "Origin")
            self.assertIsNone(h_evil.get("access-control-allow-origin"))

        # Dynamic query HTML / OG is never cached
        for dyn in ("/?moment=invalid", "/?foo=bar"):
            s_d, h_d, _ = self._req(dyn, headers={"Origin": "https://kindid.in"})
            self.assertEqual(s_d, 200, dyn)
            self.assertEqual(h_d.get("cache-control"), "no-cache, no-store, must-revalidate", dyn)
            self.assertEqual(h_d.get("vary"), "Origin", dyn)

    # --- 6. API, admin, OPTIONS, private attachments, errors & CORS preservation ---
    def test_07_api_admin_options_private_and_errors_never_public_and_keep_cors(self):
        restricted_paths = [
            "/health",
            "/api/public/config",
            "/api/feed",
            "/api/me",
            "/admin",
            "/admin.html",
            "/admin.js",
            f"/admin.js?v={release_identity.get_asset_version(os.path.join(ROOT, 'admin.js'))}",
            "/./admin.js",
            "/requirements.txt",
            "/does-not-exist-check",
            "/index.html",
            f"/api/chat/attachments/{self._att_id}",
        ]
        for p in restricted_paths:
            hdrs = {"Origin": "https://kindid.in"}
            if p.startswith(("/api/me", "/api/chat/attachments/")):
                hdrs["Authorization"] = f"Bearer {self._token}"
            s, h, _ = self._req(p, headers=hdrs)
            cc = h.get("cache-control", "").lower()
            self.assertNotIn("public", cc, f"{p} status={s} cc={cc!r}")
            self.assertIn("no-store", cc, f"{p} status={s} cc={cc!r}")
            self.assertEqual(h.get("vary"), "Origin", p)
            self.assertEqual(h.get("access-control-allow-origin"), "https://kindid.in", p)
            self.assertEqual(h.get("access-control-allow-credentials"), "true", p)

            # Untrusted origin gets NO ACAO / ACAC
            bad_hdrs = dict(hdrs, Origin="https://evilkindid.in")
            _, h_bad, _ = self._req(p, headers=bad_hdrs)
            self.assertEqual(h_bad.get("vary"), "Origin", p)
            self.assertIsNone(h_bad.get("access-control-allow-origin"), p)
            self.assertIsNone(h_bad.get("access-control-allow-credentials"), p)

        # Preflight OPTIONS preserved
        s_opt, h_opt, _ = self._req(
            "/api/feed",
            method="OPTIONS",
            headers={"Origin": "https://www.kindid.in", "Access-Control-Request-Method": "POST"},
        )
        self.assertEqual(s_opt, 200)
        self.assertEqual(h_opt.get("cache-control"), "no-cache, no-store, must-revalidate")
        self.assertEqual(h_opt.get("vary"), "Origin")
        self.assertEqual(h_opt.get("access-control-allow-origin"), "https://www.kindid.in")
        self.assertEqual(h_opt.get("access-control-allow-credentials"), "true")

        # 503 shell unavailable retains no-store
        with unittest.mock.patch.object(
            server.release_identity, "render_index_html", side_effect=RuntimeError("boom")
        ):
            s503, h503, _ = self._req("/", headers={"Origin": "https://kindid.in"})
        self.assertEqual(s503, 503)
        self.assertEqual(h503.get("cache-control"), "no-store")
        self.assertEqual(h503.get("vary"), "Origin")

    # --- 7. Explicit cache overrides can NEVER make protected responses publicly cacheable ---
    def test_08_unsafe_explicit_cache_overrides_are_rejected(self):
        unsafe_values = [
            "public, max-age=3600",
            "public, immutable",
            "public, no-store",
            "max-age=600",
            "private, max-age=86400",
            "private, no-store, max-age=300",
            "no-store, s-maxage=60",
        ]
        targets = [
            "/api/test/override-leak?status=200",
            "/api/chat/attachments/att_test_override?status=200",
            "/admin/test-override?status=200",
            "/test-error-override?status=403",
            "/test-error-override?status=404",
            "/test-error-override?status=503",
            "/test-public-override",
        ]
        for target in targets:
            sep = "&" if "?" in target else "?"
            for raw_val in unsafe_values:
                q_val = urllib.parse.quote(raw_val, safe="")
                hdrs = {"Authorization": f"Bearer {self._token}", "Origin": "https://kindid.in"}
                _, h, _ = self._req(f"{target}{sep}override={q_val}", headers=hdrs)
                self.assertEqual(
                    h.get("cache-control"),
                    "no-cache, no-store, must-revalidate",
                    f"target={target} override={raw_val}",
                )
                self.assertEqual(h.get("vary"), "Origin", f"target={target} override={raw_val}")

        # Safe restrictive overrides remain intact
        for safe_val in ("no-store", "private, no-store"):
            q_val = urllib.parse.quote(safe_val, safe="")
            _, h_ok, _ = self._req(f"/api/test/override-leak?status=200&override={q_val}")
            self.assertEqual(h_ok.get("cache-control"), safe_val)
            _, h_err, _ = self._req(f"/test-error-override?status=404&override={q_val}")
            self.assertEqual(h_err.get("cache-control"), safe_val)

    # --- 8. Chat attachment emits exactly one Cache-Control header ---
    def test_09_chat_attachment_emits_single_no_store_cache_control(self):
        path = f"/api/chat/attachments/{self._att_id}"
        for origin, expected_acao in (("https://kindid.in", "https://kindid.in"), ("https://evilkindid.in", None)):
            s, h, raw, body = self._req_raw(
                path,
                headers={"Authorization": f"Bearer {self._token}", "Origin": origin},
            )
            self.assertEqual(s, 200)
            self.assertGreater(len(body), 0)
            self.assertEqual(raw.get_all("Cache-Control"), ["no-cache, no-store, must-revalidate"])
            self.assertEqual(raw.get_all("Vary"), ["Origin"])
            self.assertEqual(h.get("pragma"), "no-cache")
            self.assertEqual(h.get("expires"), "0")
            self.assertEqual(h.get("x-robots-tag"), "noindex, nofollow")
            self.assertEqual(h.get("access-control-allow-origin"), expected_acao)

    # --- 9. Invite rewrite preserves path classification & query strings (GET + HEAD) ---
    def test_10_invite_routes_preserve_noindex_and_query_policy_get_and_head(self):
        for method in ("GET", "HEAD"):
            for invite_path in ("/invite/abc123", "/i/xyz987"):
                s, h, raw, body = self._req_raw(invite_path, method=method, headers={"Origin": "https://kindid.in"})
                self.assertEqual(s, 200, f"{method} {invite_path}")
                self.assertEqual(raw.get_all("Cache-Control"), ["public, max-age=0, must-revalidate"])
                self.assertEqual(h.get("x-robots-tag"), "noindex, nofollow", f"{method} {invite_path}")
                self.assertEqual(h.get("vary"), "Origin")
                self.assertEqual(h.get("access-control-allow-origin"), "https://kindid.in")
                self.assertTrue(h.get("etag"))
                if method == "HEAD":
                    self.assertEqual(body, b"")
                else:
                    self.assertGreater(len(body), 0)

            for queried_invite in ("/invite/abc123?foo=bar", "/invite/abc123?moment=m1", "/i/xyz987?utm=wa"):
                s, h, raw, body = self._req_raw(queried_invite, method=method, headers={"Origin": "https://kindid.in"})
                self.assertEqual(s, 200, f"{method} {queried_invite}")
                self.assertEqual(raw.get_all("Cache-Control"), ["no-cache, no-store, must-revalidate"])
                self.assertEqual(h.get("pragma"), "no-cache")
                self.assertEqual(h.get("expires"), "0")
                self.assertEqual(h.get("x-robots-tag"), "noindex, nofollow", f"{method} {queried_invite}")
                self.assertEqual(h.get("vary"), "Origin")
                self.assertEqual(h.get("access-control-allow-origin"), "https://kindid.in")
                if method == "HEAD":
                    self.assertEqual(body, b"")

        # Rewritten invite static asset keeps strict version cache + X-Robots-Tag
        s_js, h_js, _ = self._req(
            f"/invite/app_core.js?v={self.app_js_ver}",
            headers={"Origin": "https://kindid.in"},
        )
        self.assertEqual(s_js, 200)
        self.assertEqual(h_js.get("cache-control"), "public, max-age=31536000, immutable")
        self.assertEqual(h_js.get("x-robots-tag"), "noindex, nofollow")
        self.assertIsNone(h_js.get("vary"))
        self.assertIsNone(h_js.get("access-control-allow-origin"))

        # Rewritten invite/admin.js must not serve admin.js and keeps X-Robots-Tag + shell policy
        with open(os.path.join(ROOT, "admin.js"), "rb") as f:
            admin_js_bytes = f.read()
        s_adm, h_adm, b_adm = self._req("/invite/admin.js", headers={"Origin": "https://kindid.in"})
        self.assertEqual(s_adm, 200)
        self.assertNotEqual(b_adm, admin_js_bytes)
        self.assertEqual(h_adm.get("cache-control"), "public, max-age=0, must-revalidate")
        self.assertEqual(h_adm.get("x-robots-tag"), "noindex, nofollow")
        self.assertEqual(h_adm.get("vary"), "Origin")

        # Direct /admin.js emits exactly one no-store Cache-Control header
        s_adm_dir, _h_adm_dir, raw_adm_dir, _ = self._req_raw("/admin.js", headers={"Origin": "https://kindid.in"})
        self.assertEqual(s_adm_dir, 200)
        self.assertEqual(raw_adm_dir.get_all("Cache-Control"), ["no-cache, no-store, must-revalidate"])

        # Keep-alive connection must NOT leak _is_invite_request onto the next request
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", "/invite/abc123", headers={"Origin": "https://kindid.in", "Connection": "keep-alive"})
            r1 = conn.getresponse()
            r1.read()
            self.assertEqual(r1.status, 200)
            self.assertEqual(r1.getheader("X-Robots-Tag"), "noindex, nofollow")

            conn.request("GET", "/about", headers={"Origin": "https://kindid.in", "Connection": "close"})
            r2 = conn.getresponse()
            r2.read()
            self.assertEqual(r2.status, 200)
            self.assertEqual(r2.getheader("Cache-Control"), "public, max-age=300, must-revalidate")
            self.assertIsNone(r2.getheader("X-Robots-Tag"))
        finally:
            conn.close()

    # --- 10. Symlink-safe asset validation ---
    def test_11_symlink_asset_validation(self):
        if not hasattr(os, "symlink"):
            self.skipTest("os.symlink not supported")

        internal_link = os.path.join(ROOT, "_test_cdn_sym_internal.js")
        external_target = os.path.join(self._tmpdir, "outside_asset.js")
        external_link = os.path.join(ROOT, "_test_cdn_sym_external.js")
        ext_bytes = b"console.log('outside_target');\n"
        with open(external_target, "wb") as f:
            f.write(ext_bytes)
        ext_ver = hashlib.sha256(ext_bytes).hexdigest()[:12]

        try:
            try:
                os.symlink(os.path.join(ROOT, "app_core.js"), internal_link)
                os.symlink(external_target, external_link)
            except OSError as exc:
                self.skipTest(f"symlink creation not permitted: {exc}")

            # Internal symlink inside STATIC_DIR resolves safely and hashes target bytes
            s_in, h_in, _ = self._req(
                f"/_test_cdn_sym_internal.js?v={self.app_js_ver}",
                headers={"Origin": "https://kindid.in"},
            )
            self.assertEqual(s_in, 200)
            self.assertEqual(h_in.get("cache-control"), "public, max-age=31536000, immutable")
            self.assertIsNone(h_in.get("vary"))
            self.assertIsNone(h_in.get("access-control-allow-origin"))

            # External symlink resolving outside STATIC_DIR must NOT receive immutable caching
            s_ex, h_ex, _ = self._req(
                f"/_test_cdn_sym_external.js?v={ext_ver}",
                headers={"Origin": "https://kindid.in"},
            )
            self.assertEqual(s_ex, 200)
            self.assertEqual(h_ex.get("cache-control"), "no-cache, no-store, must-revalidate")
            self.assertNotIn("immutable", h_ex.get("cache-control", ""))
        finally:
            for p in (internal_link, external_link):
                if os.path.lexists(p):
                    os.unlink(p)

    # --- 11. 301 redirects, HEAD routes, shell 304, traversal/encoding, newline query ---
    def test_12_redirects_head_shell_304_traversal_and_malformed_queries(self):
        # 301 canonical redirects
        redirects = (
            ("/about.html", "/about"),
            ("/campuses.html", "/campuses"),
            ("/privacy.html", "/privacy"),
            ("/terms.html", "/terms"),
            ("/landing", "/"),
            ("/index.html", "/"),
            ("/uploads", "/uploads/"),
        )
        for src, dst in redirects:
            s, h, body = self._req(src, headers={"Origin": "https://kindid.in"})
            self.assertEqual(s, 301, src)
            self.assertEqual(h.get("location"), dst, src)
            self.assertEqual(body, b"", src)
            self.assertEqual(h.get("cache-control"), "no-cache, no-store, must-revalidate", src)
            self.assertEqual(h.get("vary"), "Origin", src)
            self.assertEqual(h.get("access-control-allow-origin"), "https://kindid.in", src)

            _, h_bad, _ = self._req(src, headers={"Origin": "https://evilkindid.in"})
            self.assertIsNone(h_bad.get("access-control-allow-origin"), src)

        # HEAD on /, /index.html, and versioned JS/CSS
        s_root, h_root, b_root = self._req("/", method="HEAD", headers={"Origin": "https://kindid.in"})
        self.assertEqual(s_root, 200)
        self.assertEqual(b_root, b"")
        self.assertEqual(h_root.get("cache-control"), "public, max-age=0, must-revalidate")
        self.assertTrue(h_root.get("etag"))
        self.assertEqual(h_root.get("vary"), "Origin")
        self.assertEqual(h_root.get("access-control-allow-origin"), "https://kindid.in")

        s_idx, h_idx, b_idx = self._req("/index.html", method="HEAD", headers={"Origin": "https://kindid.in"})
        self.assertEqual(s_idx, 301)
        self.assertEqual(b_idx, b"")
        self.assertEqual(h_idx.get("cache-control"), "no-cache, no-store, must-revalidate")
        self.assertEqual(h_idx.get("vary"), "Origin")

        for asset_url in (f"/app_core.js?v={self.app_js_ver}", f"/style.css?v={self.style_css_ver}"):
            s_a, h_a, b_a = self._req(asset_url, method="HEAD", headers={"Origin": "https://kindid.in"})
            self.assertEqual(s_a, 200, asset_url)
            self.assertEqual(b_a, b"", asset_url)
            self.assertEqual(h_a.get("cache-control"), "public, max-age=31536000, immutable", asset_url)
            self.assertIsNone(h_a.get("vary"), asset_url)
            self.assertIsNone(h_a.get("access-control-allow-origin"), asset_url)

        # 304 SPA shell response preserves shell policy and matching ETag
        s_get, h_get, _ = self._req("/", headers={"Origin": "https://kindid.in"})
        self.assertEqual(s_get, 200)
        shell_etag = h_get.get("etag")
        self.assertTrue(shell_etag)
        s_304, h_304, b_304 = self._req("/", headers={"If-None-Match": shell_etag, "Origin": "https://kindid.in"})
        self.assertEqual(s_304, 304)
        self.assertEqual(b_304, b"")
        self.assertEqual(h_304.get("etag"), shell_etag)
        self.assertEqual(h_304.get("cache-control"), "public, max-age=0, must-revalidate")
        self.assertEqual(h_304.get("vary"), "Origin")
        self.assertEqual(h_304.get("access-control-allow-origin"), "https://kindid.in")

        # Encoded path & normalized traversal to legitimate versioned asset vs blocked traversal
        for ok_path in (f"/%61pp_core.js?v={self.app_js_ver}", f"/uploads/../app_core.js?v={self.app_js_ver}"):
            s_enc, h_enc, _ = self._req(ok_path, headers={"Origin": "https://kindid.in"})
            self.assertEqual(s_enc, 200, ok_path)
            self.assertEqual(h_enc.get("cache-control"), "public, max-age=31536000, immutable", ok_path)
            self.assertIsNone(h_enc.get("vary"), ok_path)
            self.assertIsNone(h_enc.get("access-control-allow-origin"), ok_path)

        for blocked in ("/uploads/../server.py", "/%2e%2e/server.py"):
            s_blk, h_blk, _ = self._req(blocked, headers={"Origin": "https://kindid.in"})
            self.assertEqual(s_blk, 403, blocked)
            self.assertEqual(h_blk.get("cache-control"), "no-cache, no-store, must-revalidate", blocked)
            self.assertEqual(h_blk.get("vary"), "Origin", blocked)

        # Malformed version queries including encoded newline and semicolon separator
        for bad_q in (f"v={self.app_js_ver}%0a", f"v={self.app_js_ver}%0d%0a", f";v={self.app_js_ver}"):
            s_nl, h_nl, _ = self._req(f"/app_core.js?{bad_q}", headers={"Origin": "https://kindid.in"})
            self.assertEqual(s_nl, 200, bad_q)
            self.assertEqual(h_nl.get("cache-control"), "no-cache, no-store, must-revalidate", bad_q)
            self.assertNotIn("immutable", h_nl.get("cache-control", ""), bad_q)
            self.assertIsNone(h_nl.get("vary"), bad_q)
            self.assertIsNone(h_nl.get("access-control-allow-origin"), bad_q)


if __name__ == "__main__":
    unittest.main(verbosity=2)
