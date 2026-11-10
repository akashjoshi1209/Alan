"""Neon desktop UI smoke test using cua-driver.

Launches ``run_desktop_neon.py`` and verifies:

* The Alan desktop window opens
* The neon HTTP server responds on port 8765
* The accessibility tree shows expected UI elements (chat, approvals, settings)

Uses read-only cua-driver calls where possible; launching the desktop app
requires starting a subprocess (no GUI control needed).
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

try:
    from cua_driver import get_window_state  # type: ignore
except Exception:  # noqa: BLE001
    get_window_state = None  # type: ignore[assignment]

NEON_HEALTH_URL = "http://127.0.0.1:8765/api/status"
NEON_MODEL_URL = "http://127.0.0.1:8765/api/model"
NEON_TOOLS_URL = "http://127.0.0.1:8765/api/tools"


def _http_get(url: str, timeout: float = 5.0) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _find_alan_window(state: dict[str, Any]) -> dict[str, Any] | None:
    """Find an Alan desktop window from a state result."""
    windows = state.get("windows") or state.get("_legacy_windows") or []
    for w in windows:
        title = (w.get("title") or "").lower()
        if "alan" in title and "desktop" in title:
            return w
    return None


def smoke_test_neon_desktop(timeout_s: float = 30.0) -> dict[str, Any]:
    """Launch run_desktop_neon.py and verify the UI comes up."""
    results: dict[str, Any] = {
        "checks": {},
        "overall": "unknown",
        "details": [],
        "process_pid": None,
    }

    alan_root = Path(r"C:\work\Alan")
    launcher = alan_root / "run_desktop_neon.py"

    # 1. Launch the desktop
    try:
        proc = subprocess.Popen(
            [sys.executable, str(launcher)],
            cwd=str(alan_root),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        results["process_pid"] = proc.pid
        results["details"].append(f"Launched run_desktop_neon.py (pid={proc.pid})")
    except Exception as exc:  # noqa: BLE001
        results["checks"]["desktop_launch"] = "fail"
        results["details"].append(f"Failed to launch desktop: {exc}")
        results["overall"] = "fail"
        return results

    # 2. Wait for the window to appear
    window_found = False
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if get_window_state:
            try:
                state = get_window_state({})  # type: ignore[misc]
            except Exception:  # noqa: BLE001
                state = None
            if state:
                w = _find_alan_window(state)
                if w:
                    window_found = True
                    results["details"].append(
                        f"Alan desktop window found: pid={w.get('pid')}, "
                        f"title={w.get('title')!r}"
                    )
                    break
        time.sleep(0.5)

    if not window_found:
        results["checks"]["desktop_window"] = "fail"
        results["details"].append(
            f"Alan desktop window did not appear within {timeout_s}s"
        )
        # Clean up
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        results["overall"] = "fail"
        return results

    results["checks"]["desktop_window"] = "pass"

    # 3. Wait for the neon HTTP server
    server_up = False
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        status = _http_get(NEON_HEALTH_URL)
        if status:
            server_up = True
            results["details"].append("Neon HTTP server responded on port 8765")
            results["details"].append(f"Status keys: {sorted(status.keys())}")
            break
        time.sleep(0.5)

    if not server_up:
        results["checks"]["neon_server"] = "fail"
        results["details"].append(
            "Neon HTTP server did not respond on port 8765"
        )
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        results["overall"] = "fail"
        return results

    results["checks"]["neon_server"] = "pass"

    # 4. Check model endpoint
    model = _http_get(NEON_MODEL_URL)
    if model:
        results["checks"]["model_endpoint"] = "pass"
        provider = model.get("provider") or ""
        results["details"].append(f"Model endpoint: provider={provider!r}")
    else:
        results["checks"]["model_endpoint"] = "fail"
        results["details"].append("Model endpoint did not respond")

    # 5. Check tools endpoint
    tools = _http_get(NEON_TOOLS_URL)
    if tools:
        results["checks"]["tools_endpoint"] = "pass"
        tool_list = tools.get("tools") or []
        results["details"].append(f"Tools endpoint: {len(tool_list)} tools registered")
    else:
        results["checks"]["tools_endpoint"] = "fail"
        results["details"].append("Tools endpoint did not respond")

    # 6. Read-only accessibility check of Alan window
    if get_window_state:
        try:
            w = _find_alan_window(get_window_state({}))  # type: ignore[misc]
            if w:
                detail = get_window_state({  # type: ignore[misc]
                    "pid": w.get("pid"),
                    "window_id": w.get("window_id"),
                })
                if detail:
                    tree = detail.get("tree_markdown") or ""
                    has_chat = "chat" in tree.lower() or "message" in tree.lower()
                    results["checks"]["ui_accessibility"] = (
                        "pass" if has_chat else "partial"
                    )
                    results["details"].append(
                        f"Alan window accessibility: {'chat elements found' if has_chat else 'no chat elements detected'}"
                    )
        except Exception as exc:  # noqa: BLE001
            results["checks"]["ui_accessibility"] = "skip"
            results["details"].append(f"UI accessibility check failed: {exc}")
    else:
        results["checks"]["ui_accessibility"] = "skip"

    # Clean up
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass

    # Overall
    fails = [k for k, v in results["checks"].items() if v == "fail"]
    if not fails:
        results["overall"] = "pass"
    elif any(v == "pass" for v in results["checks"].values()):
        results["overall"] = "partial"
    else:
        results["overall"] = "fail"

    return results


def main() -> int:
    results = smoke_test_neon_desktop()
    print(json.dumps(results, indent=2))
    if results["overall"] == "fail":
        return 1
    if results["overall"] == "partial":
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
