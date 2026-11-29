# Kindid — Vivo / Android device testing (local only)

Development utility. Nothing here is loaded by the app; no application file is
modified. No public tunnel, no deployment, no production credentials.

## Prerequisites

1. `adb` (android-platform-tools) on the host — `adb version`.
2. On the phone: Developer options → USB debugging, then authorize this host.
3. Python 3.9+ (only stdlib) and, for live engine probes,
   `python3 -m pip install --user websocket-client` (already present here).
4. A **local** Kindid server. The harness never starts it. Two options:
   - Camera-only (no backend, loopback only, no LAN exposure):
     `python3 -m http.server 3002 --bind 127.0.0.1`
   - Full flow with local API and throwaway SQLite data:
     `ENVIRONMENT=development PORT=8080 python3 server.py`
     (never set `DATABASE_URL`/`SESSION_SECRET` from production)
5. USB port-forward so the phone uses **its own** localhost (a secure context —
   `getUserMedia` requires HTTPS or a trustworthy origin):
   `adb reverse tcp:8080 tcp:8080` (the harness does this for you in a live run)

## Running

```bash
python3 tools/device_test_runner.py --self-test        # unit checks, no device
python3 tools/device_test_runner.py --check            # prerequisites + device info
python3 tools/device_test_runner.py --dry-run --port 8080
python3 tools/device_test_runner.py --port 8080 --cycles 3
```

Exit codes: `0` ok · `1` automated failure · `2` prerequisites/blocked ·
`3` device disconnected · `4` bad usage.

Every run writes `tools/device-reports/run-<timestamp>/`:
`report.md`, `report.json`, `screens/*.png`, `logcat-*.txt` (credential-redacted).

## Coverage matrix

| # | Scenario | Coverage |
|---|---|---|
| 1 | First camera permission grant | **MANUAL REQUIRED** (dialog) |
| 2 | Permission denied | **MANUAL REQUIRED** (verify TRY AGAIN card) |
| 3 | Grant after earlier denial | MANUAL (site settings) + automated probe of resulting state |
| 4 | Background → foreground | **AUTOMATED** (HOME + relaunch + CDP probe) |
| 5 | Other camera app / handover | **MANUAL REQUIRED** |
| 6 | Repeated bg/fg cycles | **AUTOMATED** (`--cycles N`) |
| 7 | Track ends unexpectedly | MANUAL trigger (revoke in system) + probe |
| 8 | Mute then recover | MANUAL trigger + probe |
| 9 | Recovery failure → TRY AGAIN | MANUAL trigger; probe confirms `ERROR` + card |
| 10 | Close during recovery | MANUAL (timing) |
| 11 | Reopen after failure | MANUAL + probe |
| 12 | Capture after recovery | MANUAL (needs backend to save) |
| 13 | Front/rear switching | **MANUAL REQUIRED** |
| 14 | Screen lock/unlock | **AUTOMATED attempt** (KEYCODE_POWER); secure PIN → manual confirm |

Automated means: adb actions executed and engine state read via Chrome DevTools
Protocol. It does not mean the camera produced correct imagery.

## What the probe reports

`state`, `_autoRecoveryCount`/`maxAutoRecoveries`, `_lastError.code`,
`document.visibilityState`, whether the TRY AGAIN card is visible, whether a
stream is retained.

Verdicts: `READY`/`ERROR` = PASS (a surfaced, recoverable state); stuck in
`INITIALIZING`/`REQUESTING_PERMISSION` = FAIL; no engine = MANUAL.

## Manual log capture

Device console: `chrome://inspect/#devices` → *inspect* the `localhost` page →
Console. Camera diagnostics are tagged `[CameraEngine]`; state changes are
`[KandidCameraEngine] State -> …`. `_diag` never logs device ids, labels or media.

## Safety rules

- Loopback URLs only; the harness refuses anything else.
- No uploads, no tunnels, no staging/production URLs, no screenshots leaving the machine.
- logcat is redacted (`Authorization`, `Cookie`, `token=`, `session=`, `otp=`, `Bearer`).
- Local SQLite data is disposable test data, never production.
