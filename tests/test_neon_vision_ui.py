"""Regression tests for Neon's on-demand camera analysis UI."""

from __future__ import annotations

import inspect
import io
import json
from pathlib import Path
from unittest import mock

from alan.desktop import neon_server
from alan.tools import vision as vision_tools
from alan.vision import engine as vision_engine

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "src" / "alan" / "desktop" / "resources" / "neon" / "index.html"
SERVER = ROOT / "src" / "alan" / "desktop" / "neon_server.py"


def test_vision_frame_result_is_rendered_inside_the_vision_panel() -> None:
    html = INDEX.read_text(encoding="utf-8")
    start = html.index("async function analyzeVisionFrame")
    end = html.index('document.getElementById("visionStartBtn").onclick')
    handler = html[start:end]

    assert 'id="visionResult"' in html
    assert 'role="status"' in html[html.index('id="visionResult"') - 200 : html.index('id="visionResult"') + 200]
    assert (
        'getElementById("visionResult")' in handler
        or 'visionEl("visionResult")' in handler
    )
    assert "d.description" in handler
    assert "d.error" in handler


def test_neon_analyze_request_uses_a_bounded_prompt() -> None:
    html = INDEX.read_text(encoding="utf-8")

    assert "Reply in one short sentence" in html
    assert "Be specific about objects" not in html


def test_vision_default_prompt_is_bounded_for_the_cpu_vlm() -> None:
    default = getattr(vision_engine, "DEFAULT_ANALYSIS_PROMPT", "")

    assert "one short sentence" in default
    assert inspect.signature(vision_engine.VisionEngine.look).parameters["prompt"].default == default
    assert inspect.signature(vision_tools.VisionTools._analyze).parameters["prompt"].default == default


def test_neon_server_uses_the_shared_bounded_default_prompt() -> None:
    source = SERVER.read_text(encoding="utf-8")

    assert "DEFAULT_ANALYSIS_PROMPT" in source
    assert "Describe exactly what you see in this image." not in source


def test_vision_workspace_uses_full_width_responsive_two_column_layout() -> None:
    html = INDEX.read_text(encoding="utf-8")

    assert ".app.vision-active .main { display: none; }" in html
    assert ".vision-panel { flex: 1; min-width: 0; min-height: 0; height: 100%;" in html
    assert (
        ".vision-grid { display: grid; grid-template-columns: "
        "minmax(0, 1.62fr) minmax(320px, 1fr); gap: 16px; align-items: start; }"
    ) in html
    assert ".vision-preview-wrap { position: relative; width: 100%; aspect-ratio: 16 / 9;" in html
    assert "min-height: 220px" not in html
    assert "@media (max-width: 1120px)" in html
    assert ".vision-grid { grid-template-columns: minmax(0, 1fr); }" in html
    assert "@media (max-width: 480px)" in html
    assert 'id="visionOverallStatus"' in html
    assert 'aria-label="Vision connections"' in html
    assert 'aria-label="Vision system overview"' in html
    assert 'aria-label="AI vision intelligence"' in html


def test_vision_workspace_preserves_existing_live_ids() -> None:
    html = INDEX.read_text(encoding="utf-8")
    required_ids = [
        "visionPanel",
        "visionImg",
        "visionPlaceholder",
        "visionStartBtn",
        "visionStopBtn",
        "visionAnalyzeBtn",
        "visionResult",
        "visionCamName",
        "visionCamStatus",
        "visionPreviewStatus",
        "visionLastTs",
        "visionModel",
        "visionRes",
        "doorWatchStatus",
        "doorWatchRoiLabel",
        "doorWatchLine",
        "doorWatchTracks",
        "doorWatchCrossing",
        "doorWatchDecision",
        "doorWatchStartBtn",
        "doorWatchStopBtn",
        "doorWatchRoiImage",
        "doorWatchRoiOverlay",
        "doorWatchRoiX",
        "doorWatchRoiY",
        "doorWatchRoiW",
        "doorWatchRoiH",
        "doorWatchRoiBtn",
        "doorWatchResult",
    ]

    missing = [element_id for element_id in required_ids if f'id="{element_id}"' not in html]
    assert missing == []
    assert 'id="doorWatchRoiCancelBtn"' in html
    assert "document.getElementById(\"doorWatchRoiCancelBtn\").onclick = cancelDoorWatchRoi;" in html


def test_vision_intel_panels_use_real_state_or_honest_empty_states() -> None:
    html = INDEX.read_text(encoding="utf-8")

    assert 'id="visionObjects" class="empty-state"' in html
    assert "description, not object records" in html
    assert 'id="visionHistoryEmpty" class="empty-state"' in html
    assert "No analyses yet. Use Analyze Frame to record one." in html
    assert 'id="visionEventsEmpty" class="empty-state"' in html
    assert "No events recorded yet." in html
    assert "The active vision model returns a description" in html
    assert "Confidence scores and bounding boxes are unavailable" in html
    assert "visionAnalysisHistory.unshift(entry)" in html
    assert 'recordVisionActivity("ANALYSIS"' in html
    assert 'entry.kind === "ENTER" || entry.kind === "EXIT" || entry.kind === "ANALYSIS"' in html


def test_door_watch_ui_shows_real_crossing_and_tracking_state() -> None:
    html = INDEX.read_text(encoding="utf-8")
    start = html.index("function updateDoorWatchUI(")
    end = html.index("async function pollDoorWatchStatus", start)
    handler = html[start:end]

    for element_id in (
        "doorWatchLine",
        "doorWatchTracks",
        "doorWatchCrossing",
        "doorWatchLineBand",
        "doorWatchLineOverlay",
    ):
        assert f'id="{element_id}"' in html

    assert "d.crossing_line" in handler
    assert "d.tracked_candidates" in handler
    assert "d.last_crossing" in handler
    assert "candidate " in handler
    assert "updateDoorWatchLineOverlay(d.crossing_line)" in handler
    assert "function updateDoorWatchLineOverlay(" in html


def test_vision_header_and_diagnostics_follow_status_polling() -> None:
    html = INDEX.read_text(encoding="utf-8")
    start = html.index("function updateVisionUI(")
    end = html.index("function updateLatestAnalysis(", start)
    handler = html[start:end]

    assert "latestVisionStatus = { ...(latestVisionStatus || {}), ...s };" in handler
    assert "updateVisionOverview();" in handler
    assert "updateVisionConnections();" in handler
    assert "updateVisionDiagnostics();" in handler
    assert "visionDoorRunning()" in html
    assert "function updateVisionConnections()" in html
    assert "setInterval(checkVoiceStatus, 1000);" in html


class _StatusHandler:
    """Minimal BaseHTTPRequestHandler stand-in for read-only GET routes."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.wfile = io.BytesIO()
        self.status = None

    def send_response(self, code, *_args) -> None:
        self.status = code

    def send_header(self, key, value) -> None:
        return None

    def end_headers(self) -> None:
        return None

    def body_json(self) -> dict:
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def test_vision_polling_endpoints_tolerate_a_runtime_less_alan() -> None:
    """Background UI polling must not raise on a partially wired runtime."""
    with mock.patch.object(neon_server.NeonHandler, "alan", object()):
        for path in (
            "/api/door-watch/status",
            "/api/vision/status",
            "/api/vision/camera/frame",
        ):
            handler = _StatusHandler(path)
            neon_server.NeonHandler.do_GET(handler)
            assert handler.status == 200
            payload = handler.body_json()
            assert payload["ok"] is False
            assert isinstance(payload.get("error"), str)
            assert "attributeerror" not in payload["error"].lower()
