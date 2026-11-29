#!/usr/bin/env python3
"""
Kindid — ADB-assisted camera device test runner (DEVELOPMENT UTILITY ONLY).

This file is NOT part of the application runtime: nothing in index.html,
app_core.js or server.py loads it, and it changes no application code. It drives
an already-running local Kindid instance on a USB-connected Android device.

What it actually does
---------------------
  * checks adb + device authorization (and refuses to pretend otherwise)
  * sets up and verifies `adb reverse tcp:<port> tcp:<port>`
  * opens http://localhost:<port> in Chrome on the device
  * drives lifecycle *mechanics*: HOME / foreground, repeated cycles, screen
    lock/unlock attempts
  * probes the live camera engine through Chrome DevTools Protocol
    (adb forward -> localabstract:chrome_devtools_remote -> Runtime.evaluate)
  * captures device screenshots (`adb exec-out screencap -p`)
  * captures a redacted logcat window, with timestamps
  * writes a local report (report.md / report.json / screenshots / logcat)
  * aborts safely if the device disappears

What it deliberately does NOT do
--------------------------------
  * it never starts the application server (start it yourself; see README)
  * it never accepts a non-loopback URL
  * it never logs cookies, tokens, photos or personal data (redaction applied)
  * it never uploads anything, opens a tunnel, or touches production
  * it does not and cannot verify camera visuals, permission dialogs, lens
    handover, preview quality or uploads — those stay MANUAL REQUIRED

Usage
-----
  python3 tools/device_test_runner.py --self-test
  python3 tools/device_test_runner.py --check
  python3 tools/device_test_runner.py --dry-run --port 8080
  python3 tools/device_test_runner.py --port 8080 --cycles 3 --screens

Exit codes: 0 ok · 2 prerequisites/blocked · 3 device lost · 4 bad usage
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request

DEFAULT_PORT = 8080
DEVTOOLS_LOCAL_PORT = 9222
DEFAULT_CYCLES = 2
PROBE_TIMEOUT = 8.0

# ---------------------------------------------------------------------------
# small helpers (pure functions are covered by --self-test)
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def run(cmd, timeout=25, dry_run=False):
    """Run a command, returning (rc, combined output). Never raises."""
    printable = " ".join(cmd)
    if dry_run:
        return (0, f"[dry-run] {printable}")
    try:
        p = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            text=True,
            errors="replace",
        )
        return (p.returncode, p.stdout or "")
    except FileNotFoundError:
        return (127, f"command not found: {cmd[0]}")
    except subprocess.TimeoutExpired:
        return (124, f"timeout after {timeout}s: {printable}")
    except Exception as exc:  # pragma: no cover - defensive
        return (1, f"{type(exc).__name__}: {exc}")


def is_loopback_url(url: str) -> bool:
    """Only loopback is allowed: it is a secure context and never LAN-exposed."""
    return bool(re.match(r"^http://(localhost|127\.0\.0\.1)(:\d{1,5})?(/|$)", url or ""))


def parse_adb_devices(text: str):
    """Parse `adb devices -l` output into dicts."""
    out = []
    for line in (text or "").splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        meta = {}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                meta[k] = v
        out.append(
            {
                "serial": serial,
                "state": state,
                "model": meta.get("model", ""),
                "product": meta.get("product", ""),
                "device": meta.get("device", ""),
                "transport": meta.get("transport_id", ""),
            }
        )
    return out


def pick_authorized(devices):
    for d in devices:
        if d.get("state") == "device":
            return d
    return None


REDACTIONS = [
    # bearer first: otherwise the Authorization rule can consume only the scheme
    (re.compile(r"(?i)(bearer\s+)(\S+)"), r"\1<redacted>"),
    (re.compile(r"(?i)(authorization\s*:\s*).+$", re.M), r"\1<redacted>"),
    (re.compile(r"(?i)(cookie\s*:\s*).+$", re.M), r"\1<redacted>"),
    (re.compile(r"(?i)((?:session|token|secret|password|otp)[\"']?\s*[=:]\s*)([^\s;,&\"']+)"), r"\1<redacted>"),
]


def redact(text: str) -> str:
    """Strip credentials before anything is written to disk."""
    out = text or ""
    for pattern, repl in REDACTIONS:
        out = pattern.sub(repl, out)
    return out


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-") or "step"


def classify_engine(state, auto_count, error_code):
    """Turn a probe into an automated verdict for lifecycle steps."""
    if not state:
        return ("MANUAL", "engine state unavailable")
    if state == "INITIALIZING" or state == "REQUESTING_PERMISSION":
        return ("FAIL", f"stuck in {state}")
    if state == "READY":
        return ("PASS", f"READY (auto-recoveries={auto_count})")
    if state == "ERROR":
        return ("PASS", f"ERROR/{error_code or 'unknown'} surfaced to the user")
    return ("INFO", f"state={state}")


# ---------------------------------------------------------------------------
# adb layer
# ---------------------------------------------------------------------------


class NoDevice(Exception):
    pass


class Runner:
    def __init__(self, args):
        self.args = args
        self.adb = args.adb or shutil.which("adb") or ""
        self.serial = None
        self.report_dir = None
        self.report = {
            "started": now_iso(),
            "finished": None,
            "mode": "dry-run" if args.dry_run else "live",
            "device": {},
            "url": args.url,
            "port": args.port,
            "steps": [],
            "artifacts": [],
        }
        self._probe = None

    # -- basics ------------------------------------------------------------
    def adb_cmd(self, *parts):
        base = [self.adb]
        if self.serial:
            base += ["-s", self.serial]
        return base + list(parts)

    def adb_run(self, *parts, timeout=25):
        rc, out = run(self.adb_cmd(*parts), timeout=timeout, dry_run=self.args.dry_run)
        return rc, out

    def require_device(self):
        if not self.adb and not self.args.dry_run:
            raise NoDevice("adb is not installed (install android-platform-tools)")
        rc, out = run([self.adb or "adb", "devices", "-l"], dry_run=self.args.dry_run)
        devices = parse_adb_devices(out)
        authorized = pick_authorized(devices)
        if not authorized:
            hint = "no device" if not devices else "device present but not authorized"
            raise NoDevice(f"{hint}: {out.strip() or 'adb returned no devices'}")
        self.serial = authorized["serial"]
        self.report["device"] = {
            "serial": redact(self.serial),
            "model": authorized.get("model"),
            "product": authorized.get("product"),
            "device": authorized.get("device"),
        }
        self.collect_device_info()
        return authorized

    def prop(self, name):
        rc, out = self.adb_run("shell", "getprop", name)
        return (out or "").strip() if rc == 0 else ""

    def collect_device_info(self):
        info = self.report["device"]
        info["android_release"] = self.prop("ro.build.version.release")
        info["sdk"] = self.prop("ro.build.version.sdk")
        info["fingerprint"] = self.prop("ro.build.fingerprint")
        rc, out = self.adb_run("shell", "dumpsys", "package", "com.android.chrome")
        m = re.search(r"versionName=([\w.\-]+)", out or "")
        info["chrome_version"] = m.group(1) if m else "unknown"

    def alive(self):
        if self.args.dry_run:
            return True
        rc, out = run([self.adb, "get-state"], dry_run=False)
        return rc == 0 and "device" in (out or "")

    # -- artifacts ---------------------------------------------------------
    def make_report_dir(self):
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        root = os.path.join(self.args.report_root, f"run-{stamp}")
        os.makedirs(os.path.join(root, "screens"), exist_ok=True)
        self.report_dir = root
        self.report["report_dir"] = root
        return root

    def screencap(self, label):
        path = os.path.join(self.report_dir, "screens", f"{slug(label)}.png")
        if self.args.dry_run:
            open(path, "wb").close()
            self.report["artifacts"].append({"type": "screenshot", "path": path, "dry_run": True})
            return path
        # exec-out is binary: stream straight to the file so bytes stay intact
        cmd = [self.adb, "-s", self.serial, "exec-out", "screencap", "-p"]
        try:
            with open(path, "wb") as fh:
                p = subprocess.run(cmd, stdout=fh, stderr=subprocess.PIPE, timeout=30)
            ok = p.returncode == 0 and os.path.getsize(path) > 0
        except Exception:
            ok = False
        self.report["artifacts"].append({"type": "screenshot", "path": path, "ok": ok})
        return path if ok else None

    def logcat(self, label="window"):
        if self.args.dry_run:
            text = "[dry-run] logcat not captured"
        else:
            rc, text = self.adb_run("logcat", "-d", "-t", "500", "-v", "threadtime", timeout=40)
            if rc != 0:
                text = f"logcat unavailable (rc={rc})"
        path = os.path.join(self.report_dir, f"logcat-{slug(label)}.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(redact(text))
        self.report["artifacts"].append({"type": "logcat", "path": path})
        return path

    # -- devtools probe ----------------------------------------------------
    def probe(self):
        """Read the live engine state over CDP. Returns a dict; degrades safely."""
        expr = (
            "(function(){var e=window.KandidCameraEngine;if(!e)return null;"
            "var o=document.getElementById('cameraErrorOverlay');"
            "return {state:e.state,autoRecoveries:e._autoRecoveryCount,"
            "maxAutoRecoveries:e.maxAutoRecoveries,"
            "errorCode:(e._lastError&&e._lastError.code)||null,"
            "visibility:document.visibilityState,"
            "overlay:!!o&&o.style.display==='flex',"
            "mainStream:!!e.mainStream};})()"
        )
        if self.args.dry_run:
            return {"state": "READY", "autoRecoveries": 0, "maxAutoRecoveries": 2,
                    "errorCode": None, "visibility": "visible", "overlay": False,
                    "mainStream": True, "dry_run": True}
        try:
            return self._cdp_evaluate(expr)
        except Exception as exc:
            return {"probe_error": f"{type(exc).__name__}: {exc}"}

    def _cdp_evaluate(self, expression):
        try:
            import websocket  # websocket-client
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("websocket-client not installed (pip install --user websocket-client)") from exc

        rc, _ = self.adb_run("forward", f"tcp:{DEVTOOLS_LOCAL_PORT}", "localabstract:chrome_devtools_remote")
        if rc != 0:
            raise RuntimeError("adb forward for DevTools failed (is Chrome running?)")
        with urllib.request.urlopen(f"http://127.0.0.1:{DEVTOOLS_LOCAL_PORT}/json", timeout=PROBE_TIMEOUT) as resp:
            targets = json.loads(resp.read().decode("utf-8", "replace"))
        page = None
        for t in targets:
            if t.get("type") == "page" and "localhost" in (t.get("url") or ""):
                page = t
                break
        if not page:
            raise RuntimeError("no localhost page target found in Chrome")
        ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=PROBE_TIMEOUT)
        try:
            ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                "params": {"expression": expression, "returnByValue": True}}))
            deadline = time.time() + PROBE_TIMEOUT
            while time.time() < deadline:
                msg = json.loads(ws.recv())
                if msg.get("id") == 1:
                    res = msg.get("result", {}).get("result", {})
                    return res.get("value")
            raise RuntimeError("CDP evaluate timed out")
        finally:
            try:
                ws.close()
            except Exception:
                pass

    # -- device actions ----------------------------------------------------
    def open_url(self):
        rc, out = self.adb_run(
            "shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", self.args.url,
            "com.android.chrome",
        )
        return rc == 0, out

    def to_home(self):
        self.adb_run("shell", "input", "keyevent", "KEYCODE_HOME")
        time.sleep(self.args.wait)

    def foreground(self):
        if self.args.dry_run:
            return True
        rc, out = self.adb_run(
            "shell", "monkey", "-p", "com.android.chrome", "-c",
            "android.intent.category.LAUNCHER", "1",
        )
        if rc != 0:
            self.open_url()
        time.sleep(self.args.wait)
        return True

    def lock(self):
        self.adb_run("shell", "input", "keyevent", "KEYCODE_POWER")
        time.sleep(self.args.wait)

    def unlock(self):
        self.adb_run("shell", "input", "keyevent", "KEYCODE_WAKEUP")
        self.adb_run("shell", "input", "keyevent", "82")  # MENU unlocks only without a secure PIN
        time.sleep(self.args.wait)

    # -- reporting ---------------------------------------------------------
    def step(self, name, status, detail="", probe=None, manual=False):
        entry = {
            "step": name,
            "status": "MANUAL REQUIRED" if manual else status,
            "detail": detail,
            "at": now_iso(),
        }
        if probe is not None:
            entry["probe"] = probe
        self.report["steps"].append(entry)
        print(f"  [{entry['status']:>15}] {name}" + (f" — {detail}" if detail else ""))
        return entry

    def write_report(self):
        self.report["finished"] = now_iso()
        if not self.report_dir:
            return
        with open(os.path.join(self.report_dir, "report.json"), "w", encoding="utf-8") as fh:
            json.dump(self.report, fh, indent=2, sort_keys=True)
        lines = [
            "# Kindid — device test run",
            "",
            f"- Started: {self.report['started']}",
            f"- Finished: {self.report['finished']}",
            f"- Mode: {self.report['mode']}",
            f"- URL: {self.report['url']} (port {self.report['port']})",
            "",
            "## Device",
            "",
        ]
        for k, v in self.report["device"].items():
            lines.append(f"- {k}: {v or 'unknown'}")
        lines += ["", "## Steps", "", "| Step | Status | Detail |", "|---|---|---|"]
        for s in self.report["steps"]:
            lines.append(f"| {s['step']} | {s['status']} | {(s.get('detail') or '').replace('|', '/')} |")
        lines += ["", "## Artifacts", ""]
        for a in self.report["artifacts"]:
            lines.append(f"- {a['type']}: {os.path.relpath(a['path'], self.report_dir)}")
        lines += [
            "",
            "## Manual checkpoints (never auto-verified)",
            "",
            "- First-time camera permission grant / deny",
            "- Opening another camera app (ownership handover)",
            "- Physical front/rear lens switching",
            "- Actual preview quality (dim/blank frames)",
            "- Capture quality and successful upload",
            "",
        ]
        with open(os.path.join(self.report_dir, "report.md"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
        print(f"\nReport: {self.report_dir}")


# ---------------------------------------------------------------------------
# flows
# ---------------------------------------------------------------------------


def cmd_check(r: Runner):
    if not r.adb:
        print("PREREQUISITES NOT MET")
        print("  - adb: not installed")
        print("  - device: unknown (needs adb)")
        print("\nInstall android-platform-tools, enable USB debugging, authorize this host,")
        print("then re-run: python3 tools/device_test_runner.py --check")
        return 2
    rc, out = run([r.adb, "devices", "-l"])
    print(out.strip() or "(adb returned nothing)")
    devices = parse_adb_devices(out)
    if not pick_authorized(devices):
        print("NO AUTHORIZED DEVICE — execution must not proceed.")
        return 2
    r.require_device()
    print("\nDevice info:")
    for k, v in r.report["device"].items():
        print(f"  {k}: {v}")
    return 0


def cmd_dry_run(r: Runner):
    r.make_report_dir()
    print("DRY RUN — no adb commands are executed, no device results are produced.\n")
    r.step("adb devices -l", "INFO", "would run: adb devices -l")
    r.step("adb reverse", "INFO", f"would run: adb reverse tcp:{r.args.port} tcp:{r.args.port}")
    r.step("open URL", "INFO", f"would run: am start -a VIEW -d {r.args.url} com.android.chrome")
    pr = r.probe()
    r.step("engine probe", "INFO", "simulated probe (not a device result)", probe=pr)
    r.screencap("dry-run-baseline")
    r.logcat("dry-run")
    r.write_report()
    print("\nNo device results were produced. A live run requires a connected, authorized device.")
    return 0


def cmd_live(r: Runner):
    r.make_report_dir()
    r.require_device()
    if not is_loopback_url(r.args.url):
        r.step("url guard", "FAIL", "URL must be http://localhost or http://127.0.0.1")
        r.write_report()
        return 4

    print(f"Device: {r.report['device'].get('model')} / Android {r.report['device'].get('android_release')}"
          f" / Chrome {r.report['device'].get('chrome_version')}")

    rc, out = r.adb_run("reverse", f"tcp:{r.args.port}", f"tcp:{r.args.port}")
    rc2, listing = r.adb_run("reverse", "--list")
    verified = f"tcp:{r.args.port}" in (listing or "")
    r.step("adb reverse", "PASS" if rc == 0 and verified else "FAIL",
           f"{out.strip()} | list: {listing.strip()}")
    if rc != 0 or not verified:
        r.write_report()
        return 2

    ok, out = r.open_url()
    time.sleep(r.args.wait)
    r.step("open local URL in Chrome", "PASS" if ok else "FAIL", out.strip()[:200])
    r.screencap("01-opened")
    r.logcat("baseline")

    baseline = r.probe()
    status, detail = classify_engine(baseline.get("state"), baseline.get("autoRecoveries"),
                                     baseline.get("errorCode"))
    if baseline.get("probe_error"):
        r.step("engine probe", "MANUAL", f"CDP probe failed: {baseline['probe_error']}")
    else:
        r.step("engine probe (baseline)", status, detail, probe=baseline)

    r.step("camera permission grant/deny", "", "Perform on the device, then press Enter", manual=True)
    r.step("open studio + live preview", "", "Tap the shutter on the device, then press Enter", manual=True)

    # automated lifecycle mechanics
    if r.args.cycles:
        for i in range(1, r.args.cycles + 1):
            if not r.alive():
                r.step(f"cycle {i}", "FAIL", "device disconnected — stopping")
                r.write_report()
                return 3
            r.to_home()
            hidden = r.probe()
            r.step(f"cycle {i}: background", "INFO",
                   f"visibility={hidden.get('visibility')}", probe=hidden)
            r.screencap(f"{i:02d}-background")
            r.foreground()
            resumed = r.probe()
            st, dt_ = classify_engine(resumed.get("state"), resumed.get("autoRecoveries"),
                                      resumed.get("errorCode"))
            r.step(f"cycle {i}: foreground", st, dt_, probe=resumed)
            r.screencap(f"{i:02d}-foreground")

    # screen lock/unlock (mechanically automatable; secure lockscreens are manual)
    r.lock()
    r.step("screen lock", "INFO", "locked via KEYCODE_POWER", probe=r.probe())
    r.screencap("lock")
    r.unlock()
    after_lock = r.probe()
    st, dt_ = classify_engine(after_lock.get("state"), after_lock.get("autoRecoveries"),
                              after_lock.get("errorCode"))
    r.step("screen unlock", st, dt_ + " (verify visually if a PIN is required)", probe=after_lock)
    r.screencap("after-unlock")

    r.logcat("final")
    r.step("other camera app / handover", "", "Open the system Camera app, return, observe", manual=True)
    r.step("front/rear lens switching", "", "Flip the lens three times", manual=True)
    r.step("preview quality (dim/blank)", "", "Confirm frames are lit and live", manual=True)
    r.step("capture + upload", "", "Snap and confirm the post saves", manual=True)
    r.step("TRY AGAIN path", "", "Deny camera, confirm card + retry", manual=True)

    r.write_report()
    failed = [s for s in r.report["steps"] if s["status"] == "FAIL"]
    print(f"\nAutomated failures: {len(failed)} · manual checkpoints remaining: "
          f"{len([s for s in r.report['steps'] if s['status'] == 'MANUAL REQUIRED'])}")
    print("This run does NOT validate permission flows, preview quality or uploads.")
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# self-test
# ---------------------------------------------------------------------------


def cmd_self_test():
    checks = []

    def c(name, cond, detail=""):
        checks.append((name, bool(cond), detail))

    sample = (
        "List of devices attached\n"
        "R58M12ABCDE            device usb:1-1 product:beyond1q model:SM_G973F device:beyond1 transport_id:3\n"
        "emulator-5554          unauthorized transport_id:4\n"
    )
    devs = parse_adb_devices(sample)
    c("parses two devices", len(devs) == 2, devs)
    c("parses model", devs[0]["model"] == "SM_G973F", devs[0])
    c("picks only authorized device", pick_authorized(devs)["serial"] == "R58M12ABCDE")
    c("rejects unauthorized", pick_authorized(parse_adb_devices("List of devices attached\nX  unauthorized\n")) is None)
    c("accepts localhost url", is_loopback_url("http://localhost:8080"))
    c("accepts 127.0.0.1 url", is_loopback_url("http://127.0.0.1:3002/index.html"))
    c("rejects LAN url", not is_loopback_url("http://192.168.1.20:8080"))
    c("rejects https public", not is_loopback_url("https://kindid.example.com"))
    c("redacts bearer token", "secret123" not in redact("Authorization: Bearer secret123"))
    c("redacts cookie header", "sess%3Dabc" not in redact("Cookie: session=sess%3Dabc"))
    c("redacts query token", "abc123" not in redact("?token=abc123&x=1"))
    c("keeps ordinary log lines", "Engine ready" in redact("Engine ready"))
    c("slug normalizes", slug("Screen Lock / Unlock!") == "screen-lock-unlock")
    c("classify READY is PASS", classify_engine("READY", 0, None)[0] == "PASS")
    c("classify ERROR is PASS", classify_engine("ERROR", 1, "preview")[0] == "PASS")
    c("classify stuck INITIALIZING is FAIL", classify_engine("INITIALIZING", 0, None)[0] == "FAIL")
    c("classify missing engine is MANUAL", classify_engine(None, 0, None)[0] == "MANUAL")

    width = max(len(n) for n, _, _ in checks)
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<{width}}" + ("" if ok else f"  [{detail}]"))
    failed = [n for n, ok, _ in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} self-tests passed")
    return 1 if failed else 0


def main(argv=None):
    p = argparse.ArgumentParser(
        description="ADB-assisted Kindid camera device test runner (local only).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--check", action="store_true", help="verify prerequisites and print device info")
    p.add_argument("--self-test", action="store_true", help="run built-in unit checks (no adb needed)")
    p.add_argument("--dry-run", action="store_true", help="print planned actions and write a sample report")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"local app port (default {DEFAULT_PORT})")
    p.add_argument("--url", default=None, help="loopback URL to open (default http://localhost:<port>)")
    p.add_argument("--cycles", type=int, default=DEFAULT_CYCLES, help="background/foreground cycles")
    p.add_argument("--wait", type=float, default=2.5, help="seconds to wait after each lifecycle action")
    p.add_argument("--screens", action="store_true", help="accepted for clarity; screenshots are always taken")
    p.add_argument("--adb", default=None, help="path to the adb binary")
    p.add_argument("--report-root", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "device-reports"),
                   help="where run artifacts are written (local only)")
    args = p.parse_args(argv)
    args.url = args.url or f"http://localhost:{args.port}"

    if args.self_test:
        return cmd_self_test()

    r = Runner(args)
    if args.check:
        return cmd_check(r)
    if args.dry_run:
        return cmd_dry_run(r)
    return cmd_live(r)


if __name__ == "__main__":
    sys.exit(main())
