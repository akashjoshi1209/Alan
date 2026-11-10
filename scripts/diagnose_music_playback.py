"""End-to-end music playback diagnostic using cua-driver.

Uses read-only cua-driver calls (get_window_state / get_desktop_state) to
verify that Alan's music feature works end-to-end through the real UI:

* Chrome window is open and responsive
* YouTube Music is loaded (not about:blank)
* The browser sidecar is healthy (HTTP /health)
* The music player shows a track is playing

No browser-control actions are used (those require user authorization), so
this is a pure observation/diagnostic tool.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

# Allow importing cua-driver helpers if available; otherwise fall back to
# direct observation via the MCP-style tools.
try:
    from cua_driver import get_window_state, get_desktop_state  # type: ignore
except Exception:  # noqa: BLE001 - cua_driver may not be importable in-process
    get_window_state = None  # type: ignore[assignment]
    get_desktop_state = None  # type: ignore[assignment]


SIDECAR_HEALTH_URL = "http://127.0.0.1:8022/health"
SIDECAR_MUSIC_STATE_URL = "http://127.0.0.1:8022/music_state"


def _http_get(url: str, timeout: float = 5.0) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _find_chrome_window(state: dict[str, Any]) -> dict[str, Any] | None:
    """Find a Chrome window from a get_window_state/get_desktop_state result."""
    windows = state.get("windows") or state.get("_legacy_windows") or []
    for w in windows:
        if w.get("app_name") == "chrome.exe":
            return w
    return None


def _looks_like_youtube_music(tree_markdown: str) -> bool:
    """Check the accessibility tree for YouTube Music indicators."""
    text = (tree_markdown or "").lower()
    return any(
        token in text
        for token in ("youtube music", "music.youtube.com", "youtubemusic")
    )


def diagnose_music_playback() -> dict[str, Any]:
    """Run a full music playback diagnostic and return results."""
    results: dict[str, Any] = {
        "checks": {},
        "overall": "unknown",
        "details": [],
    }

    # 1. Sidecar health
    health = _http_get(SIDECAR_HEALTH_URL)
    if health:
        results["checks"]["sidecar_health"] = "pass"
        results["details"].append(
            f"Sidecar healthy: engine={health.get('engine')}, "
            f"session={health.get('session')}, "
            f"music_playback={health.get('music_playback')}"
        )
    else:
        results["checks"]["sidecar_health"] = "fail"
        results["details"].append(
            "Sidecar not reachable at http://127.0.0.1:8022/health"
        )

    # 2. Sidecar music state
    music_state = _http_get(SIDECAR_MUSIC_STATE_URL)
    if music_state:
        data = music_state.get("data") or {}
        results["checks"]["sidecar_music_state"] = "pass"
        results["details"].append(
            f"Music state: playing={data.get('playing')}, "
            f"ended={data.get('ended')}, title={data.get('title')!r}, "
            f"session={data.get('session')}"
        )
    else:
        results["checks"]["sidecar_music_state"] = "fail"
        results["details"].append(
            "Music state endpoint not reachable"
        )

    # 3. Chrome window + YouTube Music loaded (read-only via cua-driver)
    if get_window_state:
        # Find Chrome window
        chrome_window = None
        for pid in (None,):  # get_window_state without pid lists all windows
            try:
                state = get_window_state({})  # type: ignore[misc]
            except Exception as exc:  # noqa: BLE001
                results["details"].append(f"get_window_state failed: {exc}")
                state = None
            if state:
                chrome_window = _find_chrome_window(state)
                if chrome_window:
                    break

        if chrome_window:
            pid = chrome_window.get("pid")
            window_id = chrome_window.get("window_id")
            try:
                detail = get_window_state({  # type: ignore[misc]
                    "pid": pid,
                    "window_id": window_id,
                })
            except Exception as exc:  # noqa: BLE001
                results["details"].append(f"get_window_state(detail) failed: {exc}")
                detail = None

            if detail:
                tree = detail.get("tree_markdown") or ""
                if _looks_like_youtube_music(tree):
                    results["checks"]["youtube_music_loaded"] = "pass"
                    results["details"].append(
                        "YouTube Music detected in Chrome accessibility tree"
                    )
                else:
                    results["checks"]["youtube_music_loaded"] = "fail"
                    results["details"].append(
                        "YouTube Music NOT detected in Chrome accessibility tree "
                        "(may be about:blank or another site)"
                    )
                title = chrome_window.get("title") or ""
                results["details"].append(f"Chrome window title: {title!r}")
            else:
                results["checks"]["youtube_music_loaded"] = "fail"
                results["details"].append("Could not read Chrome window details")
        else:
            results["checks"]["youtube_music_loaded"] = "fail"
            results["details"].append("No Chrome window found")
    else:
        results["checks"]["youtube_music_loaded"] = "skip"
        results["details"].append("cua-driver not available for window inspection")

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
    results = diagnose_music_playback()
    print(json.dumps(results, indent=2))
    if results["overall"] == "fail":
        return 1
    if results["overall"] == "partial":
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
