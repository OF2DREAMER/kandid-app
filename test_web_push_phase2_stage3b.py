#!/usr/bin/env python3
"""
Web Push Phase 2 Stage 3B — Background Worker & Shutdown Tests (SQLite + Mocked Transport).

Covers:
1. Disabled mode: no worker thread created and zero DB queries.
2. Invalid VAPID config: fail-closed worker startup without crashing server.
3. Worker starts exactly once (idempotent under concurrent/repeated calls).
4. New outbox event triggers local wake (and wake errors never break enqueue).
5. Duplicate enqueue does not trigger unnecessary wake.
6. Adaptive idle backoff (30->60->120->300->600, max cap) and wake/claim reset.
7. Database error backoff with bounded jitter; wakes do not bypass DB error backoff.
8. Pool exhaustion recovery without killing the worker.
9. One-outbox / one-delivery bounded sequential claim processing.
10. Slow multi-device delivery and lease safety (no premature lease expiry).
11. Insufficient outbox lease headroom prevents starting another send.
12. Stop event during processing halts cleanly and preserves progress.
13. Active delivery finalizes during shutdown before worker exits.
14. Quiet-hour outbox & delivery attempt refund (prolonged deferral + recovery).
15. Auth breaker outbox & delivery attempt refund (prolonged outage + recovery + 24h TTL expired / sent-with-expired-pending).
16. Genuine network failure (and mixed retry+deferral) never receives an attempt refund.
17. SIGTERM shutdown via self-pipe coordinator thread (idle & active DB claim).
18. SIGINT shutdown + clean normal-exit cleanup (no spurious shutdown call).
19. Pooled connection cleanup on success and exception.
20. Sanitized operational logging (zero keys, endpoints, tokens, PII, raw exceptions).
21. Worker crash recovery and stale lease recovery without re-sending already-sent devices.
22. Lease/headroom/shutdown/max_idle config cross-validation & delivery lease clamping.
23. Early shutdown signal aborts _start_push_worker without clearing stop event.
24. Expired outbox with live vs stale processing delivery (no orphaned rows) & malformed created_at.
25. Quiet-hours enqueue skips immediate wake; DB refund guard rejects processing / NULL / <1s next_attempt_at.
26. Overlapping SIGTERM+SIGINT self-pipe signals & concurrent _start_push_worker race.

Never sends real push notifications.
"""

import contextlib
import io
import os
import signal
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

os.environ.setdefault("KANDID_SKIP_STARTUP_NETWORK", "1")
os.environ.setdefault("DATABASE_URL", "")

import server  # noqa: E402


FAKE_ENDPOINT_PREFIX = "https://fcm.googleapis.com/fcm/send/"
FAKE_P256DH = "B" + "A" * 86
FAKE_AUTH = "MDEyMzQ1Njc4OWFiY2RlZg"  # base64url(b"0123456789abcdef")


class _FakeClock:
    def __init__(self, start_dt=None, start_mono=1000.0):
        self.dt = start_dt or datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        self.mono = float(start_mono)

    def now_utc(self):
        return self.dt

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.dt += timedelta(seconds=float(seconds))
        self.mono += float(seconds)


class TestPushStage3BWorker(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db_file = server.DB_FILE
        server.DB_FILE = os.path.join(self._tmpdir.name, "test_s3b.db")
        server.init_db()
        server._stop_push_worker(timeout=2.0)
        server._PUSH_WORKER_STOP_EVENT.clear()
        server._PUSH_WORKER_WAKE_EVENT.clear()
        server._push_auth_breaker_reset()
        self._env_patch = mock.patch.dict(os.environ, {"PUSH_ENABLED": "1"}, clear=False)
        self._env_patch.start()
        self._dns_patch = mock.patch.object(
            server, "_resolve_push_host_ips", return_value=["142.250.180.1"]
        )
        self._dns_patch.start()

    def tearDown(self):
        server._stop_push_worker(timeout=3.0)
        server._PUSH_WORKER_STOP_EVENT.clear()
        server._PUSH_WORKER_WAKE_EVENT.clear()
        server._push_auth_breaker_reset()
        self._dns_patch.stop()
        self._env_patch.stop()
        server.DB_FILE = self._orig_db_file
        self._tmpdir.cleanup()

    def _seed_user_and_session(self, uid, email=None, quiet_start=22, quiet_end=8, tz="UTC", dm_enabled=1, reaction_enabled=1):
        now_dt = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        exp_iso = (now_dt + timedelta(days=30)).isoformat()
        sid = f"sess_{uid}"
        conn = server.get_db()
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT OR IGNORE INTO users (id, name, handle, email, password_hash, salt, account_status, role) "
                "VALUES (?, ?, ?, ?, 'hash', 'salt', 'active', 'user')",
                (uid, f"User {uid}", f"h_{uid}", email or f"{uid}@example.com"),
            )
            cur.execute(
                "INSERT OR IGNORE INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                (sid, uid, f"tok_{uid}", exp_iso),
            )
            cur.execute(
                "INSERT OR REPLACE INTO notification_preferences "
                "(user_id, dm_enabled, reaction_enabled, daily_reminder_enabled, reminder_hour_local, timezone, quiet_start_hour, quiet_end_hour) "
                "VALUES (?, ?, ?, 0, 20, ?, ?, ?)",
                (uid, dm_enabled, reaction_enabled, tz, quiet_start, quiet_end),
            )
            conn.commit()
        finally:
            conn.close()
        return sid

    def _seed_subscription(self, sub_id, uid, sid):
        conn = server.get_db()
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO push_subscriptions (id, user_id, session_id, endpoint, p256dh, auth, is_active, failure_count) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, 0)",
                (sub_id, uid, sid, f"{FAKE_ENDPOINT_PREFIX}{sub_id}", FAKE_P256DH, FAKE_AUTH),
            )
            conn.commit()
        finally:
            conn.close()

    def _seed_dm(self, msg_id, sender_id, receiver_id):
        conn = server.get_db()
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO messages (id, sender_id, receiver_id, content, is_deleted_for_everyone, receiver_state) "
                "VALUES (?, ?, ?, 'secret text', 0, 'active')",
                (msg_id, sender_id, receiver_id),
            )
            conn.commit()
        finally:
            conn.close()

    def _fetch_outbox(self, outbox_id=None):
        conn = server.get_db()
        try:
            cur = conn.cursor()
            if outbox_id:
                cur.execute("SELECT * FROM push_delivery_outbox WHERE id = ?", (outbox_id,))
            else:
                cur.execute("SELECT * FROM push_delivery_outbox ORDER BY created_at ASC, id ASC")
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def _fetch_deliveries(self, outbox_id):
        conn = server.get_db()
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM push_deliveries WHERE outbox_id = ? ORDER BY id ASC", (outbox_id,))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def _setup_dm_event(self, msg_id="m1", sender="u_a", receiver="u_b", sub_ids=("s1",), now_utc=None, quiet_start=22, quiet_end=8):
        self._seed_user_and_session(sender, quiet_start=quiet_start, quiet_end=quiet_end)
        sid_b = self._seed_user_and_session(receiver, quiet_start=quiet_start, quiet_end=quiet_end)
        for s in sub_ids:
            self._seed_subscription(s, receiver, sid_b)
        self._seed_dm(msg_id, sender, receiver)
        enq = server._enqueue_dm_push_event(
            msg_id, sender, receiver, now_utc=now_utc or datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        )
        self.assertTrue(enq)
        rows = self._fetch_outbox()
        return [r for r in rows if r["dedupe_key"] == f"dm:{msg_id}"][0]

    def test_01_disabled_mode_no_thread_zero_db_queries(self):
        with mock.patch.dict(os.environ, {"PUSH_ENABLED": "0"}, clear=False):
            with mock.patch.object(server, "get_db", side_effect=AssertionError("DB must not be touched")):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    started = server._start_push_worker(vapid_obj=object(), subject="mailto:support@kindid.in")
                self.assertFalse(started)
                self.assertIsNone(server._PUSH_WORKER_THREAD)
                cyc = server._run_push_worker_cycle(object(), "mailto:support@kindid.in")
                self.assertEqual(cyc["status"], "disabled")
                server._push_worker_loop(
                    object(),
                    "mailto:support@kindid.in",
                    stop_event=threading.Event(),
                    wake_event=threading.Event(),
                    max_iterations=3,
                )
                self.assertFalse(server._wake_push_worker())

    def test_02_invalid_vapid_refuses_start_without_secret_leak(self):
        secret_priv = "SUPER_SECRET_PRIVATE_KEY_MATERIAL_9999"
        secret_pub = "SUPER_SECRET_PUBLIC_KEY_MATERIAL_8888"
        buf = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {
                "PUSH_ENABLED": "1",
                "VAPID_PUBLIC_KEY": secret_pub,
                "VAPID_PRIVATE_KEY": secret_priv,
                "VAPID_SUBJECT": "mailto:support@kindid.in",
            },
            clear=False,
        ):
            with contextlib.redirect_stdout(buf):
                started = server._start_push_worker()
        self.assertFalse(started)
        self.assertIsNone(server._PUSH_WORKER_THREAD)
        out = buf.getvalue()
        self.assertIn("start_refused", out)
        self.assertIn("error_code=VAPID_", out)
        self.assertNotIn(secret_priv, out)
        self.assertNotIn(secret_pub, out)

    def test_03_worker_starts_exactly_once(self):
        ev_block = threading.Event()
        with mock.patch.object(
            server,
            "_run_push_worker_cycle",
            side_effect=lambda *a, **k: (ev_block.wait(timeout=0.05), {"status": "idle", "claimed_outbox": 0, "processed_deliveries": 0})[1],
        ):
            first = server._start_push_worker(
                vapid_obj=object(),
                subject="mailto:support@kindid.in",
                config={"outbox_lease_seconds": 180, "delivery_lease_seconds": 60, "max_idle_seconds": 30, "min_headroom_seconds": 35.0, "shutdown_join_seconds": 5.0},
            )
            t1 = server._PUSH_WORKER_THREAD
            second = server._start_push_worker(vapid_obj=object(), subject="mailto:support@kindid.in")
            t2 = server._PUSH_WORKER_THREAD
            self.assertTrue(first)
            self.assertFalse(second)
            self.assertIs(t1, t2)
            self.assertTrue(t1.daemon)
            self.assertTrue(server._stop_push_worker(timeout=3.0))

    def test_04_and_05_new_event_wakes_duplicate_does_not_and_wake_error_safe(self):
        self._seed_user_and_session("u_a")
        sid_b = self._seed_user_and_session("u_b")
        self._seed_subscription("s1", "u_b", sid_b)
        self._seed_dm("m1", "u_a", "u_b")

        server._PUSH_WORKER_WAKE_EVENT.clear()
        with mock.patch.object(server, "_wake_push_worker", wraps=server._wake_push_worker) as wake_spy:
            self.assertTrue(server._enqueue_dm_push_event("m1", "u_a", "u_b", now_utc=datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)))
            self.assertEqual(wake_spy.call_count, 1)
            self.assertTrue(server._PUSH_WORKER_WAKE_EVENT.is_set())

            # Duplicate dedupe_key must NOT call _wake_push_worker again.
            server._PUSH_WORKER_WAKE_EVENT.clear()
            self.assertFalse(server._enqueue_dm_push_event("m1", "u_a", "u_b", now_utc=datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)))
            self.assertEqual(wake_spy.call_count, 1)
            self.assertFalse(server._PUSH_WORKER_WAKE_EVENT.is_set())

        # Wake failure must not break enqueue.
        self._seed_dm("m2", "u_a", "u_b")
        with mock.patch.object(server, "_wake_push_worker", side_effect=RuntimeError("wake boom")):
            self.assertTrue(server._enqueue_dm_push_event("m2", "u_a", "u_b", now_utc=datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)))

    def test_06_adaptive_idle_backoff_and_wake_reset(self):
        seq = [server._compute_push_idle_wait_seconds(i) for i in range(7)]
        self.assertEqual(seq, [30.0, 60.0, 120.0, 300.0, 600.0, 600.0, 600.0])
        capped = [server._compute_push_idle_wait_seconds(i, max_idle_seconds=60) for i in range(5)]
        self.assertEqual(capped, [30.0, 60.0, 60.0, 60.0, 60.0])

        waits = []
        wake_ev = threading.Event()
        stop_ev = threading.Event()
        orig_wait = wake_ev.wait

        def fake_wait(timeout=None):
            waits.append(timeout)
            # Simulate wake event after step 2 (120s) to verify reset to 30s.
            if len(waits) == 3:
                return True
            if len(waits) >= 5:
                stop_ev.set()
            return False

        wake_ev.wait = fake_wait
        try:
            with mock.patch.object(
                server,
                "_run_push_worker_cycle",
                return_value={"status": "idle", "claimed_outbox": 0, "processed_deliveries": 0},
            ):
                server._push_worker_loop(
                    object(),
                    "mailto:support@kindid.in",
                    stop_event=stop_ev,
                    wake_event=wake_ev,
                    config={"max_idle_seconds": 600, "outbox_lease_seconds": 180, "delivery_lease_seconds": 60, "min_headroom_seconds": 35.0},
                )
        finally:
            wake_ev.wait = orig_wait
        self.assertEqual(waits, [30.0, 60.0, 120.0, 30.0, 60.0])

    def test_07_and_08_db_error_backoff_and_pool_exhaustion_recovery(self):
        self.assertEqual(
            [server._compute_push_db_error_backoff_seconds(i, rng_fn=lambda: 1.0) for i in range(5)],
            [15.0, 30.0, 60.0, 120.0, 120.0],
        )
        low_j = server._compute_push_db_error_backoff_seconds(0, rng_fn=lambda: 0.1)
        high_j = server._compute_push_db_error_backoff_seconds(0, rng_fn=lambda: 9.0)
        self.assertAlmostEqual(low_j, 15.0 * 0.85)
        self.assertAlmostEqual(high_j, 15.0 * 1.15)

        ob = self._setup_dm_event("m_rec", sub_ids=("s_rec",))
        stop_ev = threading.Event()
        wake_ev = threading.Event()
        stop_waits = []
        orig_stop_wait = stop_ev.wait

        def fake_stop_wait(timeout=None):
            stop_waits.append(timeout)
            wake_ev.set()  # Local wake must NOT bypass DB error backoff.
            return False

        stop_ev.wait = fake_stop_wait
        calls = {"n": 0}
        orig_claim = server._claim_push_outbox_batch

        def flaky_claim(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise server.PostgresPoolExhaustedError("max=5 secret_dsn=postgres://user:pass@host/db")
            if calls["n"] == 2:
                raise RuntimeError("database connection error secret=XYZ")
            return orig_claim(*args, **kwargs)

        def ok_transport(*_a):
            stop_ev.set()
            return {"status_code": 201, "retry_after": None, "error_code": None}

        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                with mock.patch.object(server, "_claim_push_outbox_batch", side_effect=flaky_claim):
                    with mock.patch.object(server, "_compute_push_db_error_backoff_seconds", side_effect=[15.0, 30.0]):
                        server._push_worker_loop(
                            object(),
                            "mailto:support@kindid.in",
                            stop_event=stop_ev,
                            wake_event=wake_ev,
                            transport_fn=ok_transport,
                            now_utc_fn=lambda: datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc),
                            max_iterations=5,
                        )
        finally:
            stop_ev.wait = orig_stop_wait

        self.assertEqual(stop_waits, [15.0, 30.0])
        self.assertEqual(self._fetch_outbox(ob["id"])[0]["status"], "sent")
        out = buf.getvalue()
        self.assertIn("error_category=pool_exhausted", out)
        self.assertIn("error_category=db_unavailable", out)
        self.assertNotIn("secret_dsn", out)
        self.assertNotIn("secret=XYZ", out)

    def test_09_one_outbox_one_delivery_claim_processing(self):
        ob1 = self._setup_dm_event("m1", sender="u_a", receiver="u_b", sub_ids=("s1", "s2", "s3"))
        self._seed_dm("m2", "u_a", "u_b")
        server._enqueue_dm_push_event("m2", "u_a", "u_b", now_utc=datetime(2027, 1, 1, 12, 0, 1, tzinfo=timezone.utc))

        ob_calls = []
        deliv_calls = []
        orig_ob = server._claim_push_outbox_batch
        orig_dlv = server._claim_push_delivery_batch

        def spy_ob(batch_limit=10, lease_seconds=90, now_utc=None):
            ob_calls.append((batch_limit, lease_seconds))
            return orig_ob(batch_limit=batch_limit, lease_seconds=lease_seconds, now_utc=now_utc)

        def spy_dlv(outbox_id=None, batch_limit=20, lease_seconds=60, now_utc=None):
            deliv_calls.append((outbox_id, batch_limit, lease_seconds))
            return orig_dlv(outbox_id=outbox_id, batch_limit=batch_limit, lease_seconds=lease_seconds, now_utc=now_utc)

        with mock.patch.object(server, "_claim_push_outbox_batch", side_effect=spy_ob):
            with mock.patch.object(server, "_claim_push_delivery_batch", side_effect=spy_dlv):
                res = server._run_push_worker_cycle(
                    object(),
                    "mailto:support@kindid.in",
                    transport_fn=lambda *a: {"status_code": 201, "retry_after": None, "error_code": None},
                    now_utc_fn=lambda: datetime(2027, 1, 1, 12, 0, 2, tzinfo=timezone.utc),
                )

        self.assertEqual(res["status"], "claimed")
        self.assertEqual(res["processed_deliveries"], 3)
        self.assertEqual(res["outbox_status"], "sent")
        self.assertEqual(ob_calls, [(1, 180)])
        # 3 claimed deliveries + 1 empty termination check, every call batch_limit=1, lease=60.
        self.assertEqual(len(deliv_calls), 4)
        for oid, blim, lsec in deliv_calls:
            self.assertEqual(oid, ob1["id"])
            self.assertEqual(blim, 1)
            self.assertEqual(lsec, 60)

        # Second outbox remains pending until next cycle.
        m2_ob = [r for r in self._fetch_outbox() if r["dedupe_key"] == "dm:m2"][0]
        self.assertEqual(m2_ob["status"], "pending")

    def test_10_slow_multidevice_lease_safety(self):
        clock = _FakeClock()
        ob = self._setup_dm_event("m_slow", sub_ids=("s1", "s2", "s3", "s4"), now_utc=clock.now_utc())
        sent_eps = []

        def clean_slow_transport(sub_info, *_a):
            sent_eps.append(sub_info["endpoint"])
            clock.advance(16)
            conn = server.get_db()
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT status, lease_expires_at FROM push_deliveries WHERE outbox_id = ? AND status = 'processing'",
                    (ob["id"],),
                )
                proc_rows = [dict(r) for r in cur.fetchall()]
            finally:
                conn.close()
            self.assertEqual(len(proc_rows), 1)
            self.assertGreater(proc_rows[0]["lease_expires_at"], server._push_utc_iso(clock.now_utc()))
            return {"status_code": 201, "retry_after": None, "error_code": None}

        res = server._run_push_worker_cycle(
            object(),
            "mailto:support@kindid.in",
            outbox_lease_seconds=180,
            delivery_lease_seconds=60,
            min_headroom_seconds=35.0,
            transport_fn=clean_slow_transport,
            now_utc_fn=clock.now_utc,
            monotonic_fn=clock.monotonic,
        )
        self.assertEqual(res["outbox_status"], "sent")
        self.assertEqual(res["processed_deliveries"], 4)
        self.assertEqual(len(sent_eps), 4)
        self.assertEqual(len(set(sent_eps)), 4)

    def test_11_insufficient_outbox_lease_headroom_pauses_cleanly(self):
        clock = _FakeClock()
        ob = self._setup_dm_event("m_hr", sub_ids=("s1", "s2"), now_utc=clock.now_utc())
        sends = []

        def slow_first(sub_info, *_a):
            sends.append(sub_info["endpoint"])
            # 80s outbox lease - 50s elapsed = 30s remaining < 35s headroom!
            clock.advance(50)
            return {"status_code": 201, "retry_after": None, "error_code": None}

        res1 = server._run_push_worker_cycle(
            object(),
            "mailto:support@kindid.in",
            outbox_lease_seconds=80,
            delivery_lease_seconds=60,
            min_headroom_seconds=35.0,
            transport_fn=slow_first,
            now_utc_fn=clock.now_utc,
            monotonic_fn=clock.monotonic,
        )
        self.assertEqual(res1["processed_deliveries"], 1)
        self.assertTrue(res1["headroom_paused"])
        self.assertEqual(res1["outbox_status"], "pending")
        self.assertEqual(self._fetch_outbox(ob["id"])[0]["status"], "pending")
        self.assertEqual([d["status"] for d in self._fetch_deliveries(ob["id"])], ["sent", "pending"])

        # Next cycle completes the remaining delivery cleanly.
        res2 = server._run_push_worker_cycle(
            object(),
            "mailto:support@kindid.in",
            outbox_lease_seconds=180,
            delivery_lease_seconds=60,
            min_headroom_seconds=35.0,
            transport_fn=lambda sub_info, *a: (sends.append(sub_info["endpoint"]), {"status_code": 201, "retry_after": None, "error_code": None})[1],
            now_utc_fn=clock.now_utc,
            monotonic_fn=clock.monotonic,
        )
        self.assertEqual(res2["processed_deliveries"], 1)
        self.assertEqual(res2["outbox_status"], "sent")
        self.assertEqual(len(set(sends)), 2)

    def test_12_and_13_stop_event_and_finalize_during_shutdown(self):
        ob = self._setup_dm_event("m_stop", sub_ids=("s1", "s2"))
        in_send = threading.Event()
        release_send = threading.Event()
        sent_eps = []

        def blocking_transport(sub_info, *_a):
            sent_eps.append(sub_info["endpoint"])
            in_send.set()
            release_send.wait(timeout=3.0)
            return {"status_code": 201, "retry_after": None, "error_code": None}

        self.assertTrue(
            server._start_push_worker(
                vapid_obj=object(),
                subject="mailto:support@kindid.in",
                config={"outbox_lease_seconds": 180, "delivery_lease_seconds": 60, "max_idle_seconds": 60, "min_headroom_seconds": 35.0, "shutdown_join_seconds": 5.0},
                transport_fn=blocking_transport,
                now_utc_fn=lambda: datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc),
            )
        )
        self.assertTrue(in_send.wait(timeout=3.0))

        join_result = {}

        def stopper():
            join_result["joined"] = server._stop_push_worker(timeout=4.0)

        t_stop = threading.Thread(target=stopper)
        t_stop.start()
        # Allow stop signal to be raised before releasing active send.
        threading.Event().wait(0.05)
        release_send.set()
        t_stop.join(timeout=5.0)

        self.assertTrue(join_result.get("joined"))
        self.assertEqual(len(sent_eps), 1)
        dlvs = self._fetch_deliveries(ob["id"])
        self.assertEqual(sorted(d["status"] for d in dlvs), ["pending", "sent"])
        self.assertEqual(self._fetch_outbox(ob["id"])[0]["status"], "pending")

    def test_14_quiet_hours_outbox_and_delivery_refund(self):
        clock = _FakeClock(start_dt=datetime(2027, 1, 1, 22, 30, 0, tzinfo=timezone.utc))
        ob = self._setup_dm_event("m_quiet", sub_ids=("s1",), now_utc=clock.now_utc(), quiet_start=22, quiet_end=8)
        # Enqueue already deferred to 08:00; force next_attempt_at to now to simulate repeated quiet-hour claims.
        conn = server.get_db()
        try:
            conn.execute("UPDATE push_delivery_outbox SET next_attempt_at = NULL WHERE id = ?", (ob["id"],))
            conn.commit()
        finally:
            conn.close()

        for _ in range(30):
            res = server._run_push_worker_cycle(
                object(),
                "mailto:support@kindid.in",
                transport_fn=lambda *a: self.fail("must not send in quiet hours"),
                now_utc_fn=clock.now_utc,
                monotonic_fn=clock.monotonic,
            )
            self.assertEqual(res["outbox_status"], "pending")
            self.assertTrue(res["refunded"])
            # Reset due time to re-exercise quiet-hours deferral 30 times (> 25 cap).
            conn = server.get_db()
            try:
                conn.execute("UPDATE push_delivery_outbox SET next_attempt_at = NULL WHERE id = ?", (ob["id"],))
                conn.execute("UPDATE push_deliveries SET next_attempt_at = NULL WHERE outbox_id = ?", (ob["id"],))
                conn.commit()
            finally:
                conn.close()

        ob_row = self._fetch_outbox(ob["id"])[0]
        dlv_row = self._fetch_deliveries(ob["id"])[0]
        self.assertEqual(ob_row["attempts"], 0)
        self.assertEqual(dlv_row["attempts"], 0)

        # Advance to 08:00 UTC -> quiet hours over -> delivers!
        clock.dt = datetime(2027, 1, 2, 8, 0, 1, tzinfo=timezone.utc)
        res_ok = server._run_push_worker_cycle(
            object(),
            "mailto:support@kindid.in",
            transport_fn=lambda *a: {"status_code": 201, "retry_after": None, "error_code": None},
            now_utc_fn=clock.now_utc,
            monotonic_fn=clock.monotonic,
        )
        self.assertEqual(res_ok["outbox_status"], "sent")
        self.assertFalse(res_ok["refunded"])

    def test_15_auth_breaker_prolonged_refund_recovery_and_24h_ttl(self):
        clock = _FakeClock(start_dt=datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc))
        ob = self._setup_dm_event("m_cb", sub_ids=("s1", "s2"), now_utc=clock.now_utc())
        for _ in range(server._PUSH_AUTH_BREAKER_THRESHOLD):
            server._push_auth_breaker_record_failure()
        self.assertTrue(server._push_auth_breaker_is_open())

        # Simulate 30 cycles over 7.5 hours (> 25 outbox claim cap) while breaker stays open.
        for _ in range(30):
            with mock.patch.object(server, "_push_auth_breaker_is_open", return_value=True):
                with mock.patch.object(server, "_push_auth_breaker_remaining_seconds", return_value=899.0):
                    res = server._run_push_worker_cycle(
                        object(),
                        "mailto:support@kindid.in",
                        transport_fn=lambda *a: self.fail("must not send while breaker open"),
                        now_utc_fn=clock.now_utc,
                        monotonic_fn=clock.monotonic,
                    )
            self.assertEqual(res["outbox_status"], "pending")
            self.assertTrue(res["refunded"])
            clock.advance(901)

        self.assertEqual(self._fetch_outbox(ob["id"])[0]["attempts"], 0)
        self.assertEqual([d["attempts"] for d in self._fetch_deliveries(ob["id"])], [0, 0])

        # Breaker closes before 24h -> delivers cleanly!
        server._push_auth_breaker_reset()
        res_ok = server._run_push_worker_cycle(
            object(),
            "mailto:support@kindid.in",
            transport_fn=lambda *a: {"status_code": 201, "retry_after": None, "error_code": None},
            now_utc_fn=clock.now_utc,
            monotonic_fn=clock.monotonic,
        )
        self.assertEqual(res_ok["outbox_status"], "sent")

        # 24h TTL terminates both all-pending ('expired') and sent+pending ('partial').
        clock2 = _FakeClock(start_dt=datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc))
        ob_exp = self._setup_dm_event("m_exp", sender="u_a", receiver="u_c", sub_ids=("s_c1",), now_utc=clock2.now_utc())
        ob_part = self._setup_dm_event("m_part", sender="u_a", receiver="u_d", sub_ids=("s_d1", "s_d2"), now_utc=clock2.now_utc())
        conn = server.get_db()
        try:
            conn.execute("UPDATE push_deliveries SET status='sent', sent_at=? WHERE outbox_id=? AND subscription_id='s_d1'", (server._push_utc_iso(clock2.now_utc()), ob_part["id"]))
            conn.commit()
        finally:
            conn.close()

        clock2.advance(server._PUSH_EVENT_MAX_AGE_SECONDS + 10)
        c1 = server._claim_push_outbox_batch(batch_limit=1, lease_seconds=180, now_utc=clock2.now_utc())[0]
        f1 = server._finalize_push_outbox_from_deliveries(c1["id"], c1["claim_token"], now_utc=clock2.now_utc(), refund_attempt=True)
        c2 = server._claim_push_outbox_batch(batch_limit=1, lease_seconds=180, now_utc=clock2.now_utc())[0]
        f2 = server._finalize_push_outbox_from_deliveries(c2["id"], c2["claim_token"], now_utc=clock2.now_utc(), refund_attempt=True)
        by_id = {c1["id"]: f1, c2["id"]: f2}
        # 24h TTL terminates both all-pending ('expired') and sent+pending ('sent' with expired pending skipped — Stage 3A aggregate contract).
        self.assertEqual(by_id[ob_exp["id"]]["status"], "expired")
        self.assertFalse(by_id[ob_exp["id"]]["refunded"])
        self.assertEqual(by_id[ob_part["id"]]["status"], "sent")
        self.assertFalse(by_id[ob_part["id"]]["refunded"])
        self.assertEqual([d["status"] for d in self._fetch_deliveries(ob_exp["id"])], ["skipped"])
        self.assertEqual(sorted(d["status"] for d in self._fetch_deliveries(ob_part["id"])), ["sent", "skipped"])

    def test_16_network_failure_and_mixed_never_refunded(self):
        clock = _FakeClock()
        ob = self._setup_dm_event("m_503", sub_ids=("s1",), now_utc=clock.now_utc())
        res = server._run_push_worker_cycle(
            object(),
            "mailto:support@kindid.in",
            transport_fn=lambda *a: {"status_code": 503, "retry_after": None, "error_code": "PUSH_HTTP_503"},
            now_utc_fn=clock.now_utc,
            monotonic_fn=clock.monotonic,
        )
        self.assertEqual(res["outbox_status"], "pending")
        self.assertFalse(res["refunded"])
        self.assertEqual(self._fetch_outbox(ob["id"])[0]["attempts"], 1)
        self.assertEqual(self._fetch_deliveries(ob["id"])[0]["attempts"], 1)

        # Direct call with refund_attempt=True MUST still refuse refund via DB guard.
        clock.advance(60)
        claimed = server._claim_push_outbox_batch(batch_limit=1, lease_seconds=180, now_utc=clock.now_utc())[0]
        fin = server._finalize_push_outbox_from_deliveries(claimed["id"], claimed["claim_token"], now_utc=clock.now_utc(), refund_attempt=True)
        self.assertFalse(fin["refunded"])
        self.assertEqual(self._fetch_outbox(ob["id"])[0]["attempts"], 2)

        # Mixed retry (503) + quiet-hour deferral on 2 devices MUST NOT refund outbox attempt.
        # Mark earlier m_503 outbox skipped so the next cycle claims ob_mix specifically.
        ob_mix = self._setup_dm_event("m_mix", sender="u_a", receiver="u_m", sub_ids=("sm1", "sm2"), now_utc=clock.now_utc())
        conn = server.get_db()
        try:
            conn.execute("UPDATE push_delivery_outbox SET status='skipped' WHERE id=?", (ob["id"],))
            conn.execute(
                "UPDATE push_deliveries SET last_error='QUIET_HOURS', next_attempt_at=? WHERE outbox_id=? AND subscription_id='sm2'",
                (server._push_utc_iso(clock.now_utc() + timedelta(hours=2)), ob_mix["id"]),
            )
            conn.commit()
        finally:
            conn.close()
        res_mix = server._run_push_worker_cycle(
            object(),
            "mailto:support@kindid.in",
            transport_fn=lambda *a: {"status_code": 503, "retry_after": None, "error_code": "PUSH_HTTP_503"},
            now_utc_fn=clock.now_utc,
            monotonic_fn=clock.monotonic,
        )
        self.assertFalse(res_mix["refunded"])
        self.assertEqual(self._fetch_outbox(ob_mix["id"])[0]["attempts"], 1)

    def test_17_and_18_sigterm_sigint_and_clean_cleanup(self):
        main_tid = threading.get_ident()
        for sig in (signal.SIGTERM, signal.SIGINT):
            stop_ev = threading.Event()
            wake_ev = threading.Event()
            called = threading.Event()
            caller_tid = {}

            def fake_shutdown():
                caller_tid["id"] = threading.get_ident()
                called.set()

            ctl = server._register_server_shutdown_signals(
                server=None, stop_event=stop_ev, wake_event=wake_ev, shutdown_fn=fake_shutdown
            )
            try:
                self.assertIsNotNone(ctl)
                os.kill(os.getpid(), sig)
                self.assertTrue(called.wait(timeout=2.0), f"{sig} did not invoke shutdown")
                self.assertTrue(stop_ev.is_set())
                self.assertTrue(wake_ev.is_set())
                self.assertNotEqual(caller_tid["id"], main_tid)
            finally:
                ctl["cleanup"]()

        # Normal exit cleanup must NOT trigger shutdown_fn.
        spurious = threading.Event()
        ctl2 = server._register_server_shutdown_signals(
            server=None, stop_event=threading.Event(), wake_event=threading.Event(), shutdown_fn=spurious.set
        )
        ctl2["cleanup"]()
        self.assertFalse(spurious.is_set())

        # SIGTERM during active DB claim halts cleanly without processing deliveries.
        ob_db = self._setup_dm_event("m_sigdb", sender="u_a", receiver="u_sigdb", sub_ids=("sdb1",))
        in_claim = threading.Event()
        rel_claim = threading.Event()
        orig_ob_claim = server._claim_push_outbox_batch
        sig_ctl = server._register_server_shutdown_signals(
            server=None,
            stop_event=server._PUSH_WORKER_STOP_EVENT,
            wake_event=server._PUSH_WORKER_WAKE_EVENT,
            shutdown_fn=lambda: None,
        )

        def blocking_claim(*a, **k):
            in_claim.set()
            rel_claim.wait(timeout=2.0)
            return orig_ob_claim(*a, **k)

        try:
            with mock.patch.object(server, "_claim_push_outbox_batch", side_effect=blocking_claim):
                self.assertTrue(
                    server._start_push_worker(
                        vapid_obj=object(),
                        subject="mailto:support@kindid.in",
                        transport_fn=lambda *a: self.fail("must not send after SIGTERM during claim"),
                        now_utc_fn=lambda: datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc),
                    )
                )
                self.assertTrue(in_claim.wait(timeout=2.0))
                os.kill(os.getpid(), signal.SIGTERM)
                self.assertTrue(server._PUSH_WORKER_STOP_EVENT.wait(timeout=2.0))
                rel_claim.set()
                self.assertTrue(server._stop_push_worker(timeout=3.0))
        finally:
            sig_ctl["cleanup"]()
        self.assertEqual(self._fetch_outbox(ob_db["id"])[0]["status"], "pending")
        self.assertEqual(self._fetch_deliveries(ob_db["id"])[0]["status"], "pending")

    def test_19_pool_cleanup_on_success_and_exception(self):
        with mock.patch.object(server, "_release_checked_out_pooled_connections") as rel_spy:
            server._run_push_worker_cycle(object(), "mailto:support@kindid.in")
            self.assertGreaterEqual(rel_spy.call_count, 1)

        with mock.patch.object(server, "_release_checked_out_pooled_connections") as rel_spy:
            with mock.patch.object(server, "_claim_push_outbox_batch", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    server._run_push_worker_cycle(object(), "mailto:support@kindid.in")
            self.assertGreaterEqual(rel_spy.call_count, 1)

    def test_20_sanitized_logging(self):
        buf = io.StringIO()
        secret_msg = "https://fcm.googleapis.com/ep999 key=PRIV999 token=TOK999 user=alice@example.com msg=hello_secret"
        stop_ev = threading.Event()
        stop_ev.wait = lambda timeout=None: stop_ev.set()
        with contextlib.redirect_stdout(buf):
            with mock.patch.object(server, "_claim_push_outbox_batch", side_effect=ValueError(secret_msg)):
                server._push_worker_loop(
                    object(),
                    "mailto:support@kindid.in",
                    stop_event=stop_ev,
                    wake_event=threading.Event(),
                )
        out = buf.getvalue()
        self.assertIn("event=cycle_error", out)
        self.assertIn("error_category=unexpected_error", out)
        for leak in ("ep999", "PRIV999", "TOK999", "alice@example.com", "hello_secret"):
            self.assertNotIn(leak, out)

    def test_21_crash_and_stale_lease_recovery(self):
        clock = _FakeClock()
        ob = self._setup_dm_event("m_crash", sub_ids=("s1", "s2"), now_utc=clock.now_utc())
        stale_iso = server._push_utc_iso(clock.now_utc() - timedelta(seconds=10))
        conn = server.get_db()
        try:
            conn.execute(
                "UPDATE push_delivery_outbox SET status='processing', claim_token='dead_tok', lease_expires_at=?, attempts=1 WHERE id=?",
                (stale_iso, ob["id"]),
            )
            conn.execute(
                "UPDATE push_deliveries SET status='sent', sent_at=? WHERE outbox_id=? AND subscription_id='s1'",
                (stale_iso, ob["id"]),
            )
            conn.execute(
                "UPDATE push_deliveries SET status='processing', claim_token='dead_dtok', lease_expires_at=?, attempts=1 WHERE outbox_id=? AND subscription_id='s2'",
                (stale_iso, ob["id"]),
            )
            conn.commit()
        finally:
            conn.close()

        sent_eps = []
        res = server._run_push_worker_cycle(
            object(),
            "mailto:support@kindid.in",
            transport_fn=lambda sub_info, *a: (sent_eps.append(sub_info["endpoint"]), {"status_code": 201, "retry_after": None, "error_code": None})[1],
            now_utc_fn=clock.now_utc,
            monotonic_fn=clock.monotonic,
        )
        self.assertEqual(res["outbox_status"], "sent")
        # Already-sent s1 must NOT be re-sent; only stale s2 recovers and sends.
        self.assertEqual(sent_eps, [f"{FAKE_ENDPOINT_PREFIX}s2"])
        # Dead claim token must not overwrite finalized outbox.
        self.assertFalse(server._finalize_push_outbox_claim(ob["id"], "dead_tok", "failed", now_utc=clock.now_utc()))
        self.assertEqual(self._fetch_outbox(ob["id"])[0]["status"], "sent")

    def test_22_config_cross_validation_and_delivery_lease_clamp(self):
        with mock.patch.dict(
            os.environ,
            {
                "PUSH_WORKER_OUTBOX_LEASE_SECONDS": "60",
                "PUSH_WORKER_DELIVERY_LEASE_SECONDS": "300",
                "PUSH_WORKER_MAX_IDLE_SECONDS": "3600",
                "PUSH_WORKER_SHUTDOWN_JOIN_SECONDS": "5",
            },
            clear=False,
        ):
            cfg = server._get_push_worker_config()
        self.assertEqual(cfg["delivery_lease_seconds"], 300)
        self.assertGreaterEqual(cfg["outbox_lease_seconds"], cfg["delivery_lease_seconds"] + int(cfg["min_headroom_seconds"]))
        self.assertEqual(cfg["max_idle_seconds"], 600)
        self.assertGreaterEqual(cfg["shutdown_join_seconds"], 18.0)

        # Delivery lease must be clamped to remaining outbox lease when remaining_mono < delivery_lease.
        clock = _FakeClock()
        self._setup_dm_event("m_clamp", sender="u_a", receiver="u_clamp", sub_ids=("sc1", "sc2"), now_utc=clock.now_utc())
        seen_leases = []
        orig_claim = server._claim_push_delivery_batch

        def spy_claim(outbox_id=None, batch_limit=20, lease_seconds=60, now_utc=None):
            seen_leases.append(lease_seconds)
            return orig_claim(outbox_id=outbox_id, batch_limit=batch_limit, lease_seconds=lease_seconds, now_utc=now_utc)

        def advance_after_first(_sub, *_a):
            # 80s outbox lease - 44s elapsed = 36s remaining (>= 35s headroom, < 60s delivery lease).
            clock.advance(44)
            return {"status_code": 201, "retry_after": None, "error_code": None}

        with mock.patch.object(server, "_claim_push_delivery_batch", side_effect=spy_claim):
            res = server._run_push_worker_cycle(
                object(),
                "mailto:support@kindid.in",
                outbox_lease_seconds=80,
                delivery_lease_seconds=60,
                min_headroom_seconds=35.0,
                transport_fn=advance_after_first,
                now_utc_fn=clock.now_utc,
                monotonic_fn=clock.monotonic,
            )
        self.assertEqual(seen_leases[0], 60)
        self.assertEqual(seen_leases[1], 36)
        self.assertTrue(res["headroom_paused"])

    def test_23_startup_abort_on_early_shutdown_signal(self):
        server._PUSH_WORKER_STOP_EVENT.set()
        started = server._start_push_worker(
            vapid_obj=object(),
            subject="mailto:support@kindid.in",
            abort_if_stopped=True,
        )
        self.assertFalse(started)
        self.assertTrue(server._PUSH_WORKER_STOP_EVENT.is_set())
        self.assertIsNone(server._PUSH_WORKER_THREAD)

        server._PUSH_WORKER_STOP_EVENT.clear()
        started2 = server._start_push_worker(
            vapid_obj=object(),
            subject="mailto:support@kindid.in",
            abort_if_stopped=True,
            shutdown_requested_fn=lambda: True,
        )
        self.assertFalse(started2)
        self.assertIsNone(server._PUSH_WORKER_THREAD)

    def test_24_expired_outbox_live_vs_stale_processing_and_malformed_created_at(self):
        clock = _FakeClock()
        ob_live = self._setup_dm_event("m_elive", sender="u_a", receiver="u_elive", sub_ids=("sel1",), now_utc=clock.now_utc())
        ob_stale = self._setup_dm_event("m_estale", sender="u_a", receiver="u_estale", sub_ids=("ses1",), now_utc=clock.now_utc())
        ob_bad = self._setup_dm_event("m_ebad", sender="u_a", receiver="u_ebad", sub_ids=("seb1",), now_utc=clock.now_utc())

        future_lease = server._push_utc_iso(clock.now_utc() + timedelta(seconds=server._PUSH_EVENT_MAX_AGE_SECONDS + 120))
        past_lease = server._push_utc_iso(clock.now_utc() + timedelta(seconds=60))
        conn = server.get_db()
        try:
            conn.execute("UPDATE push_deliveries SET status='processing', claim_token='live_t', lease_expires_at=?, attempts=1 WHERE outbox_id=?", (future_lease, ob_live["id"]))
            conn.execute("UPDATE push_deliveries SET status='processing', claim_token='stale_t', lease_expires_at=?, attempts=1 WHERE outbox_id=?", (past_lease, ob_stale["id"]))
            conn.execute("UPDATE push_delivery_outbox SET created_at='not-a-timestamp' WHERE id=?", (ob_bad["id"],))
            conn.commit()
        finally:
            conn.close()

        clock.advance(server._PUSH_EVENT_MAX_AGE_SECONDS + 10)
        # Claim each outbox row directly to avoid ordering ambiguity.
        claimed = {r["id"]: r for r in server._claim_push_outbox_batch(batch_limit=10, lease_seconds=180, now_utc=clock.now_utc())}
        f_live = server._finalize_push_outbox_from_deliveries(ob_live["id"], claimed[ob_live["id"]]["claim_token"], now_utc=clock.now_utc(), refund_attempt=True)
        f_stale = server._finalize_push_outbox_from_deliveries(ob_stale["id"], claimed[ob_stale["id"]]["claim_token"], now_utc=clock.now_utc(), refund_attempt=True)
        f_bad = server._finalize_push_outbox_from_deliveries(ob_bad["id"], claimed[ob_bad["id"]]["claim_token"], now_utc=clock.now_utc(), refund_attempt=True)

        # Live processing delivery must NOT be orphaned under an expired outbox.
        self.assertEqual(f_live["status"], "pending")
        self.assertFalse(f_live["refunded"])
        self.assertEqual(self._fetch_deliveries(ob_live["id"])[0]["status"], "processing")
        # Stale expired processing delivery transitions to skipped and outbox expires.
        self.assertEqual(f_stale["status"], "expired")
        self.assertFalse(f_stale["refunded"])
        self.assertEqual(self._fetch_deliveries(ob_stale["id"])[0]["status"], "skipped")
        # Malformed created_at fails closed to expired with no refund.
        self.assertEqual(f_bad["status"], "expired")
        self.assertFalse(f_bad["refunded"])

    def test_25_quiet_enqueue_no_wake_and_db_refund_guards(self):
        # Quiet-hours enqueue defers immediately and must NOT trigger an unnecessary immediate wake.
        self._seed_user_and_session("u_qs", quiet_start=22, quiet_end=8)
        sid_qr = self._seed_user_and_session("u_qr", quiet_start=22, quiet_end=8)
        self._seed_subscription("sqr1", "u_qr", sid_qr)
        self._seed_dm("m_qw", "u_qs", "u_qr")
        server._PUSH_WORKER_WAKE_EVENT.clear()
        with mock.patch.object(server, "_wake_push_worker", wraps=server._wake_push_worker) as wake_spy:
            self.assertTrue(server._enqueue_dm_push_event("m_qw", "u_qs", "u_qr", now_utc=datetime(2027, 1, 1, 23, 0, tzinfo=timezone.utc)))
            self.assertEqual(wake_spy.call_count, 0)
            self.assertFalse(server._PUSH_WORKER_WAKE_EVENT.is_set())

        # DB refund guard refuses processing row, NULL next_attempt_at, and <1s future next_attempt_at.
        clock = _FakeClock()
        ob = self._setup_dm_event("m_guard", sender="u_a", receiver="u_grd", sub_ids=("sg1", "sg2"), now_utc=clock.now_utc())
        conn = server.get_db()
        try:
            conn.execute("UPDATE push_deliveries SET status='processing', last_error='QUIET_HOURS', next_attempt_at=? WHERE outbox_id=? AND subscription_id='sg1'", (server._push_utc_iso(clock.now_utc() + timedelta(hours=1)), ob["id"]))
            conn.execute("UPDATE push_deliveries SET status='pending', last_error='QUIET_HOURS', next_attempt_at=? WHERE outbox_id=? AND subscription_id='sg2'", (server._push_utc_iso(clock.now_utc() + timedelta(hours=1)), ob["id"]))
            conn.commit()
        finally:
            conn.close()
        c1 = server._claim_push_outbox_batch(batch_limit=1, lease_seconds=180, now_utc=clock.now_utc())[0]
        self.assertFalse(server._finalize_push_outbox_from_deliveries(c1["id"], c1["claim_token"], now_utc=clock.now_utc(), refund_attempt=True)["refunded"])

        conn = server.get_db()
        try:
            conn.execute("UPDATE push_delivery_outbox SET next_attempt_at=NULL WHERE id=?", (ob["id"],))
            conn.execute("UPDATE push_deliveries SET status='pending', last_error='QUIET_HOURS', next_attempt_at=NULL WHERE outbox_id=?", (ob["id"],))
            conn.commit()
        finally:
            conn.close()
        c2 = server._claim_push_outbox_batch(batch_limit=1, lease_seconds=180, now_utc=clock.now_utc())[0]
        self.assertFalse(server._finalize_push_outbox_from_deliveries(c2["id"], c2["claim_token"], now_utc=clock.now_utc(), refund_attempt=True)["refunded"])

        soon_iso = server._push_utc_iso(clock.now_utc() + timedelta(milliseconds=500))
        conn = server.get_db()
        try:
            conn.execute("UPDATE push_delivery_outbox SET next_attempt_at=NULL WHERE id=?", (ob["id"],))
            conn.execute("UPDATE push_deliveries SET status='pending', last_error='QUIET_HOURS', next_attempt_at=? WHERE outbox_id=?", (soon_iso, ob["id"]))
            conn.commit()
        finally:
            conn.close()
        c3 = server._claim_push_outbox_batch(batch_limit=1, lease_seconds=180, now_utc=clock.now_utc())[0]
        self.assertFalse(server._finalize_push_outbox_from_deliveries(c3["id"], c3["claim_token"], now_utc=clock.now_utc(), refund_attempt=True)["refunded"])

    def test_26_self_pipe_overlapping_signals_and_concurrent_start(self):
        stop_ev = threading.Event()
        wake_ev = threading.Event()
        calls = []
        done = threading.Event()

        def fake_shutdown():
            calls.append(1)
            done.set()

        ctl = server._register_server_shutdown_signals(
            server=None, stop_event=stop_ev, wake_event=wake_ev, shutdown_fn=fake_shutdown
        )
        try:
            ctl["trigger"](signal.SIGTERM, None)
            ctl["trigger"](signal.SIGINT, None)
            self.assertTrue(done.wait(timeout=2.0))
            self.assertTrue(ctl["is_requested"]())
            self.assertEqual(len(calls), 1)
        finally:
            ctl["cleanup"]()

        # Concurrent _start_push_worker race: exactly one thread starts.
        barrier = threading.Barrier(2)
        results = []
        res_lock = threading.Lock()
        with mock.patch.object(
            server,
            "_run_push_worker_cycle",
            return_value={"status": "idle", "claimed_outbox": 0, "processed_deliveries": 0},
        ):
            def starter():
                barrier.wait(timeout=2.0)
                ok = server._start_push_worker(vapid_obj=object(), subject="mailto:support@kindid.in")
                with res_lock:
                    results.append(ok)

            t1 = threading.Thread(target=starter)
            t2 = threading.Thread(target=starter)
            t1.start()
            t2.start()
            t1.join(timeout=3.0)
            t2.join(timeout=3.0)
            self.assertEqual(sorted(results), [False, True])
            self.assertTrue(server._stop_push_worker(timeout=3.0))


if __name__ == "__main__":
    unittest.main()
