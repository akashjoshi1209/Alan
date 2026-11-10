"""Sidecar health monitor for Alan's browser sidecar.

Continuously monitors:

* HTTP /health endpoint on port 8022
* Chrome process health (via tasklist / psutil)
* Sidecar log files for errors

Can run as a one-shot check or continuously with a polling interval.
Prints a JSON summary and exits with non-zero on failure.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

SIDECAR_HEALTH_URL = "http://127.0.0.1:8022/health"
SIDECAR_MUSIC_STATE_URL = "http://127.0.0.1:8022/music_state"
CHROME_PROCESS_NAMES = ("chrome.exe", "msedge.exe")
LOG_DIR = Path(r"C:\work\Alan\data\browser\logs")


def _http_get(url: str, timeout: float = 3.0) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _chrome_processes() -> list[dict[str, Any]]:
    """List Chrome/Edge processes via tasklist."""
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=5,
        )
        procs = []
        for line in out.stdout.splitlines():
            parts = [p.strip('"') for p in line.split(",")]
            if len(parts) >= 2 and parts[0].lower().endswith((".exe",)):
                procs.append({
                    "name": parts[0],
                    "pid": parts[1],
                    "session": parts[2] if len(parts) > 2 else "",
                    "mem": parts[4] if len(parts) > 4 else "",
                })
        return procs
    except Exception:  # noqa: BLE001
        return []


def _recent_log_errors(lines: int = 50) -> list[str]:
    """Read recent error lines from sidecar logs."""
    errors: list[str] = []
    if not LOG_DIR.exists():
        return errors
    for log_file in sorted(LOG_DIR.glob("*.log")):
        try:
            text = log_file.read_text(encoding="utf-8", errors="ignore")
            for line in text.splitlines()[-lines:]:
                low = line.lower()
                if any(token in low for token in ("error", "exception", "traceback", "failed")):
                    errors.append(f"{log_file.name}: {line.strip()}")
        except Exception:  # noqa: BLE001
            pass
    return errors


def check_health() -> dict[str, Any]:
    """Run a single health check and return results."""
    results: dict[str, Any] = {
        "timestamp": time.time(),
        "checks": {},
        "overall": "unknown",
        "details": [],
    }

    # 1. Sidecar health
    health = _http_get(SIDECAR_HEALTH_URL)
    if health:
        results["checks"]["sidecar_health"] = "pass"
        results["details"].append(
            f"Sidecar OK: engine={health.get('engine')}, "
            f"session={health.get('session')}, "
            f"music_playback={health.get('music_playback')}, "
            f"profile_retained={health.get('profile_retained')}"
        )
    else:
        results["checks"]["sidecar_health"] = "fail"
        results["details"].append("Sidecar /health not reachable")

    # 2. Music state
    music_state = _http_get(SIDECAR_MUSIC_STATE_URL)
    if music_state:
        data = music_state.get("data") or {}
        results["checks"]["music_state"] = "pass"
        results["details"].append(
            f"Music state: playing={data.get('playing')}, "
            f"ended={data.get('ended')}, session={data.get('session')}, "
            f"title={data.get('title')!r}"
        )
    else:
        results["checks"]["music_state"] = "fail"
        results["details"].append("Music state endpoint not reachable")

    # 3. Chrome process
    procs = _chrome_processes()
    if procs:
        results["checks"]["chrome_process"] = "pass"
        results["details"].append(
            f"Chrome processes running: {len(procs)} (pids: {', '.join(p['pid'] for p in procs)})"
        )
    else:
        results["checks"]["chrome_process"] = "fail"
        results["details"].append("No Chrome/Edge process found")

    # 4. Log errors
    errors = _recent_log_errors()
    if errors:
        results["checks"]["sidecar_logs"] = "warn"
        results["details"].append(f"Recent log errors/warnings: {len(errors)}")
        for e in errors[:5]:
            results["details"].append(f"  {e}")
    else:
        results["checks"]["sidecar_logs"] = "pass"
        results["details"].append("No recent sidecar log errors")

    # Overall
    fails = [k for k, v in results["checks"].items() if v == "fail"]
    warns = [k for k, v in results["checks"].items() if v == "warn"]
    if fails:
        results["overall"] = "fail"
    elif warns:
        results["overall"] = "warn"
    else:
        results["overall"] = "pass"

    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor Alan's browser sidecar health")
    parser.add_argument("--watch", action="store_true", help="Continuously monitor")
    parser.add_argument("--interval", type=float, default=5.0, help="Poll interval in seconds")
    parser.add_argument("--once", action="store_true", help="Single check then exit")
    args = parser.parse_args()

    if args.watch:
        print("Monitoring Alan sidecar health (Ctrl+C to stop)...")
        try:
            while True:
                results = check_health()
                print(json.dumps(results, indent=2))
                print("-" * 60)
                time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nMonitoring stopped.")
            return 0
    else:
        results = check_health()
        print(json.dumps(results, indent=2))
        if results["overall"] == "fail":
            return 1
        if results["overall"] == "warn":
            return 2
        return 0


if __name__ == "__main__":
    sys.exit(main())
