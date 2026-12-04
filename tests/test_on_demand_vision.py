"""Focused tests for on-demand Ollama vision wiring."""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest

from alan.camera.manager import Frame
from alan.config import PROVIDER_NAMES, Settings, load_settings
from alan.core.orchestrator import Orchestrator, _CAPABILITY_HANDLERS
from alan.core.planner import HeuristicPlanner
from alan.interfaces.model import ModelCategory, as_model_provider
from alan.llm import _construct
from alan.models.capability_manager import CapabilityManager
from alan.models.model_registry import ModelRegistry
from alan.models.provider_registry import ProviderRegistry
from alan.models.router import ModelRouter, RoutingRequest
from alan.tools.vision import VisionTools
from alan.vision.engine import (
    VisionConfig,
    VisionEngine,
    VisionFailure,
    VisionFailureCategory,
)

JPEG = b"\xff\xd8\xff" + b"fake-jpeg-payload"


class _VisionRouter:
    """Minimal router double that records the routing request."""

    def __init__(self, reply="a chair") -> None:
        self.reply = reply
        self.requests: list[object] = []

    def complete(self, messages, system=None, request=None, agent=None):
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return (
            self.reply,
            SimpleNamespace(describe=lambda: "ollama-vision:qwen3-vl:4b"),
            {},
        )


def _frame() -> Frame:
    return Frame(jpeg=JPEG, size=(32, 24), captured_at="2026-01-01T00:00:00Z")


def test_dedicated_vision_provider_is_builtin_local_and_declares_vision() -> None:
    assert "ollama-vision" in PROVIDER_NAMES

    table = Settings().ollama_vision
    assert table.model == "qwen3.5:4b"
    assert "vision" in table.categories
    assert table.model_capabilities["qwen3.5:4b"] == ("vision",)

    provider = _construct("ollama-vision", Settings())
    assert provider.name == "ollama-vision"
    assert as_model_provider(provider).local is True


def test_fast_door_vision_provider_is_builtin_local_and_declares_vision() -> None:
    assert "ollama-door-vision" in PROVIDER_NAMES

    table = Settings().ollama_door_vision
    assert table.model == "qwen3.5:2b-q4_K_M"
    assert "vision" in table.categories
    assert table.model_capabilities["qwen3.5:2b-q4_K_M"] == ("vision",)
    assert table.max_tokens == 32
    assert table.keep_alive == "24h"

    provider = _construct("ollama-door-vision", Settings())
    assert provider.name == "ollama-door-vision"
    assert as_model_provider(provider).local is True


def test_shipped_settings_keep_chat_and_vision_models_separate() -> None:
    settings = load_settings()
    assert settings.ollama.model == "qwen3.5:4b"
    assert settings.ollama_vision.model == "qwen3.5:4b"
    assert settings.ollama_vision.categories == ("vision",)
    assert settings.ollama_door_vision.model == "qwen3.5:2b-q4_K_M"
    assert settings.ollama_door_vision.categories == ("vision",)
    assert settings.vision.prefer_provider == "ollama-vision"
    assert settings.door_watch.prefer_provider == "ollama-door-vision"
    assert settings.door_watch.warmup_model == "qwen3.5:2b-q4_K_M"
    assert settings.vision.sample_interval_seconds == 0.0


@pytest.mark.parametrize(
    "text",
    [
        "Alan, see what's in front of you",
        "look at the camera and tell me what you see",
        "what do you see?",
        "describe what's on the webcam",
    ],
)
def test_explicit_see_requests_plan_one_direct_vision_step(text: str) -> None:
    plan = HeuristicPlanner().plan(text)
    assert [step.action for step in plan.steps] == ["vision.analyze"]
    assert plan.direct_result is True
    assert plan.steps[0].arguments["prompt"]


@pytest.mark.parametrize(
    "text",
    [
        "look at math.js and tell me what it does",
        "see the schedule",
        "what is 2 + 2",
        "look up the docs",
    ],
)
def test_non_camera_look_requests_do_not_trigger_vision(text: str) -> None:
    actions = [step.action for step in HeuristicPlanner().plan(text).steps]
    assert "vision.analyze" not in actions


def test_vision_engine_prefers_the_dedicated_provider() -> None:
    router = _VisionRouter()
    engine = VisionEngine(
        router,
        mock.Mock(),
        config=VisionConfig(
            timeout_seconds=1.0,
            prefer_provider="ollama-vision",
        ),
    )

    observation = engine._analyze_frame(_frame(), "what do you see?", mode="on_demand")

    assert observation.description == "a chair"
    assert len(router.requests) == 1
    assert router.requests[0].prefer == "ollama-vision"


def test_vision_engine_honours_a_per_call_provider_preference() -> None:
    router = _VisionRouter()
    engine = VisionEngine(
        router,
        mock.Mock(),
        config=VisionConfig(
            timeout_seconds=1.0,
            prefer_provider="ollama-vision",
        ),
    )

    engine._analyze_frame(
        _frame(),
        "what do you see?",
        mode="door_watch",
        prefer_provider="ollama-door-vision",
    )

    assert len(router.requests) == 1
    assert router.requests[0].prefer == "ollama-door-vision"


def test_vision_engine_exposes_the_shared_phone_frame_cache() -> None:
    camera = mock.Mock()
    frame = object()
    camera.cached_http_frame.return_value = frame
    engine = VisionEngine(
        _VisionRouter(),
        mock.Mock(),
        config=VisionConfig(timeout_seconds=1.0),
        camera=camera,
    )

    url = "http://192.168.1.30:8080/snapshot"
    assert engine.cached_http_frame(url) is frame
    camera.cached_http_frame.assert_called_once_with(url)


def test_vision_engine_reports_ollama_failure_with_a_fixed_category() -> None:
    router = _VisionRouter(reply=RuntimeError("ollama down"))
    engine = VisionEngine(router, mock.Mock(), config=VisionConfig(timeout_seconds=1.0))

    with pytest.raises(VisionFailure) as caught:
        engine._analyze_frame(_frame(), "what do you see?", mode="on_demand")

    assert caught.value.category == VisionFailureCategory.PROVIDER_FAILURE


def test_vision_tools_do_not_invent_a_description_when_capture_fails() -> None:
    tools = VisionTools(mock.Mock(), mock.Mock())
    tools._vision.is_camera_active = lambda: True
    tools._vision._latest_frame = None
    tools._camera.capture_frame = mock.Mock(side_effect=RuntimeError("camera busy"))

    with pytest.raises(RuntimeError, match="camera busy"):
        tools._analyze("what do you see?")


def test_vision_analyze_tool_timeout_matches_vlm_budget() -> None:
    tools = VisionTools(mock.Mock(), mock.Mock(), timeout_seconds=180.0)

    analyze = next(spec for spec in tools.tools() if spec.name == "vision.analyze")

    assert analyze.timeout == 180.0


def test_dedicated_provider_passes_the_vision_hard_gate() -> None:
    settings = Settings()
    providers = ProviderRegistry([], settings)
    models = ModelRegistry(providers.all(), settings, [])
    capabilities = CapabilityManager(providers.all(), models.all())

    assert capabilities.provider_supports("ollama-vision", ["vision"])
    model = next(
        profile
        for profile in models.by_provider("ollama-vision")
        if profile.model_id == "qwen3.5:4b"
    )
    assert capabilities.model_supports(model.stable_id, ["vision"])

    provider = _construct("ollama-vision", settings)
    with mock.patch.object(provider, "available", return_value=(True, "ready")):
        router = ModelRouter()
        router.add(as_model_provider(provider))
        router.provider_registry = providers
        router.model_registry = models
        router.capability_manager = capabilities
        eligible = router.eligible(
            RoutingRequest(category=ModelCategory.VISION, prefer="ollama-vision")
        )

    assert [candidate.name for candidate in eligible] == ["ollama-vision"]


def test_fast_door_vision_provider_passes_the_vision_hard_gate() -> None:
    settings = Settings()
    providers = ProviderRegistry([], settings)
    models = ModelRegistry(providers.all(), settings, [])
    capabilities = CapabilityManager(providers.all(), models.all())

    assert capabilities.provider_supports("ollama-door-vision", ["vision"])
    model = next(
        profile
        for profile in models.by_provider("ollama-door-vision")
        if profile.model_id == "qwen3.5:2b-q4_K_M"
    )
    assert capabilities.model_supports(model.stable_id, ["vision"])

    provider = _construct("ollama-door-vision", settings)
    with mock.patch.object(provider, "available", return_value=(True, "ready")):
        router = ModelRouter()
        router.add(as_model_provider(provider))
        router.provider_registry = providers
        router.model_registry = models
        router.capability_manager = capabilities
        eligible = router.eligible(
            RoutingRequest(category=ModelCategory.VISION, prefer="ollama-door-vision")
        )

    assert [candidate.name for candidate in eligible] == ["ollama-door-vision"]


def test_orchestrator_maps_vision_tools_and_returns_the_vlm_result_directly() -> None:
    assert _CAPABILITY_HANDLERS["vision.analyze"] == "vision.analyze"
    assert _CAPABILITY_HANDLERS["camera.capture_frame"] == "camera.capture_frame"

    rendered = Orchestrator._render_direct(
        {
            "ok": True,
            "description": "A Rolls-Royce in a garage.",
            "model": "ollama-vision:qwen3-vl:4b",
            "captured_at": "2026-01-01T00:00:00Z",
            "camera": "Iriun Webcam",
            "size": [1280, 720],
            "mode": "on_demand",
        }
    )
    assert rendered == "A Rolls-Royce in a garage."


class _FakeOllamaClient:
    """Records chat kwargs and returns a minimal Ollama-style reply."""

    def __init__(self) -> None:
        self.kwargs: dict | None = None

    def chat(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(message=SimpleNamespace(content="a chair"))


def test_dedicated_vision_provider_disables_thinking() -> None:
    """qwen3-vl's default thinking mode can consume the whole token budget."""
    provider = _construct("ollama-vision", Settings())
    client = _FakeOllamaClient()
    with mock.patch.object(provider, "_get_client", return_value=client):
        assert provider.chat([{"role": "user", "content": "what do you see?"}]) == "a chair"

    assert client.kwargs is not None
    assert client.kwargs.get("think") is False


def test_fast_door_vision_provider_disables_thinking() -> None:
    """Door Watch cannot spend its latency budget on hidden reasoning."""
    provider = _construct("ollama-door-vision", Settings())
    client = _FakeOllamaClient()
    with mock.patch.object(provider, "_get_client", return_value=client):
        provider.chat([{"role": "user", "content": "what do you see?"}])

    assert client.kwargs is not None
    assert client.kwargs.get("think") is False


def test_regular_ollama_chat_does_not_force_thinking_off() -> None:
    provider = _construct("ollama", Settings())
    client = _FakeOllamaClient()
    with mock.patch.object(provider, "_get_client", return_value=client):
        provider.chat([{"role": "user", "content": "hello"}])

    assert client.kwargs is not None
    assert "think" not in client.kwargs
