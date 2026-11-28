"""Focused tests for the unified Windows desktop launcher.

The PowerShell harness mocks process, port and job inspection. These tests
exercise the launcher's decisions and lifecycle ordering without starting or
stopping any real process.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HARNESS = Path(__file__).with_name("alan_launcher_harness.ps1")
POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")

pytestmark = pytest.mark.skipif(POWERSHELL is None, reason="PowerShell not available")


def run_harness(scenario: str) -> dict:
    proc = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(HARNESS),
            "-Scenario",
            scenario,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    payloads = [
        line.strip() for line in proc.stdout.splitlines() if line.strip().startswith("{")
    ]
    assert payloads, f"harness produced no JSON for {scenario!r}\n{proc.stdout}\n{proc.stderr}"
    return json.loads(payloads[-1])


def test_decision_matrix_and_pid_reuse_guard() -> None:
    data = run_harness("decision")

    assert data["plan_none"] == "start/start/True"
    assert data["plan_reuse"] == "reuse/reuse/True"
    assert data["plan_reuse_omnivoice"] == "reuse/reuse/True"
    assert data["plan_bad_audio"] == "unrelated/start/False"
    assert data["plan_bad_piper"] == "start/unrelated/False"
    assert data["plan_ambiguous"] == "unrelated/start/False"
    assert data["reused_pid"] is False
    assert data["same_identity"] is True
    assert data["shutdown_owned"] == "stop"
    assert data["shutdown_other"] == "skip"
    assert data["cleanup_failed"] == "True/True/True"
    assert data["cleanup_normal"] == "False/True/True"
    assert data["audio_reuse"] == "reuse"
    assert data["audio_restart"] == "restart"
    assert data["audio_unrelated"] == "unrelated"
    assert data["tts_none"] == "start"
    assert data["tts_reuse"] == "reuse"
    assert data["tts_reuse_omnivoice"] == "restart"
    assert data["tts_stale_voice"] == "restart"
    assert data["tts_unrelated"] == "unrelated"


@pytest.mark.parametrize(
    ("scenario", "expected_result", "expected_started", "expected_stop_order"),
    [
        (
            "neither",
            True,
            ["audio-wrapper", "piper", "alan"],
            ["alan", "audio-sidecar", "piper", "audio-wrapper"],
        ),
        (
            "reuse-both",
            True,
            ["alan"],
            ["alan"],
        ),
        (
            "reuse-omnivoice",
            True,
            ["piper", "alan"],
            ["piper-stale", "alan", "piper"],
        ),
        (
            "stale-voice",
            True,
            ["piper", "alan"],
            ["piper-stale", "alan", "piper"],
        ),
        (
            "stale-audio",
            True,
            ["audio-wrapper", "piper", "alan"],
            ["audio-sidecar-stale", "alan", "audio-sidecar", "piper", "audio-wrapper"],
        ),
        (
            "only-piper",
            True,
            ["audio-wrapper", "alan"],
            ["alan", "audio-sidecar", "audio-wrapper"],
        ),
        (
            "only-audio",
            True,
            ["piper", "alan"],
            ["alan", "piper"],
        ),
        (
            "alan-crash",
            True,
            ["audio-wrapper", "piper", "alan"],
            ["alan", "audio-sidecar", "piper", "audio-wrapper"],
        ),
        (
            "unrelated-audio",
            False,
            [],
            [],
        ),
        (
            "unrelated-piper",
            False,
            [],
            [],
        ),
        (
            "ambiguous-audio",
            False,
            [],
            [],
        ),
        (
            "audio-failure",
            False,
            ["audio-wrapper"],
            ["audio-wrapper"],
        ),
        (
            "piper-failure",
            False,
            ["audio-wrapper", "piper"],
            ["audio-sidecar", "piper", "audio-wrapper"],
        ),
        (
            "interrupt",
            False,
            ["audio-wrapper", "piper", "alan"],
            ["alan", "audio-sidecar", "piper", "audio-wrapper"],
        ),
    ],
)
def test_lifecycle_scenarios(
    scenario: str,
    expected_result: bool,
    expected_started: list[str],
    expected_stop_order: list[str],
) -> None:
    data = run_harness(scenario)

    assert data["result"] is expected_result
    assert data["started"] == expected_started
    assert data["stops"] == expected_stop_order

    if expected_started:
        assert "assert:8183" in data["calls"]
        assert "assert:8182" in data["calls"]
    # No test may fall through to a real process-termination cmdlet.
    assert not any("Stop-Process" in call for call in data["calls"])


def test_audio_serve_pins_alan_home_before_start() -> None:
    """The audio sidecar token path must not depend on an inherited ALAN_HOME."""
    script = Path(__file__).parents[1] / "scripts" / "audio-serve.ps1"
    text = script.read_text(encoding="utf-8")

    assignment = "$env:ALAN_HOME = $alanHome"
    start = "$proc = [System.Diagnostics.Process]::Start($startInfo)"
    assert assignment in text
    assert text.index(assignment) < text.index(start)


def test_tts_scripts_use_the_same_calm_male_piper_voice() -> None:
    """Both launchers and the sidecar must choose the same calm male voice."""
    root = Path(__file__).parents[1]
    scripts = root / "scripts"
    serve = (scripts / "tts-serve.ps1").read_text(encoding="utf-8")
    desktop = (scripts / "alan-desktop.ps1").read_text(encoding="utf-8")
    sidecar = (root / "src" / "tts_server_piper.py").read_text(encoding="utf-8")

    assert "src\\tts_server_piper.py" in serve
    assert "[string]$Voice = 'en_US-lessac-medium'" in serve
    assert "$env:TTS_VOICE = $Voice" in serve
    assert "'en_US-lessac-medium'" in desktop
    assert 'VOICE_NAME = os.environ.get("TTS_VOICE", "en_US-lessac-medium")' in sidecar
    assert re.search(r"TTS_VOICE\s*=\s*\$script:AlanTtsVoice", desktop)
    assert "[Environment]::SetEnvironmentVariable" in desktop
    # A touch slower than 1.0 so a two-hour listening session stays easy.
    assert '$env:TTS_LENGTH_SCALE = "1.05"' in serve
    assert re.search(r"AlanTtsLengthScale\s*=\s*'1\.05'", desktop)
    assert "TTS_NOISE_SCALE" in serve
    assert "TTS_NOISE_SCALE" in desktop
    assert "TTS_NOISE_W_SCALE" in serve
    assert "TTS_NOISE_W_SCALE" in desktop


def test_unrelated_owner_is_never_started_or_stopped() -> None:
    data = run_harness("unrelated-piper")

    assert data["started"] == []
    assert data["stops"] == []
    assert any("unsafe service ownership" in call for call in data["calls"])


def test_audio_shutdown_uses_connection_hello() -> None:
    data = run_harness("shutdown-hello")

    assert data["result"] is True
    assert "ws:hello=1" in data["calls"]


def test_websocket_response_statusless_ack_is_accepted() -> None:
    """A status-less shutdown.ack must be accepted when no status is expected.

    Regression: a [string] $ExpectStatus = $null default materialised as '',
    which made the status check reject shutdown.ack and caused a false
    "graceful shutdown unavailable" result during live desktop close.
    """
    data = run_harness("ws-response")

    assert data["shutdown_ack_no_status_expected"] is True
    assert data["hello_ack_ok_expected"] is True
    assert data["hello_ack_bad_status"] is False
    assert data["wrong_type"] is False
    assert data["null_frame"] is False


def test_external_services_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    from alan.desktop.window_neon import _desktop_services_external

    monkeypatch.delenv("ALAN_DESKTOP_SERVICES_EXTERNAL", raising=False)
    assert _desktop_services_external() is False

    monkeypatch.setenv("ALAN_DESKTOP_SERVICES_EXTERNAL", "1")
    assert _desktop_services_external() is True

    monkeypatch.setenv("ALAN_DESKTOP_SERVICES_EXTERNAL", "0")
    assert _desktop_services_external() is False
