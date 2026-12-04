"""Samsung-only door entry/exit greeting tests.

The door watcher must ignore everything except a visibly crossing person in
the Samsung door ROI, then emit one formal greeting as text and speech.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import cv2
import numpy as np
import pytest

from alan.config import Settings, _apply_tables
from alan.llm import _construct
from alan.vision.door_watch import (
    DOOR_WATCH_PROMPT,
    DoorWatch,
    DoorWatchConfig,
    _encode_frame,
    _warmup_ps_url,
    parse_decision,
    stitch_frames,
)


ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "src" / "alan" / "desktop" / "neon_server.py"
INDEX = ROOT / "src" / "alan" / "desktop" / "resources" / "neon" / "index.html"
WINDOW = ROOT / "src" / "alan" / "desktop" / "window_neon.py"


def _jpeg(image: np.ndarray) -> bytes:
    ok, encoded = cv2.imencode(".jpg", image)
    assert ok
    return encoded.tobytes()


def _image(rect: tuple[int, int, int, int] | None = None) -> np.ndarray:
    image = np.zeros((120, 160, 3), dtype=np.uint8)
    if rect is not None:
        x1, y1, x2, y2 = rect
        image[y1:y2, x1:x2] = 255
    return image


SNAPSHOT_URL = "http://192.168.1.30:8080/snapshot"

# The shipped virtual line is x=0.78 +/- 0.06, with the room on its left. On a
# 160x120 frame that means inside x<115px, outside x>134px, tolerance 115-134px.
# Small, separated rectangles make frame differencing emit the *current* region
# at each step, so one candidate can be followed across the line. These are
# motion candidates, not a claim that a person detector exists.
_INSIDE_BLOBS = ((96, 45, 106, 75), (82, 45, 92, 75))
_LINE_BLOB = (126, 45, 136, 75)
_OUTSIDE_BLOBS = ((134, 45, 144, 75), (150, 45, 160, 75))


def _crossing_images(direction: str) -> list[np.ndarray]:
    """Return before/side/side/line/side/side frames for one crossing."""
    if direction not in ("ENTER", "EXIT"):
        raise ValueError(direction)
    path = (
        _OUTSIDE_BLOBS + (_LINE_BLOB,) + _INSIDE_BLOBS
        if direction == "ENTER"
        else _INSIDE_BLOBS + (_LINE_BLOB,) + _OUTSIDE_BLOBS
    )
    return [_image(), *(_image(rect) for rect in path)]


def _two_track_crossing_images(direction: str) -> list[np.ndarray]:
    """Two vertically separated candidates crossing the line together."""

    def pair(rect: tuple[int, int, int, int]) -> np.ndarray:
        frame = _image()
        x1, _, x2, _ = rect
        frame[40:60, x1:x2] = 255
        frame[65:85, x1:x2] = 255
        return frame

    def path(x_positions: tuple[tuple[int, int], ...]) -> list[np.ndarray]:
        return [pair((x1, 0, x2, 0)) for x1, x2 in x_positions]

    outside = path(((134, 144), (150, 160)))
    line = path(((126, 136),))
    inside = path(((96, 106), (82, 92)))
    crossing = outside + line + inside
    if direction == "EXIT":
        crossing = list(reversed(crossing))
    return [_image(), *crossing]


class _Fetcher:
    """Serve a fixed sequence of snapshots, repeating the last one."""

    def __init__(self, images: list[np.ndarray]) -> None:
        self.payloads = [_jpeg(image) for image in images]
        self.urls: list[str] = []

    def extend(self, images: list[np.ndarray]) -> None:
        self.payloads.extend(_jpeg(image) for image in images)

    def __call__(self, url: str) -> bytes:
        self.urls.append(url)
        index = min(len(self.urls) - 1, len(self.payloads) - 1)
        return self.payloads[index]


class _Engine:
    """A VLM double that records prompts and returns one forced choice."""

    def __init__(self, decision: str) -> None:
        self.decision = decision
        self.calls: list[str] = []
        self.prefer_calls: list[str | None] = []

    def analyze_frame(
        self,
        frame,
        prompt: str,
        *,
        mode: str = "on_demand",
        prefer_provider: str | None = None,
    ):
        self.calls.append(prompt)
        self.prefer_calls.append(prefer_provider)
        return SimpleNamespace(
            description=self.decision,
            captured_at="2026-01-01T00:00:00+00:00",
            model="stub-vlm",
            size=frame.size,
        )


class _Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _config(**overrides) -> DoorWatchConfig:
    values = dict(
        enabled=True,
        snapshot_url="http://192.168.1.30:8080/snapshot",
        # Right half of the frame: left-side motion must be ignored.
        roi=(0.5, 0.0, 0.5, 1.0),
        poll_interval_seconds=0.0,
        motion_threshold=32,
        motion_ratio=0.01,
        debounce_seconds=0.0,
        cooldown_seconds=10.0,
    )
    values.update(overrides)
    return DoorWatchConfig(**values)


def _watch(
    images: list[np.ndarray],
    decision: str = "ENTER",
    **overrides,
) -> tuple[DoorWatch, _Engine, list[str], _Fetcher]:
    engine = _Engine(decision)
    fetcher = _Fetcher(images)
    spoken: list[str] = []

    def speak(text: str, priority: int = 0) -> bool:
        spoken.append(text)
        return True

    watch = DoorWatch(
        engine,
        config=_config(**overrides),
        fetcher=fetcher,
        clock=_Clock(),
        speaker=speak,
    )
    return watch, engine, spoken, fetcher


def test_motion_outside_the_door_roi_never_calls_the_vlm() -> None:
    watch, engine, spoken, _ = _watch(
        [_image(), _image((10, 30, 40, 80))],
    )

    watch.process_once()  # baseline
    watch.process_once()  # movement on the left, outside the ROI

    assert engine.calls == []
    assert spoken == []


def test_same_track_crossing_triggers_a_welcome_greeting() -> None:
    images = _crossing_images("ENTER")
    watch, engine, spoken, fetcher = _watch(images)

    for _ in images:
        assert watch.process_once() in (True, False)

    assert len(engine.calls) == 1
    assert "ENTER" in engine.calls[0]
    assert "EXIT" in engine.calls[0]
    assert "NONE" in engine.calls[0]
    assert "provisional" not in engine.calls[0]
    assert spoken == ["Hello. Welcome back. It is good to see you."]
    assert fetcher.urls
    assert set(fetcher.urls) == {SNAPSHOT_URL}
    assert not any("192.168.1.32" in url for url in fetcher.urls)

    status = watch.status()
    event = status["last_event"]
    assert event["kind"] == "enter"
    assert event["message"] == spoken[0]
    assert status["last_crossing"]["direction"] == "ENTER"
    assert status["vlm_verifications"][-1]["agreement"] is True


def test_vlm_prompt_stays_independent_of_tracker_direction() -> None:
    images = _crossing_images("ENTER")
    watch, engine, _, _ = _watch(images)

    for _ in images:
        watch.process_once()

    assert engine.calls == [watch.config.prompt]
    assert "Motion tracker" not in engine.calls[0]


@pytest.mark.parametrize(
    ("decision", "candidate", "expected"),
    [
        ("EXIT", "EXIT", "Goodbye. Take care, and see you soon."),
        ("NONE", "ENTER", None),
        ("UNCERTAIN", "ENTER", None),
        ("a person walks through the door", "ENTER", None),
    ],
)
def test_only_a_matching_confident_choice_creates_a_greeting(
    decision: str, candidate: str, expected: str | None
) -> None:
    images = _crossing_images(candidate)
    watch, engine, spoken, _ = _watch(images, decision=decision)

    for _ in images:
        watch.process_once()

    assert len(engine.calls) == 1
    if expected is None:
        assert spoken == []
        assert watch.status()["last_event"] is None
        assert watch.status()["vlm_verifications"][-1]["agreement"] is False
    else:
        assert spoken == [expected]
        assert watch.status()["last_event"]["message"] == expected
        assert watch.status()["vlm_verifications"][-1]["agreement"] is True


def test_cooldown_suppresses_repeated_greetings() -> None:
    first = _crossing_images("ENTER")
    watch, engine, spoken, fetcher = _watch(
        first,
        decision="ENTER",
        cooldown_seconds=10.0,
        candidate_rearm_seconds=0.0,
    )
    clock = watch._clock
    assert clock is not None

    for _ in first:
        watch.process_once()
        clock.advance(0.1)

    assert len(engine.calls) == 1
    assert len(spoken) == 1

    clock.advance(1.0)
    fetcher.extend(_crossing_images("ENTER"))
    for _ in range(6):
        watch.process_once()
        clock.advance(0.1)

    assert len(engine.calls) == 1  # same-direction crossing inside cooldown
    assert len(spoken) == 1

    clock.advance(10.0)
    fetcher.extend(_crossing_images("ENTER"))
    for _ in range(6):
        watch.process_once()
        clock.advance(0.1)

    assert len(engine.calls) == 2
    assert len(spoken) == 2


def test_multiple_motion_candidates_still_produce_one_verified_greeting() -> None:
    images = _two_track_crossing_images("ENTER")
    watch, engine, spoken, _ = _watch(
        images,
        decision="ENTER",
        candidate_rearm_seconds=0.0,
    )

    for _ in images:
        watch.process_once()

    assert len(engine.calls) == 1
    assert spoken == ["Hello. Welcome back. It is good to see you."]
    assert len(watch.status()["vlm_verifications"]) == 1


def test_roi_updates_are_clamped_to_the_frame() -> None:
    watch, _, _, _ = _watch([_image()])

    watch.set_roi((-0.2, 0.1, 1.5, 0.9))

    assert watch.status()["roi"] == (0.0, 0.1, 1.0, 0.9)


def test_door_watch_settings_load_from_toml_table() -> None:
    settings = _apply_tables(
        Settings(),
        {
            "door_watch": {
                "enabled": True,
                "snapshot_url": "http://192.168.1.30:8080/snapshot",
                "roi": [0.2, 0.1, 0.6, 0.7],
                "cooldown_seconds": 12.5,
                "entry_message": "Welcome home.",
            }
        },
    )

    assert settings.door_watch.enabled is True
    assert settings.door_watch.roi == (0.2, 0.1, 0.6, 0.7)
    assert settings.door_watch.cooldown_seconds == 12.5
    assert settings.door_watch.entry_message == "Welcome home."


def test_door_watch_routes_verified_crossings_to_the_fast_provider() -> None:
    images = _crossing_images("ENTER")
    watch, engine, spoken, _ = _watch(
        images,
        prefer_provider="ollama-door-vision",
    )

    for _ in images:
        watch.process_once()

    assert spoken == ["Hello. Welcome back. It is good to see you."]
    assert engine.prefer_calls == ["ollama-door-vision"]


def test_neon_exposes_door_watch_controls_and_prompt() -> None:
    server = SERVER.read_text(encoding="utf-8")
    html = INDEX.read_text(encoding="utf-8")

    assert "/api/door-watch/status" in server
    assert "/api/door-watch/start" in server
    assert "/api/door-watch/roi" in server
    assert 'id="doorWatchStartBtn"' in html
    assert 'id="doorWatchStopBtn"' in html
    assert 'id="doorWatchResult"' in html
    assert 'id="doorWatchRoiX"' in html
    assert "pollDoorWatchStatus" in html
    assert "doorWatchLastRoi" in html
    assert "/api/door-watch/snapshot" in server
    assert 'id="doorWatchRoiImage"' in html
    assert 'id="doorWatchRoiOverlay"' in html
    assert DOOR_WATCH_PROMPT.startswith("Inside room camera facing door")
    assert len(DOOR_WATCH_PROMPT) < 250


def test_neon_door_roi_overlay_preserves_visible_feed_and_normalized_geometry() -> None:
    html = INDEX.read_text(encoding="utf-8")

    assert ".door-watch-frame { position: relative; width: 100%; aspect-ratio: 4 / 3;" in html
    assert (
        ".door-watch-frame img { position: absolute; inset: 0; display: block; "
        "width: 100%; height: 100%; object-fit: fill; }"
    ) in html
    assert 'id="doorWatchRoiX" min="0" max="1" step="0.01"' in html
    assert 'id="doorWatchRoiY" min="0" max="1" step="0.01"' in html
    assert 'id="doorWatchRoiW" min="0.01" max="1" step="0.01"' in html
    assert 'id="doorWatchRoiH" min="0.01" max="1" step="0.01"' in html
    assert 'overlay.style.left = (Number(values[0]) * 100) + "%";' in html
    assert 'overlay.style.top = (Number(values[1]) * 100) + "%";' in html
    assert 'overlay.style.width = (Number(values[2]) * 100) + "%";' in html
    assert 'overlay.style.height = (Number(values[3]) * 100) + "%";' in html
    assert "const editing = [\"X\", \"Y\", \"W\", \"H\"].some(suffix =>" in html
    assert "syncDoorWatchFrameRatio(roiImage);" in html
    assert "document.activeElement === visionEl(\"doorWatchRoi\" + suffix)" in html


def test_neon_window_wires_the_speaker_and_starts_the_watcher() -> None:
    window = WINDOW.read_text(encoding="utf-8")

    assert "door_watch.set_speaker" in window
    assert "door_watch.start()" in window


class _SequenceEngine:
    """VLM double returning a scripted sequence of descriptions."""

    def __init__(self, decisions: list[str]) -> None:
        self.decisions = list(decisions)
        self.calls: list[str] = []

    def analyze_frame(
        self,
        frame,
        prompt: str,
        *,
        mode: str = "on_demand",
        prefer_provider: str | None = None,
    ):
        index = min(len(self.calls), len(self.decisions) - 1)
        description = self.decisions[index]
        self.calls.append(description)
        return SimpleNamespace(
            description=description,
            captured_at="2026-01-01T00:00:00+00:00",
            model="stub-vlm",
            size=frame.size,
        )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Someone is entering the room", "ENTER"),
        ("THE PERSON CAME IN", "ENTER"),
        ("A person leaves through the door", "EXIT"),
        ("He went out", "EXIT"),
        ("No one crossed", "NONE"),
        ("I am uncertain", "UNCERTAIN"),
        ("a person walks through the door", ""),
    ],
)
def test_decision_parser_accepts_bound_choices_and_sentences(
    text: str, expected: str
) -> None:
    assert parse_decision(text) == expected


def test_brief_crossing_still_greets_after_the_candidate_stops() -> None:
    images = _crossing_images("ENTER") + [_image(), _image(), _image()]
    watch, engine, spoken, _ = _watch(
        images,
        debounce_seconds=1.0,
        candidate_rearm_seconds=0.0,
    )
    clock = watch._clock
    assert clock is not None

    for _ in images:
        watch.process_once()
        clock.advance(0.2)

    assert len(engine.calls) == 1
    assert spoken == ["Hello. Welcome back. It is good to see you."]


def test_opposite_direction_can_greet_inside_the_same_direction_cooldown() -> None:
    images = _crossing_images("ENTER") + _crossing_images("EXIT")
    engine = _SequenceEngine(["ENTER", "EXIT"])
    spoken: list[str] = []

    def speak(text: str, priority: int = 0) -> bool:
        spoken.append(text)
        return True

    clock = _Clock()
    watch = DoorWatch(
        engine,
        config=_config(
            debounce_seconds=0.0,
            cooldown_seconds=10.0,
            direction_cooldown_seconds=1.0,
            vlm_retries=0,
            candidate_rearm_seconds=0.0,
        ),
        fetcher=_Fetcher(images),
        clock=clock,
        speaker=speak,
    )

    for _ in range(6):
        watch.process_once()
        clock.advance(0.1)
    clock.advance(1.0)
    for _ in range(6):
        watch.process_once()
        clock.advance(0.1)

    assert engine.calls == ["ENTER", "EXIT"]
    assert spoken == [
        "Hello. Welcome back. It is good to see you.",
        "Goodbye. Take care, and see you soon.",
    ]


def test_malformed_vlm_reply_is_retried_once() -> None:
    images = _crossing_images("ENTER")
    engine = _SequenceEngine(["", "ENTER"])
    watch = DoorWatch(
        engine,
        config=_config(vlm_retries=1),
        fetcher=_Fetcher(images),
        clock=_Clock(),
        speaker=lambda text, priority=0: True,
    )

    for _ in images:
        watch.process_once()

    assert len(engine.calls) == 2
    assert watch.status()["last_decision"] == "ENTER"


def test_status_reports_watch_health_and_real_tracking_state() -> None:
    images = _crossing_images("ENTER")
    watch, _, _, _ = _watch(images)

    for _ in images:
        watch.process_once()
    status = watch.status()

    assert status["last_snapshot_ok"] is not None
    assert status["last_vlm_ok"] is not None
    assert status["consecutive_failures"] == 0
    assert status["warmup_ok"] is False
    assert status["buffer_frames"] >= 1
    assert status["crossing_line"]["inside_side"] == "left"
    assert status["last_crossing"]["direction"] == "ENTER"
    assert status["last_crossing"]["from_side"] == "outside"
    assert status["last_crossing"]["to_side"] == "inside"
    assert status["vlm_verifications"][-1]["agreement"] is True
    assert "identity" not in str(status).lower()
    assert "face" not in str(status).lower()


def test_status_does_not_block_while_the_vlm_is_thinking() -> None:
    images = _crossing_images("ENTER")
    watch, _, _, _ = _watch(images)
    entered = threading.Event()
    release = threading.Event()

    class _BlockingEngine:
        def analyze_frame(
            self,
            frame,
            prompt: str,
            *,
            mode: str = "on_demand",
            prefer_provider: str | None = None,
        ):
            entered.set()
            assert release.wait(5.0)
            return SimpleNamespace(
                description="ENTER",
                captured_at="2026-01-01T00:00:00+00:00",
                model="stub-vlm",
                size=frame.size,
            )

    watch._engine = _BlockingEngine()

    def run_cycles() -> None:
        for _ in images:
            watch.process_once()  # crossing -> VLM on the final cycle

    worker = threading.Thread(target=run_cycles, daemon=True)
    worker.start()
    assert entered.wait(5.0)

    result: dict[str, object] = {}
    reader = threading.Thread(target=lambda: result.update(watch.status()), daemon=True)
    reader.start()
    reader.join(timeout=1.0)
    release.set()
    worker.join(timeout=5.0)

    assert not reader.is_alive(), "health status blocked behind VLM inference"
    assert not worker.is_alive()
    assert result.get("ok") is True


def test_warmup_posts_to_the_local_ollama_endpoint() -> None:
    watch, _, _, _ = _watch(
        [_image()],
        warmup_url="http://127.0.0.1:11434/api/generate",
        warmup_model="qwen3-vl:4b",
    )
    captured: list[tuple[object, float | None]] = []

    class _Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        captured.append((request, timeout))
        return _Response()

    with mock.patch("alan.vision.door_watch.urllib.request.urlopen", fake_urlopen):
        assert watch.warmup() is True

    assert len(captured) == 2
    text_request, text_timeout = captured[0]
    text_payload = json.loads(text_request.data.decode("utf-8"))  # type: ignore[union-attr]
    assert text_request.full_url == "http://127.0.0.1:11434/api/generate"  # type: ignore[union-attr]
    assert text_payload["model"] == "qwen3-vl:4b"
    assert text_payload["stream"] is False
    assert text_payload["think"] is False
    assert text_payload["options"]["num_predict"] == 1
    assert text_timeout == 30.0

    image_request, image_timeout = captured[1]
    image_payload = json.loads(image_request.data.decode("utf-8"))  # type: ignore[union-attr]
    assert image_request.full_url == "http://127.0.0.1:11434/api/chat"  # type: ignore[union-attr]
    assert image_payload["model"] == "qwen3-vl:4b"
    assert image_payload["stream"] is False
    assert image_payload["think"] is False
    assert image_payload["messages"][0]["images"]
    assert image_payload["options"]["num_predict"] == 1
    assert image_timeout == 90.0


def test_residency_check_uses_the_same_ollama_server() -> None:
    assert (
        _warmup_ps_url("http://127.0.0.1:11434/api/generate")
        == "http://127.0.0.1:11434/api/ps"
    )
    assert (
        _warmup_ps_url("http://127.0.0.1:11434/api/chat")
        == "http://127.0.0.1:11434/api/ps"
    )


def _patch_ollama(models: list[dict[str, str]]):
    calls: list[str] = []

    class _Response:
        status = 200

        def __init__(self, body: str) -> None:
            self._body = body.encode("utf-8")

        def read(self, _limit: int) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        if request.full_url.endswith("/api/ps"):
            return _Response(json.dumps({"models": models}))
        return _Response("{}")

    return mock.patch(
        "alan.vision.door_watch.urllib.request.urlopen", fake_urlopen
    ), calls


def test_idle_refresh_reloads_the_door_model_after_eviction() -> None:
    watch, _, _, _ = _watch(
        [_image()],
        warmup_model="qwen3-vl:4b",
        warmup_recheck_seconds=1.0,
    )
    watch._warmup_ok = True
    patcher, calls = _patch_ollama([])

    with patcher:
        assert watch._refresh_residency_if_needed() is True

    assert calls[0] == "http://127.0.0.1:11434/api/ps"
    assert calls[1:] == [
        "http://127.0.0.1:11434/api/generate",
        "http://127.0.0.1:11434/api/chat",
    ]
    assert watch._warmup_ok is True


def test_idle_refresh_does_not_evict_a_foreign_model() -> None:
    watch, _, _, _ = _watch(
        [_image()],
        warmup_model="qwen3-vl:4b",
        warmup_recheck_seconds=1.0,
    )
    watch._warmup_ok = True
    patcher, calls = _patch_ollama([{"name": "qwen3.5:4b"}])

    with patcher:
        assert watch._refresh_residency_if_needed() is False

    assert calls == ["http://127.0.0.1:11434/api/ps"]


def test_idle_refresh_skips_when_the_door_model_is_resident() -> None:
    watch, _, _, _ = _watch(
        [_image()],
        warmup_model="qwen3-vl:4b",
        warmup_recheck_seconds=1.0,
    )
    watch._warmup_ok = True
    patcher, calls = _patch_ollama([{"name": "qwen3-vl:4b"}])

    with patcher:
        assert watch._refresh_residency_if_needed() is False

    assert calls == ["http://127.0.0.1:11434/api/ps"]


def test_shipped_vision_settings_use_benchmarked_non_thinking_model() -> None:
    settings = Settings()

    assert settings.ollama_vision.model == "qwen3.5:4b"
    assert settings.ollama_vision.model_capabilities["qwen3.5:4b"] == ("vision",)
    assert settings.ollama_vision.max_tokens == 32
    # The 4B chat/vision model must not hold the single resident-model slot;
    # Door Watch owns it with the 2B model and restores it after 4B use.
    assert settings.ollama.keep_alive == "0"
    assert settings.ollama_vision.keep_alive == "0"
    assert settings.door_watch.prefer_provider == "ollama-door-vision"
    assert settings.door_watch.warmup_model == "qwen3.5:2b-q4_K_M"
    assert settings.door_watch.warmup_recheck_seconds == 30.0
    assert settings.door_watch.max_decision_age_seconds == 5.0
    assert settings.door_watch.crossing_line_position == 0.70
    assert settings.door_watch.crossing_inside_side == "left"
    assert settings.door_watch.candidate_max_distance == 0.45
    assert settings.door_watch.candidate_rearm_seconds == 3.0


def test_shipped_crossing_line_matches_samsung_replay_calibration() -> None:
    door = Settings().door_watch

    assert door.crossing_line_position == 0.70
    assert door.crossing_line_start == 0.20
    assert door.crossing_line_end == 0.90
    assert door.crossing_line_tolerance == 0.04
    assert door.candidate_min_side_samples == 2


def test_dedicated_vision_provider_bounds_its_output_tokens() -> None:
    provider = _construct("ollama-vision", Settings())

    assert provider.name == "ollama-vision"
    assert provider.max_tokens == 32


def test_status_reports_stage_timings_after_a_greeting() -> None:
    images = _crossing_images("ENTER")
    watch, _, spoken, _ = _watch(images)

    for _ in images:
        watch.process_once()

    assert spoken
    timings = watch.status()["last_timings"]
    assert set(("snapshot_ms", "motion_ms", "stitch_ms", "vlm_ms", "cycle_ms")) <= set(
        timings
    )
    assert all(value >= 0.0 for value in timings.values())


def test_cached_snapshot_source_avoids_a_second_phone_connection() -> None:
    images = _crossing_images("ENTER")
    watch, _, spoken, fetcher = _watch(images)
    # The first frame misses the shared cache; every later frame, including the
    # extra after-crossing frame, comes from CameraManager instead of the phone.
    cached = iter([None, *images[1:], images[-1]])
    watch._snapshot_source = lambda url: next(cached)  # type: ignore[method-assign]

    results = [watch.process_once() for _ in images]

    assert True in results
    assert spoken == ["Hello. Welcome back. It is good to see you."]
    assert len(fetcher.urls) == 1


def test_stitched_composite_is_bounded_for_the_cpu_vlm() -> None:
    frame = stitch_frames([_encode_frame(_image()) for _ in range(3)])

    assert frame.size == (480, 120)  # three 160x120 frames, unchanged small case


def test_stitched_composite_caps_large_frames_for_the_fast_vlm() -> None:
    large = cv2.resize(_image(), (1600, 1200), interpolation=cv2.INTER_NEAREST)
    frame = stitch_frames([_encode_frame(large) for _ in range(3)])

    assert frame.size[1] == 160
    assert frame.size[0] < 3 * 1600


def test_door_watch_status_exposes_the_fast_vlm_wiring() -> None:
    watch, _, _, _ = _watch([_image()])

    status = watch.status()
    assert status["prefer_provider"] == "ollama-door-vision"
    assert status["warmup_model"] == "qwen3.5:2b-q4_K_M"


def test_slow_vlm_decision_is_not_a_stale_greeting() -> None:
    images = _crossing_images("ENTER")
    watch, engine, spoken, _ = _watch(images, max_decision_age_seconds=0.01)
    analyze = engine.analyze_frame

    def slow_analyze(
        frame,
        prompt: str,
        *,
        mode: str = "on_demand",
        prefer_provider: str | None = None,
    ):
        time.sleep(0.05)
        return analyze(
            frame, prompt, mode=mode, prefer_provider=prefer_provider
        )

    engine.analyze_frame = slow_analyze  # type: ignore[method-assign]
    for _ in images:
        watch.process_once()

    assert spoken == []
    assert "Decision discarded" in (watch.status()["last_error"] or "")


def test_greeting_dispatch_delay_is_reported() -> None:
    images = _crossing_images("ENTER")
    watch, _, _, _ = _watch(images)

    def slow_speak(text: str, priority: int = 0) -> bool:
        time.sleep(0.02)
        return True

    watch.set_speaker(slow_speak)
    for _ in images:
        watch.process_once()

    assert watch.status()["last_timings"]["greeting_ms"] >= 15.0


def test_failed_speech_is_not_reported_as_a_spoken_greeting() -> None:
    images = _crossing_images("ENTER")
    watch = DoorWatch(
        _Engine("ENTER"),
        config=_config(),
        fetcher=_Fetcher(images),
        clock=_Clock(),
        speaker=lambda text, priority=0: False,
    )

    for _ in images:
        watch.process_once()

    event = watch.status()["last_event"]
    assert event is not None
    assert event["speech_ok"] is False


def test_successful_speech_clears_a_stale_tts_error() -> None:
    clock = _Clock()
    first = _crossing_images("ENTER")
    watch = DoorWatch(
        _Engine("ENTER"),
        config=_config(
            cooldown_seconds=0.0,
            direction_cooldown_seconds=0.0,
            candidate_rearm_seconds=0.0,
        ),
        fetcher=_Fetcher(first),
        clock=clock,
        speaker=lambda text, priority=0: False,
    )

    for _ in first:
        watch.process_once()
    assert "TTS refused" in str(watch.status()["last_error"])

    watch.set_speaker(lambda text, priority=0: True)
    clock.advance(1.0)
    watch._fetcher.extend(_crossing_images("ENTER"))  # type: ignore[attr-defined]

    results = [watch.process_once() for _ in range(6)]
    assert True in results
    status = watch.status()
    assert status["last_error"] is None
    assert status["last_event"] is not None
    assert status["last_event"]["speech_ok"] is True


def test_successful_speech_clears_a_stale_decision_error() -> None:
    images = _crossing_images("ENTER")
    watch = DoorWatch(
        _Engine("ENTER"),
        config=_config(cooldown_seconds=0.0, direction_cooldown_seconds=0.0),
        fetcher=_Fetcher(images),
        clock=_Clock(),
        speaker=lambda text, priority=0: True,
    )

    watch._last_error = "Decision discarded: 6.2s exceeded freshness limit"
    results = [watch.process_once() for _ in images]

    assert True in results
    status = watch.status()
    assert status["last_error"] is None
    assert status["last_event"] is not None
    assert status["last_event"]["speech_ok"] is True


def test_roi_change_during_vlm_discards_the_stale_greeting() -> None:
    images = _crossing_images("ENTER")
    watch, _, _, _ = _watch(images)
    entered = threading.Event()
    release = threading.Event()

    class _StaleEngine:
        def analyze_frame(
            self,
            frame,
            prompt: str,
            *,
            mode: str = "on_demand",
            prefer_provider: str | None = None,
        ):
            entered.set()
            assert release.wait(5.0)
            # The user moved the ROI while inference was in flight. Its answer
            # describes the old region and must never become a greeting.
            watch.set_roi((0.0, 0.0, 1.0, 1.0))
            return SimpleNamespace(
                description="ENTER",
                captured_at="2026-01-01T00:00:00+00:00",
                model="stub-vlm",
                size=frame.size,
            )

    watch._engine = _StaleEngine()

    def run_cycles() -> None:
        for _ in images:
            watch.process_once()  # crossing -> stale VLM answer

    worker = threading.Thread(target=run_cycles, daemon=True)
    worker.start()
    assert entered.wait(5.0)
    release.set()
    worker.join(timeout=5.0)

    assert not worker.is_alive()
    assert watch.status()["last_event"] is None


def test_camera_failure_then_recovery_keeps_watching() -> None:
    class _FailThenFetcher:
        def __init__(self, images: list[np.ndarray]) -> None:
            self.payloads = [_jpeg(image) for image in images]
            self.calls = 0

        def __call__(self, url: str) -> bytes:
            self.calls += 1
            if self.calls == 1:
                raise OSError("camera temporarily unavailable")
            index = min(self.calls - 2, len(self.payloads) - 1)
            return self.payloads[index]

    spoken: list[str] = []
    images = _crossing_images("ENTER")
    watch = DoorWatch(
        _Engine("ENTER"),
        config=_config(),
        fetcher=_FailThenFetcher(images),
        clock=_Clock(),
        speaker=lambda text, priority=0: bool(spoken.append(text) or True),
    )

    assert watch.process_once() is False
    assert watch.status()["consecutive_failures"] == 1
    for _ in images:
        watch.process_once()  # fresh baseline and a full crossing after recovery

    assert spoken == ["Hello. Welcome back. It is good to see you."]
    assert watch.status()["consecutive_failures"] == 0


def test_background_loop_keeps_processing_crossings() -> None:
    watch, _, spoken, _ = _watch(
        _crossing_images("ENTER"),
        poll_interval_seconds=0.01,
    )
    # The loop's warm-up is a live Ollama call; this test exercises only the
    # continuous observation loop.
    watch.warmup = lambda: True  # type: ignore[method-assign]

    assert watch.start() is True
    deadline = time.monotonic() + 2.0
    while not spoken and time.monotonic() < deadline:
        time.sleep(0.01)
    watch.stop()

    assert not watch.is_running()
    assert spoken == ["Hello. Welcome back. It is good to see you."]


def test_vlm_verification_history_is_bounded() -> None:
    watch, _, _, _ = _watch([_image()])
    for index in range(50):
        watch._record_verification(
            {
                "candidate_direction": "ENTER",
                "vlm_decision": "ENTER",
                "agreement": True,
                "confidence": 0.5,
                "track_id": index,
            }
        )

    history = watch.status()["vlm_verifications"]

    assert len(history) == 20
    assert history[0]["track_id"] == 30
    assert history[-1]["track_id"] == 49


def test_new_door_watch_settings_load_from_toml_table() -> None:
    settings = _apply_tables(
        Settings(),
        {
            "door_watch": {
                "buffer_seconds": 4.0,
                "vlm_retries": 2,
                "direction_cooldown_seconds": 3.0,
                "warmup_model": "qwen3-vl:4b",
                "prefer_provider": "ollama-vision",
            }
        },
    )

    assert settings.door_watch.buffer_seconds == 4.0
    assert settings.door_watch.vlm_retries == 2
    assert settings.door_watch.direction_cooldown_seconds == 3.0
    assert settings.door_watch.warmup_model == "qwen3-vl:4b"
    assert settings.door_watch.prefer_provider == "ollama-vision"


def test_crossing_tracker_settings_are_clamped_and_mapped_to_runtime() -> None:
    settings = _apply_tables(
        Settings(),
        {
            "door_watch": {
                "crossing_line_orientation": "horizontal",
                "crossing_line_position": 1.5,
                "crossing_line_start": -0.2,
                "crossing_line_end": 0.4,
                "crossing_line_tolerance": 2.0,
                "crossing_inside_side": "bottom",
                "candidate_max_distance": 0.0,
                "candidate_max_misses": -1,
                "candidate_history": 1,
                "candidate_min_side_samples": 0,
                "candidate_min_travel": 0.0,
                "candidate_rearm_seconds": -3.0,
                "candidate_min_area": 0.0,
                "candidate_max_area": 0.00005,
                "candidate_max_count": 0,
            }
        },
    )
    door = settings.door_watch

    assert door.crossing_line_orientation == "horizontal"
    assert door.crossing_line_position == 0.99
    assert door.crossing_line_start == 0.0
    assert door.crossing_line_end == 0.4
    assert door.crossing_line_tolerance == 0.45
    assert door.crossing_inside_side == "bottom"
    assert door.candidate_max_distance == 0.02
    assert door.candidate_max_misses == 0
    assert door.candidate_history == 2
    assert door.candidate_min_side_samples == 1
    assert door.candidate_min_travel == 0.01
    assert door.candidate_rearm_seconds == 0.0
    assert door.candidate_min_area == 0.0001
    assert door.candidate_max_area == 0.0001
    assert door.candidate_max_count == 1

    config = DoorWatchConfig.from_settings(door)
    assert config.crossing_line_orientation == "horizontal"
    assert config.crossing_line_position == 0.99
    assert config.crossing_inside_side == "bottom"
    assert config.candidate_max_distance == 0.02
    assert config.candidate_rearm_seconds == 0.0
    assert config.candidate_max_area == 0.0001

    watch, _, _, _ = _watch([_image()])
    watch.config = config
    assert watch.status()["crossing_line"]["orientation"] == "horizontal"
    assert watch.status()["crossing_line"]["inside_side"] == "bottom"
