#!/usr/bin/env python3
"""
Focused regression test for D4-04: RateLimiter expired-bucket cleanup.

BEFORE: RateLimiter.check_rate_limit() filtered per-key timestamp lists but
NEVER deleted keys from self.buckets. With six call sites keying on
client_ip / user_id, the dictionary grew without bound (one stale key per
client IP / uploader forever) — an unbounded memory leak on a long-running
production process.

AFTER: an amortized, selective TTL sweep runs under the EXISTING lock at most
once per CLEANUP_INTERVAL (512) checks. It deletes ONLY:
  - empty buckets, or
  - buckets whose NEWEST timestamp is older than MAX_WINDOW_SECONDS (60s),
i.e. buckets that can never contribute a valid timestamp to any future check
because every current call site uses window_seconds=60. Active buckets (and
blocked-but-active buckets) are never touched, so a sweep can never reset an
in-flight rate limit. No clear(), no dict rebuild, no background thread, no
new libraries.

All tests are deterministic: time is provided by a fake clock patched into
the server module namespace (no real sleeps). The limiter is pure in-memory,
so no HTTP server or database is involved; call-site integrity is verified
statically against the real server.py source.
"""

import inspect
import os
import re
import sys
import threading
import types
import unittest
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import server  # noqa: E402
from server import RateLimiter  # noqa: E402

SERVER_PY = os.path.join(PROJECT_DIR, "server.py")


class FakeClock:
    """Deterministic time source for the limiter (no real sleeping)."""

    def __init__(self, start=1_000_000.0):
        self.t = float(start)

    def time(self):
        return self.t

    def advance(self, seconds):
        self.t += float(seconds)


class LimiterTestBase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self._patcher = mock.patch.object(server, "time", types.SimpleNamespace(time=self.clock.time))
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        self.rl = RateLimiter()

    # ---- helpers -------------------------------------------------------------
    def seed(self, key, ts_list):
        """Directly inject a bucket (deterministic fixture construction)."""
        self.rl.buckets[key] = list(ts_list)

    def force_sweep(self):
        self.rl._sweep_expired(self.clock.t)

    def trigger_amortized_sweep(self, probe_key=None):
        """Fire the sweep through the real amortized path (ops counter)."""
        self.rl._ops = RateLimiter.CLEANUP_INTERVAL - 1
        self.rl.check_rate_limit(probe_key or "__probe__", 10, 60)
        return self.rl._ops % RateLimiter.CLEANUP_INTERVAL == 0


class TestExistingBehavior(LimiterTestBase):
    """Requirements 1, 2, 11, 12: limit semantics unchanged, call sites intact."""

    def test_01_allows_up_to_limit_then_blocks_then_recovers(self):
        results = [self.rl.check_rate_limit("login:1.2.3.4", 10, 60) for _ in range(10)]
        self.assertTrue(all(results))
        self.assertFalse(self.rl.check_rate_limit("login:1.2.3.4", 10, 60))  # 11th blocked
        self.clock.advance(61)  # whole window elapsed
        self.assertTrue(self.rl.check_rate_limit("login:1.2.3.4", 10, 60))   # recovered

    def test_02_key_reaches_configured_limit_and_is_blocked(self):
        for _ in range(15):
            self.rl.check_rate_limit("verify_reset_otp:5.6.7.8", 15, 60)
        self.assertFalse(self.rl.check_rate_limit("verify_reset_otp:5.6.7.8", 15, 60))

    def test_03_pure_in_memory_no_database_involvement(self):
        src = inspect.getsource(RateLimiter)
        for forbidden in ("get_db", "cursor", "sqlite", "psycopg", "execute(", "DATABASE_URL"):
            self.assertNotIn(forbidden, src)

    def test_04_all_six_call_sites_unchanged(self):
        with open(SERVER_PY, "r", encoding="utf-8") as fh:
            src = fh.read()
        expected = [
            ('forgot_pw:', 10, 60), ('login:', 10, 60), ('verify_reset_otp:', 15, 60),
            ('reset_pw:', 10, 60), ('chat_attach:', 20, 60), ('chat_send:', 60, 60),
        ]
        for prefix, maxr, win in expected:
            pat = re.compile(
                r"check_rate_limit\(f\"%s\{?[^\"]*\"?,\s*max_requests=%d,\s*window_seconds=%d\)" % (re.escape(prefix), maxr, win)
            )
            self.assertTrue(pat.search(src), f"call site missing/changed: {prefix} {maxr}/{win}")
        self.assertIn("rate_limiter = RateLimiter()", src)


class TestSelectiveCleanup(LimiterTestBase):
    """Requirements 3, 4, 5, 6, 10: what the sweep deletes and preserves."""

    def test_05_active_blocked_bucket_survives_sweep(self):
        key = "chat_send:u42"
        for _ in range(60):
            self.assertTrue(self.rl.check_rate_limit(key, 60, 60))
        self.assertFalse(self.rl.check_rate_limit(key, 60, 60))  # now blocked+active
        self.force_sweep()
        self.assertIn(key, self.rl.buckets)
        self.assertEqual(len(self.rl.buckets[key]), 60)

    def test_06_expired_buckets_deleted(self):
        self.seed("forgot_pw:old-ip", [self.clock.t - 120, self.clock.t - 90])
        self.seed("login:old-ip", [self.clock.t - 61])
        self.force_sweep()
        self.assertNotIn("forgot_pw:old-ip", self.rl.buckets)
        self.assertNotIn("login:old-ip", self.rl.buckets)

    def test_07_empty_buckets_deleted(self):
        self.rl.buckets["ghost"] = []
        self.force_sweep()
        self.assertNotIn("ghost", self.rl.buckets)

    def test_08_boundary_newest_exactly_max_window_old_is_kept(self):
        # newest == now - 60 is NOT "older than" the window -> conservative keep
        self.seed("edge:ip", [self.clock.t - 60])
        self.force_sweep()
        self.assertIn("edge:ip", self.rl.buckets)
        self.clock.advance(1)
        self.force_sweep()
        self.assertNotIn("edge:ip", self.rl.buckets)

    def test_09_multiple_keys_independently_preserved_or_removed(self):
        active = "chat_attach:u1"
        blocked = "chat_send:u2"
        expired = "login:9.9.9.9"
        empty = "ghost"
        for _ in range(20):
            self.assertTrue(self.rl.check_rate_limit(active, 20, 60))
        for _ in range(60):
            self.assertTrue(self.rl.check_rate_limit(blocked, 60, 60))
        self.assertFalse(self.rl.check_rate_limit(blocked, 60, 60))
        self.seed(expired, [self.clock.t - 500])
        self.rl.buckets[empty] = []

        before = len(self.rl.buckets)
        self.force_sweep()
        after = len(self.rl.buckets)

        self.assertIn(active, self.rl.buckets)
        self.assertIn(blocked, self.rl.buckets)
        self.assertNotIn(expired, self.rl.buckets)
        self.assertNotIn(empty, self.rl.buckets)
        self.assertLess(after, before)
        self.assertEqual(after, 2)

    def test_10_bucket_count_monotonic_non_increasing_across_sweep(self):
        for i in range(300):
            self.seed(f"stale:{i}", [self.clock.t - 1000])
        self.seed("alive", [self.clock.t])
        before = len(self.rl.buckets)
        self.force_sweep()
        self.assertEqual(len(self.rl.buckets), 1)
        # amortized path: sweep runs BEFORE the probe key's bucket is created,
        # so a single call may add at most one new bucket on top of the sweep.
        before2 = len(self.rl.buckets)
        self.trigger_amortized_sweep(probe_key="fresh:new")
        self.assertLessEqual(len(self.rl.buckets), before2 + 1)
        self.assertIn("fresh:new", self.rl.buckets)


class TestNoRateLimitReset(LimiterTestBase):
    """Requirement 7: cleanup must never reset an active key's history."""

    def test_11_blocked_key_still_blocked_after_many_sweeps(self):
        key = "login:1.1.1.1"
        for _ in range(10):
            self.assertTrue(self.rl.check_rate_limit(key, 10, 60))
        self.assertFalse(self.rl.check_rate_limit(key, 10, 60))
        for _ in range(10):
            self.force_sweep()
            self.assertFalse(self.rl.check_rate_limit(key, 10, 60),
                             "sweep reset an active block")
        self.clock.advance(30)  # still inside the 60s window
        self.force_sweep()
        self.assertFalse(self.rl.check_rate_limit(key, 10, 60))
        self.clock.advance(31)  # window elapsed -> recovery allowed
        self.assertTrue(self.rl.check_rate_limit(key, 10, 60))

    def test_12_history_timestamps_preserved_by_sweep(self):
        key = "forgot_pw:2.2.2.2"
        for _ in range(5):
            self.assertTrue(self.rl.check_rate_limit(key, 10, 60))
        snapshot = list(self.rl.buckets[key])
        self.force_sweep()
        self.assertEqual(self.rl.buckets[key], snapshot)


class TestMemoryBehavior(LimiterTestBase):
    """Requirements 8, 13 + the deterministic MEMORY TEST."""

    def test_13_memory_many_expired_buckets_swept_active_survives_limited(self):
        # 5000 long-expired buckets + 2 active buckets (one blocked).
        for i in range(5000):
            self.seed(f"chat_send:stale-{i}", [self.clock.t - 3600])
        active = "chat_send:active-user"
        for _ in range(60):
            self.assertTrue(self.rl.check_rate_limit(active, 60, 60))
        self.assertFalse(self.rl.check_rate_limit(active, 60, 60))
        self.seed("login:recent", [self.clock.t - 10])

        self.assertEqual(len(self.rl.buckets), 5002)
        self.assertTrue(self.trigger_amortized_sweep(probe_key="__probe__"))
        # 2 active + 1 probe bucket remain; all 5000 expired buckets gone.
        self.assertEqual(len(self.rl.buckets), 3)
        self.assertIn(active, self.rl.buckets)
        self.assertIn("login:recent", self.rl.buckets)
        # Active bucket is STILL rate-limited (not reset by cleanup).
        self.assertFalse(self.rl.check_rate_limit(active, 60, 60))

    def test_14_same_key_never_grows_unbounded(self):
        key = "chat_send:chatty"
        for round_no in range(200):
            for _ in range(20):
                self.rl.check_rate_limit(key, 60, 60)
            self.clock.advance(10)  # rolling window; sweeps fire every 512 ops
            self.assertLessEqual(len(self.rl.buckets[key]), 60)
            self.assertEqual(len(self.rl.buckets), 1)  # never more than one bucket

    def test_15_sweep_is_amortized_not_every_call(self):
        self.seed("stale:x", [self.clock.t - 9999])
        for _ in range(RateLimiter.CLEANUP_INTERVAL - 1):
            self.rl.check_rate_limit("k", 10, 60)
        self.assertIn("stale:x", self.rl.buckets)  # not swept yet
        self.rl.check_rate_limit("k", 10, 60)      # 512th op fires the sweep
        self.assertNotIn("stale:x", self.rl.buckets)


class TestConcurrency(LimiterTestBase):
    """Requirement 9: thread safety under the existing lock."""

    def test_16_concurrent_access_thread_safe(self):
        results = []
        lock = threading.Lock()

        def worker(thread_no):
            local = []
            for i in range(150):
                ok = self.rl.check_rate_limit(f"login:t{thread_no % 4}", 10, 60)
                local.append(ok)
                if i % 50 == 0:
                    self.clock.advance(0.001)
            with lock:
                results.extend(local)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads), "deadlock detected")
        # Per-key window invariant: at most 10 successful admissions per window.
        for key, history in self.rl.buckets.items():
            self.assertIsInstance(history, list)
            self.assertLessEqual(len(history), 12)  # <= limit + boundary churn
            if history:
                self.assertEqual(history, sorted(history))
        # Global admissions within the (barely advancing) window are bounded.
        self.assertLessEqual(sum(1 for r in results if r), 4 * 10 + 16)


class TestLongWindowPreservation(LimiterTestBase):
    """Long-window limiters (e.g. 900s admin login / forgot-password OTP) must not reset after 60s."""

    def test_17_long_window_bucket_survives_sweep_until_window_expires(self):
        fp_key = "forgot_pw_id:user@example.com"
        admin_key = "admin_login_1.2.3.4_admin"
        for _ in range(3):
            self.assertTrue(self.rl.check_rate_limit(fp_key, 3, 900))
        self.assertFalse(self.rl.check_rate_limit(fp_key, 3, 900))
        for _ in range(5):
            self.assertTrue(self.rl.check_rate_limit(admin_key, 5, 900))
        self.assertFalse(self.rl.check_rate_limit(admin_key, 5, 900))

        for delta in (61, 240, 598):  # cumulative 61s, 301s, 899s
            self.clock.advance(delta)
            self.force_sweep()
            self.assertIn(fp_key, self.rl.buckets)
            self.assertIn(admin_key, self.rl.buckets)
            self.assertFalse(self.rl.check_rate_limit(fp_key, 3, 900))
            self.assertFalse(self.rl.check_rate_limit(admin_key, 5, 900))

        self.clock.advance(2)  # cumulative 901s -> window expired
        self.force_sweep()
        self.assertNotIn(fp_key, self.rl.buckets)
        self.assertNotIn(admin_key, self.rl.buckets)
        self.assertNotIn(fp_key, self.rl._expires)
        self.assertNotIn(admin_key, self.rl._expires)
        self.assertTrue(self.rl.check_rate_limit(fp_key, 3, 900))
        self.assertTrue(self.rl.check_rate_limit(admin_key, 5, 900))

    def test_18_short_window_swept_while_long_window_kept(self):
        short_key = "login:1.2.3.4"
        long_key = "forgot_pw_id:alice"
        self.assertTrue(self.rl.check_rate_limit(short_key, 10, 60))
        for _ in range(3):
            self.assertTrue(self.rl.check_rate_limit(long_key, 3, 900))

        self.clock.advance(61)
        self.trigger_amortized_sweep(probe_key="__probe__")
        self.assertNotIn(short_key, self.rl.buckets)
        self.assertNotIn(short_key, self.rl._expires)
        self.assertIn(long_key, self.rl.buckets)
        self.assertFalse(self.rl.check_rate_limit(long_key, 3, 900))

    def test_19_clear_resets_buckets_and_deadlines(self):
        self.assertTrue(self.rl.check_rate_limit("k1", 5, 900))
        self.assertTrue(self.rl.check_rate_limit("k2", 5, 60))
        self.rl._ops = 123
        self.rl._last_sweep_at = self.clock.t
        self.rl.clear()
        self.assertEqual(self.rl.buckets, {})
        self.assertEqual(self.rl._expires, {})
        self.assertEqual(self.rl._ops, 0)
        self.assertIsNone(self.rl._last_sweep_at)

    def test_20_orphan_expires_entries_pruned_on_sweep(self):
        self.assertTrue(self.rl.check_rate_limit("orphan_a", 3, 900))
        self.assertTrue(self.rl.check_rate_limit("orphan_b", 3, 60))
        self.assertTrue(self.rl.check_rate_limit("live", 3, 900))
        # Simulate external direct deletion/mutation of buckets
        del self.rl.buckets["orphan_a"]
        del self.rl.buckets["orphan_b"]
        self.assertIn("orphan_a", self.rl._expires)
        self.force_sweep()
        self.assertNotIn("orphan_a", self.rl._expires)
        self.assertNotIn("orphan_b", self.rl._expires)
        self.assertIn("live", self.rl.buckets)
        self.assertIn("live", self.rl._expires)

    def test_21_capacity_cap_reclaims_expired_and_never_evicts_active_lockouts(self):
        self.rl = RateLimiter(max_buckets=50)

        # Active security lockout key
        locked = "admin_login_1.2.3.4_root"
        for _ in range(5):
            self.assertTrue(self.rl.check_rate_limit(locked, 5, 900))
        self.assertFalse(self.rl.check_rate_limit(locked, 5, 900))

        # Fill remaining 49 slots with active keys
        for i in range(49):
            self.assertTrue(self.rl.check_rate_limit(f"forgot_pw_id:u{i}", 3, 900))
        self.assertEqual(len(self.rl.buckets), 50)

        # New key under full active capacity fails closed and never evicts lockout
        self.assertFalse(self.rl.check_rate_limit("forgot_pw_id:overflow", 3, 900))
        self.assertEqual(len(self.rl.buckets), 50)
        self.assertIn(locked, self.rl.buckets)
        self.assertFalse(self.rl.check_rate_limit(locked, 5, 900))

        # Advance 61s with one short-window key added after clearing 1 slot:
        # verify expired slots are reclaimed before denying new keys.
        self.rl.clear()
        for i in range(50):
            self.assertTrue(self.rl.check_rate_limit(f"login:old{i}", 10, 60))
        self.assertFalse(self.rl.check_rate_limit("login:while_full", 10, 60))
        self.clock.advance(61)
        self.assertTrue(self.rl.check_rate_limit("login:after_expiry", 10, 60))
        self.assertEqual(len(self.rl.buckets), 1)

    def test_22_shorter_window_reuse_neither_shortens_lockout_nor_repins_to_900s(self):
        key = "mixed:user"
        # At t=0: admit with 900s -> deadline t=900
        self.assertTrue(self.rl.check_rate_limit(key, 5, 900))
        # At t=10: shorter 60s window must NOT shorten the t=900 deadline
        self.clock.advance(10)
        self.assertTrue(self.rl.check_rate_limit(key, 5, 60))
        self.clock.advance(70)  # t=80 (past 10+60=70, before 900)
        self.force_sweep()
        self.assertIn(key, self.rl.buckets)

        # At t=890: reuse with 60s -> deadline should be 890+60=950 (NOT 890+900=1790)
        self.clock.advance(810)  # t=890
        self.assertTrue(self.rl.check_rate_limit(key, 5, 60))
        self.clock.advance(59)  # t=949 -> still kept
        self.force_sweep()
        self.assertIn(key, self.rl.buckets)
        self.clock.advance(2)  # t=951 -> expired cleanly without 900s re-pinning
        self.force_sweep()
        self.assertNotIn(key, self.rl.buckets)
        self.assertNotIn(key, self.rl._expires)

    def test_23_boundary_exact_deadline_kept_and_one_second_later_swept(self):
        key = "edge:900"
        self.assertTrue(self.rl.check_rate_limit(key, 3, 900))
        self.clock.advance(900)  # now == deadline -> conservative keep
        self.force_sweep()
        self.assertIn(key, self.rl.buckets)
        self.clock.advance(1)  # now > deadline -> swept
        self.force_sweep()
        self.assertNotIn(key, self.rl.buckets)
        self.assertNotIn(key, self.rl._expires)


class TestNamespaceIsolationAndCooldown(LimiterTestBase):
    """Namespace isolation for forgot_pw_id and sweep cooldown at capacity."""

    def test_24_forgot_pw_id_exhaustion_does_not_block_login_or_capture(self):
        fp_rl = server.RateLimiter(max_buckets=50)
        main_rl = server.RateLimiter(max_buckets=50)
        with mock.patch.object(server, "forgot_pw_id_rate_limiter", fp_rl), \
             mock.patch.object(server, "rate_limiter", main_rl):
            for i in range(50):
                self.assertTrue(server.forgot_pw_id_rate_limiter.check_rate_limit(f"forgot_pw_id:u{i}", 3, 900))
            # Exhausted forgot-password limiter denies new churn keys
            self.assertFalse(server.forgot_pw_id_rate_limiter.check_rate_limit("forgot_pw_id:overflow", 3, 900))
            # Unrelated endpoints on main rate_limiter remain completely unaffected
            self.assertTrue(server.rate_limiter.check_rate_limit("login:203.0.113.5", 10, 60))
            self.assertTrue(server.rate_limiter.check_rate_limit("moments_capture:u_legit", 15, 60))
            self.assertEqual(len(main_rl.buckets), 2)

    def test_25_server_routes_forgot_pw_id_to_dedicated_limiter(self):
        with open(SERVER_PY, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("forgot_pw_id_rate_limiter = RateLimiter(max_buckets=5000)", src)
        self.assertIn('forgot_pw_id_rate_limiter.check_rate_limit(f"forgot_pw_id:{alias_handle}", max_requests=3, window_seconds=900)', src)
        self.assertNotIn('rate_limiter.check_rate_limit(f"forgot_pw_id:', src.replace("forgot_pw_id_rate_limiter.check_rate_limit", ""))

    def test_26_capacity_sweep_cooldown_prevents_repeated_full_sweeps(self):
        rl = RateLimiter(max_buckets=20)
        for i in range(20):
            self.assertTrue(rl.check_rate_limit(f"login:ip{i}", 10, 60))

        sweep_calls = [0]
        orig_sweep = rl._sweep_expired

        def counting_sweep(now_val):
            sweep_calls[0] += 1
            return orig_sweep(now_val)

        rl._sweep_expired = counting_sweep
        # 200 rejected new keys inside the 1.0s cooldown must run AT MOST 1 sweep
        for i in range(200):
            self.assertFalse(rl.check_rate_limit(f"login:flood{i}", 10, 60))
            self.clock.advance(0.002)  # 0.4s total elapsed < 1.0s cooldown
        self.assertEqual(sweep_calls[0], 1)

        # Once expired AND cooldown elapsed, next new key reclaims expired entries
        self.clock.advance(61.0)
        self.assertTrue(rl.check_rate_limit("login:recovered", 10, 60))
        self.assertEqual(sweep_calls[0], 2)
        self.assertEqual(len(rl.buckets), 1)

    def test_27_concurrent_new_key_burst_never_exceeds_max_buckets_or_evicts_lockout(self):
        rl = RateLimiter(max_buckets=40)
        locked = "admin_login_1.2.3.4_root"
        for _ in range(5):
            self.assertTrue(rl.check_rate_limit(locked, 5, 900))
        self.assertFalse(rl.check_rate_limit(locked, 5, 900))

        def worker(tid):
            for i in range(100):
                rl.check_rate_limit(f"churn:{tid}:{i}", 3, 900)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)
        self.assertFalse(any(th.is_alive() for th in threads))
        self.assertLessEqual(len(rl.buckets), 40)
        self.assertLessEqual(len(rl._expires), 40)
        self.assertIn(locked, rl.buckets)
        self.assertFalse(rl.check_rate_limit(locked, 5, 900))


class TestForgotPasswordCanonicalKey(unittest.TestCase):
    """End-to-end HTTP tests proving canonical alias_handle keying on /api/auth/forgot-password."""

    def setUp(self):
        import json as _json
        import tempfile as _tempfile
        import urllib.error as _urlerr
        import urllib.request as _urlreq

        self._json = _json
        self._urlerr = _urlerr
        self._urlreq = _urlreq
        self.tmpdir = _tempfile.TemporaryDirectory()
        self._orig_db = server.DB_FILE
        self._orig_db_url = server.DATABASE_URL
        self._rl_patch = mock.patch.object(server, "rate_limiter", RateLimiter())
        self._fp_rl_patch = mock.patch.object(server, "forgot_pw_id_rate_limiter", RateLimiter(max_buckets=50))
        self._rl_patch.start()
        self._fp_rl_patch.start()
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(self.tmpdir.name, "test_fp_canonical.db")
        server.init_db()
        self.httpd = server.KandidThreadingServer(("127.0.0.1", 0), server.KandidHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        self._fp_rl_patch.stop()
        self._rl_patch.stop()
        server.DB_FILE = self._orig_db
        server.DATABASE_URL = self._orig_db_url
        self.tmpdir.cleanup()

    def _forgot_pw(self, identifier):
        req = self._urlreq.Request(
            f"http://127.0.0.1:{self.port}/api/auth/forgot-password",
            data=self._json.dumps({"identifier": identifier}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._urlreq.urlopen(req, timeout=5) as resp:
                return resp.status
        except self._urlerr.HTTPError as err:
            code = err.code
            err.close()
            return code

    def test_28_at_prefix_variants_share_single_account_bucket_and_other_account_isolated(self):
        # alice, @alice, @@alice must consume the same 3/900s bucket
        self.assertNotEqual(self._forgot_pw("alice"), 429)
        self.assertNotEqual(self._forgot_pw("@alice"), 429)
        self.assertNotEqual(self._forgot_pw("@@alice"), 429)
        self.assertEqual(self._forgot_pw("alice"), 429)
        self.assertEqual(self._forgot_pw("@alice"), 429)
        self.assertEqual(self._forgot_pw("@@@alice"), 429)
        # Distinct canonical account remains isolated
        self.assertNotEqual(self._forgot_pw("bob"), 429)

    def test_29_ceo_and_ceo_1_share_single_account_bucket(self):
        self.assertNotEqual(self._forgot_pw("ceo"), 429)
        self.assertNotEqual(self._forgot_pw("ceo_1"), 429)
        self.assertNotEqual(self._forgot_pw("@ceo_1"), 429)
        self.assertEqual(self._forgot_pw("ceo"), 429)
        self.assertEqual(self._forgot_pw("ceo_1"), 429)

    def test_30_ip_limit_unchanged_and_shared_limiter_isolated_from_fp_churn(self):
        # Per-IP limit remains 10 requests / 60s across distinct canonical accounts
        for i in range(10):
            self.assertNotEqual(self._forgot_pw(f"distinct_user_{i}"), 429)
        self.assertEqual(self._forgot_pw("distinct_user_10"), 429)

        # Filling forgot_pw_id_rate_limiter must NOT affect login capacity on rate_limiter
        for i in range(50):
            server.forgot_pw_id_rate_limiter.check_rate_limit(f"forgot_pw_id:churn_{i}", 3, 900)
        self.assertFalse(server.forgot_pw_id_rate_limiter.check_rate_limit("forgot_pw_id:overflow", 3, 900))
        self.assertTrue(server.rate_limiter.check_rate_limit("login:203.0.113.77", 10, 60))


if __name__ == "__main__":
    unittest.main(verbosity=2)
