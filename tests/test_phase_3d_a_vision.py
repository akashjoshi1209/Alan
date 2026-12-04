"""Focused Phase 3D-A vision capability tests.

These are isolated mocks. They prove application-level routing, persistence and
payload handling only; they do not claim that a real provider interpreted an
image.
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from alan import config
from alan import provider_setup
from alan import runtime as runtime_module
from alan.camera.manager import Frame
from alan.config import Settings
from alan.interfaces.model import ModelCategory, ModelProvider
from alan.llm.cloud import _anthropic_content_blocks, _openai_content_blocks
from alan.llm.local import _ollama_messages
from alan.models.ami_state import AmiState
from alan.models.capability_manager import (
    SUPPORTED,
    UNKNOWN,
    CapabilityManager,
    validate_capability_overrides,
)
from alan.models.model_registry import ModelRegistry
from alan.models.provider_registry import (
    PreparedRoutingDecision,
    ProviderRegistry,
    RoutingCandidate,
    _name_hash,
)
from alan.models.routing_intelligence import RoutingIntelligence
from alan.models.router import ModelRouter, NoModelAvailable, RoutingRequest
from alan.models.selection_manager import SelectionManager
from alan.vision.engine import VisionConfig, VisionEngine, VisionFailure, VisionFailureCategory


JPEG = b"\xff\xd8\xff" + b"fake-jpeg-payload"
DATA_URI = "data:image/jpeg;base64," + base64.b64encode(JPEG).decode("ascii")


class _Provider(ModelProvider):
    def __init__(self, name: str, categories: frozenset[ModelCategory]):
        self.name = name
        self.model = "test-model"
        self.categories = categories
        self.calls: list[object] = []

    def chat(self, messages, system=None, images=None):
        self.calls.append(messages)
        return "text reply"

    def stream(self, messages, system=None, images=None):
        self.calls.append(messages)
        yield "text chunk"

    def describe(self) -> str:
        return f"{self.name}:{self.model}"


class ExplicitDeclarationsTest(unittest.TestCase):
    def test_categories_are_normalized_and_never_inferred(self):
        self.assertEqual(config.normalize_categories("VISION, reasoning"), ("vision", "reasoning"))
        self.assertEqual(config.normalize_categories("vision, unknown"), ("vision",))
        self.assertEqual(
            config.normalize_model_capabilities({"qwen3-vl:4b": "not a declaration"}),
            {},
        )

    def test_provider_and_model_registries_agree_on_explicit_vision(self):
        settings = Settings()
        settings.openai.model = "vision-model"
        settings.openai.categories = ("vision",)
        settings.openai.model_capabilities = {"vision-model": ("vision",)}
        declarations = config.provider_declarations(settings)
        self.assertIn("vision", declarations["openai"]["categories"])
        self.assertEqual(declarations["openai"]["model_capabilities"]["vision-model"], ("vision",))

        providers = ProviderRegistry([], settings)
        models = ModelRegistry(providers.all(), settings, [])
        capabilities = CapabilityManager(providers.all(), models.all())
        profile = next(iter(models.all().values()))
        self.assertEqual(profile.capabilities.vision, SUPPORTED)
        self.assertTrue(capabilities.provider_supports("openai", ["vision"]))
        self.assertTrue(capabilities.model_supports(profile.stable_id, ["vision"]))

    def test_model_name_alone_is_unknown(self):
        custom = [
            {
                "name": "qwen-vl",
                "model": "qwen3-vl:4b",
                "base_url": "http://127.0.0.1:11434/v1",
            }
        ]
        providers = ProviderRegistry(custom)
        models = ModelRegistry(providers.all(), None, custom)
        capabilities = CapabilityManager(providers.all(), models.all())
        profile = next(iter(models.all().values()))
        self.assertEqual(profile.capabilities.vision, UNKNOWN)
        self.assertEqual(capabilities.provider_capability("qwen-vl", "vision"), UNKNOWN)
        self.assertFalse(capabilities.model_supports(profile.stable_id, ["vision"]))

    def test_override_validation_rejects_invalid_tri_state(self):
        with self.assertRaises(ValueError):
            validate_capability_overrides({"m1": {"vision": "supported-ish"}})
        with self.assertRaises(ValueError):
            validate_capability_overrides({"m1": {"image_understanding": "supported"}})
        self.assertEqual(
            validate_capability_overrides({"m1": {"vision": "unsupported"}}),
            {"m1": {"vision": "unsupported"}},
        )

    def test_ami_state_round_trip_preserves_explicit_override(self):
        state = AmiState(capability_overrides={"m1": {"vision": SUPPORTED}})
        self.assertEqual(AmiState.from_dict(state.to_dict()).capability_overrides, state.capability_overrides)


class ProviderSetupVisionTest(unittest.TestCase):
    def test_parse_reads_only_explicit_declarations(self):
        text = (
            'add provider https://vision.example/v1 model vision-model '
            'categories=vision model_capabilities={"vision-model": ["vision"]}'
        )
        cand = provider_setup._parse(text, "sk-test")
        self.assertEqual(cand.categories, ("vision",))
        self.assertEqual(cand.model_capabilities["vision-model"], ("vision",))

    def test_parse_ignores_vision_like_model_names(self):
        cand = provider_setup._parse("add provider model qwen3-vl:4b", "sk-test")
        self.assertEqual(cand.categories, ())
        self.assertEqual(cand.model_capabilities, {})

    def test_save_persists_explicit_declarations(self):
        cand = provider_setup.Candidate(
            provider="vision-provider",
            base_url="https://vision.example/v1",
            api_key="sk-test",
            model="vision-model",
            categories=("vision",),
            model_capabilities={"vision-model": ("vision",)},
        )
        with mock.patch.object(provider_setup, "load_custom_providers", return_value=[]), \
             mock.patch.object(provider_setup, "save_custom_providers") as save:
            result = provider_setup._save(cand)
        self.assertTrue(result["ok"])
        saved = save.call_args.args[0][0]
        self.assertEqual(saved["categories"], ["vision"])
        self.assertEqual(saved["model_capabilities"], {"vision-model": ["vision"]})

    def test_load_normalizes_persisted_declarations(self):
        payload = [
            {
                "name": "vision-provider",
                "model": "vision-model",
                "categories": [" VISION ", "bogus"],
                "model_capabilities": {"vision-model": [" vision ", "unknown"]},
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "custom_providers.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with mock.patch.object(config, "CUSTOM_PROVIDERS_FILE", path):
                loaded = config.load_custom_providers()
        self.assertEqual(loaded[0]["categories"], ["vision"])
        self.assertEqual(loaded[0]["model_capabilities"], {"vision-model": ["vision"]})


class _AMIHarness:
    def __init__(self, *, categories=(), model_capabilities=None):
        self.custom = [
            {
                "name": "vision-provider",
                "model": "vision-model",
                "base_url": "http://127.0.0.1:11434/v1",
                "categories": list(categories),
                "model_capabilities": model_capabilities or {},
            }
        ]
        env = config._custom_provider_env("vision-provider")
        self.env_patch = mock.patch.dict(os.environ, {env: "dummy-local-key"}, clear=False)
        self.env_patch.start()
        self.providers = ProviderRegistry(self.custom)
        self.models = ModelRegistry(self.providers.all(), None, self.custom)
        self.capabilities = CapabilityManager(self.providers.all(), self.models.all())
        self.selection = SelectionManager(self.providers.all(), self.models.all())
        self.routing = RoutingIntelligence(
            self.providers, self.models, self.capabilities, self.selection, mock.Mock()
        )

    def close(self):
        self.env_patch.stop()

    def resolve(self, category=ModelCategory.VISION):
        return self.routing.resolve_once(
            trace_id="trace",
            category=category,
            complexity=1,
            local_only=False,
            allow_remote=True,
            max_cost=None,
        )


class VisionRoutingTest(unittest.TestCase):
    def make_routing(self, *, categories=(), model_capabilities=None):
        harness = _AMIHarness(categories=categories, model_capabilities=model_capabilities)
        self.addCleanup(harness.close)
        return harness

    def test_vision_requires_both_provider_and_model_declarations(self):
        provider_only = self.make_routing(categories=("vision",))
        self.assertIsNone(provider_only.resolve().winner)

        model_only = self.make_routing(model_capabilities={"vision-model": ("vision",)})
        self.assertIsNone(model_only.resolve().winner)

        both = self.make_routing(
            categories=("vision",),
            model_capabilities={"vision-model": ("vision",)},
        )
        decision = both.resolve()
        self.assertIsNotNone(decision.winner)
        self.assertEqual(decision.eligible_candidates, (decision.winner,))

    def test_unknown_is_not_supported(self):
        harness = self.make_routing()
        decision = harness.resolve()
        self.assertIsNone(decision.winner)
        self.assertIn("No eligible model", decision.explanation)

    def test_non_vision_compatibility_is_unchanged(self):
        harness = self.make_routing()
        self.assertIsNotNone(harness.resolve(ModelCategory.GENERAL).winner)


class RouterExecutionGateTest(unittest.TestCase):
    def test_eligible_hard_filters_vision(self):
        text = _Provider("text", frozenset({ModelCategory.GENERAL}))
        vision = _Provider("vision", frozenset({ModelCategory.VISION}))
        router = ModelRouter([text, vision])
        request = RoutingRequest(category=ModelCategory.VISION)
        self.assertEqual(router.eligible(request), [vision])

    def test_route_rejects_without_fallback(self):
        text = _Provider("text", frozenset({ModelCategory.GENERAL}))
        router = ModelRouter([text])
        with self.assertRaises(NoModelAvailable):
            router.route(RoutingRequest(category=ModelCategory.VISION))
        self.assertEqual(text.calls, [])

    def test_prepared_vision_decision_cannot_bypass_execution_gate(self):
        text = _Provider("text", frozenset({ModelCategory.GENERAL}))
        router = ModelRouter([text])
        candidate = RoutingCandidate(
            provider_id="text",
            model_id="test-model",
            provider_profile=None,
            model_profile=None,
            score=(0,),
        )
        prepared = PreparedRoutingDecision(
            trace_id="trace",
            requested_model=None,
            selection_mode="automatic",
            eligible_candidates=(candidate,),
            winner=candidate,
            local_only=False,
            allow_remote=True,
            max_cost=None,
            authorization=None,
            category=ModelCategory.VISION,
            complexity=1,
            explanation="forged",
        )
        with self.assertRaises(NoModelAvailable):
            router.complete([{"role": "user", "content": "look"}], request=prepared)
        self.assertEqual(text.calls, [])
        with self.assertRaises(NoModelAvailable):
            list(router.stream([{"role": "user", "content": "look"}], request=prepared))
        self.assertEqual(text.calls, [])

    def test_prepared_candidate_is_rechecked_against_ami_capability(self):
        vision = _Provider("vision", frozenset({ModelCategory.VISION}))
        router = ModelRouter([vision])
        model_profile = SimpleNamespace(
            stable_id="vision-provider-vision-model",
            provider_id="vision-provider",
            model_id="vision-model",
        )
        candidate = RoutingCandidate(
            provider_id="vision",
            model_id="vision-model",
            provider_profile=None,
            model_profile=model_profile,
            score=(0,),
        )
        prepared = PreparedRoutingDecision(
            trace_id="trace",
            requested_model=None,
            selection_mode="automatic",
            eligible_candidates=(candidate,),
            winner=candidate,
            local_only=False,
            allow_remote=True,
            max_cost=None,
            authorization=None,
            category=ModelCategory.VISION,
            complexity=1,
            explanation="prepared",
        )
        router.capability_manager = SimpleNamespace(
            provider_supports=lambda *_a, **_k: True,
            model_supports=lambda *_a, **_k: False,
        )
        with self.assertRaises(NoModelAvailable):
            router.complete([{"role": "user", "content": "look"}], request=prepared)
        self.assertEqual(vision.calls, [])

    def test_prepared_candidate_with_unresolved_model_is_rejected(self):
        vision = _Provider("vision", frozenset({ModelCategory.VISION}))
        router = ModelRouter([vision])
        candidate = RoutingCandidate(
            provider_id="vision",
            model_id="missing-model",
            provider_profile=None,
            model_profile=None,
            score=(0,),
        )
        prepared = PreparedRoutingDecision(
            trace_id="trace",
            requested_model=None,
            selection_mode="automatic",
            eligible_candidates=(candidate,),
            winner=candidate,
            local_only=False,
            allow_remote=True,
            max_cost=None,
            authorization=None,
            category=ModelCategory.VISION,
            complexity=1,
            explanation="prepared-with-unresolved-model",
        )
        router.capability_manager = SimpleNamespace(
            provider_supports=lambda *_a, **_k: True,
            model_supports=lambda *_a, **_k: True,
        )
        router.model_registry = SimpleNamespace(by_provider=lambda _provider_id: [])
        with self.assertRaises(NoModelAvailable):
            router.complete([{"role": "user", "content": "look"}], request=prepared)
        self.assertEqual(vision.calls, [])
        with self.assertRaises(NoModelAvailable):
            list(router.stream([{"role": "user", "content": "look"}], request=prepared))
        self.assertEqual(vision.calls, [])


class ImagePayloadTest(unittest.TestCase):
    def test_structured_content_survives_redaction_and_adapter_translation(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe"},
                    {"type": "image_url", "image_url": {"url": DATA_URI}},
                ],
            }
        ]
        openai = _openai_content_blocks(messages[0]["content"])
        self.assertEqual(openai[1]["type"], "image_url")
        self.assertEqual(openai[1]["image_url"]["url"], DATA_URI)

        anthropic = _anthropic_content_blocks(messages[0]["content"])
        self.assertEqual(anthropic[1]["type"], "image")
        self.assertEqual(anthropic[1]["source"]["data"], base64.b64encode(JPEG).decode("ascii"))

        ollama = _ollama_messages(messages, None)
        self.assertEqual(ollama[0]["content"], "describe")
        self.assertEqual(ollama[0]["images"], [base64.b64encode(JPEG).decode("ascii")])

    def test_unsupported_image_format_is_rejected(self):
        from alan.llm.base import ProviderError, parse_image_data_uri

        with self.assertRaises(ProviderError):
            parse_image_data_uri("data:image/gif;base64,R0lGODlh")


class _VisionRouter:
    def __init__(self, reply="a chair", delay=0.0):
        self.reply = reply
        self.delay = delay
        self.attempts: list[object] = []
        self.requests: list[object] = []

    def complete(self, messages, system=None, request=None, agent=None):
        self.requests.append(request)
        if self.delay:
            time.sleep(self.delay)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply, SimpleNamespace(describe=lambda: "vision:model"), {}


class VisionEngineFailureTest(unittest.TestCase):
    def make_engine(self, router, timeout=1.0):
        return VisionEngine(
            router,
            mock.Mock(),
            config=VisionConfig(timeout_seconds=timeout, max_image_bytes=1024 * 1024),
        )

    def analyze(self, engine, jpeg=JPEG):
        frame = Frame(jpeg=jpeg, size=(32, 24), captured_at="2026-01-01T00:00:00Z")
        return engine._analyze_frame(frame, "what is this?", mode="on_demand")

    def test_vision_request_uses_explicit_category(self):
        router = _VisionRouter()
        observation = self.analyze(self.make_engine(router))
        self.assertEqual(observation.description, "a chair")
        self.assertEqual(len(router.requests), 1)
        self.assertEqual(router.requests[0].category, ModelCategory.VISION)

    def test_invalid_image_has_fixed_category(self):
        with self.assertRaises(VisionFailure) as caught:
            self.analyze(self.make_engine(_VisionRouter()), jpeg=b"not-a-jpeg")
        self.assertEqual(caught.exception.category, VisionFailureCategory.INVALID_IMAGE)

    def test_timeout_has_fixed_category(self):
        with self.assertRaises(VisionFailure) as caught:
            self.analyze(self.make_engine(_VisionRouter(delay=0.05), timeout=0.001))
        self.assertEqual(caught.exception.category, VisionFailureCategory.TIMEOUT)

    def test_door_watch_mode_uses_a_bounded_vlm_timeout(self):
        engine = self.make_engine(_VisionRouter(), timeout=180.0)
        captured: dict[str, float] = {}

        def fake_invoke(operation, timeout: float):
            captured["timeout"] = timeout
            raise VisionFailure(
                VisionFailureCategory.TIMEOUT, "vision request failed: timeout"
            )

        engine._invoke_with_timeout = fake_invoke  # type: ignore[method-assign]
        frame = Frame(jpeg=JPEG, size=(32, 24), captured_at="2026-01-01T00:00:00Z")

        with self.assertRaises(VisionFailure) as caught:
            engine._analyze_frame(frame, "one word", mode="door_watch")

        self.assertEqual(caught.exception.category, VisionFailureCategory.TIMEOUT)
        self.assertLessEqual(captured["timeout"], 30.0)

    def test_malformed_response_has_fixed_category(self):
        for reply in ("", 123, "data:image/png;base64," + "A" * 300):
            with self.subTest(reply=type(reply).__name__):
                with self.assertRaises(VisionFailure) as caught:
                    self.analyze(self.make_engine(_VisionRouter(reply=reply)))
                self.assertEqual(caught.exception.category, VisionFailureCategory.MALFORMED_RESPONSE)

    def test_no_vision_provider_has_unsupported_capability_category(self):
        from alan.models.router import NoModelAvailable

        with self.assertRaises(VisionFailure) as caught:
            self.analyze(self.make_engine(_VisionRouter(reply=NoModelAvailable("none"))))
        self.assertEqual(caught.exception.category, VisionFailureCategory.UNSUPPORTED_CAPABILITY)


class RuntimeRebuildTest(unittest.TestCase):
    def test_ami_rebuild_uses_live_configuration_and_rebinds_vision_router(self):
        settings = Settings()
        settings.openai.categories = ("vision",)
        settings.openai.model_capabilities = {"vision-model": ("vision",)}
        custom = [
            {
                "name": "custom-vision",
                "model": "vision-model",
                "categories": ["vision"],
                "model_capabilities": {"vision-model": ["vision"]},
            }
        ]
        state = AmiState(capability_overrides={})
        with mock.patch.object(runtime_module, "load_custom_providers", return_value=custom), \
             mock.patch.object(runtime_module.ami_state, "load", return_value=state):
            components = runtime_module._build_ami_components(settings)

        provider_profile = components["provider_registry"].get("custom-vision")
        model_profile = next(iter(components["model_registry"].by_provider("custom-vision")))
        self.assertIn(ModelCategory.VISION, provider_profile.categories)
        self.assertEqual(model_profile.capabilities.vision, SUPPORTED)
        self.assertTrue(
            components["capability_manager"].model_supports(model_profile.stable_id, ["vision"])
        )

        router = mock.Mock()
        vision = SimpleNamespace(router=mock.Mock(), _vision=SimpleNamespace(router=mock.Mock()))
        instance = SimpleNamespace(vision=vision, router=router)
        runtime_module._attach_ami_components(instance, components)
        self.assertIs(instance.router.provider_registry, components["provider_registry"])
        self.assertIs(vision.router, router)
        self.assertIs(vision._vision.router, router)


class ReloadRouterVisionTest(unittest.TestCase):
    def test_reload_router_rebinds_ami_and_vision_state(self):
        settings = Settings()
        settings.openai.model = "vision-model"
        settings.openai.categories = ("vision",)
        settings.openai.model_capabilities = {"vision-model": ("vision",)}
        runtime = SimpleNamespace(
            settings=settings,
            bus=mock.Mock(),
            selection_manager=None,
            router=mock.Mock(),
            orchestrator=SimpleNamespace(routing=mock.Mock(), router=mock.Mock()),
            vision=SimpleNamespace(
                router=mock.Mock(),
                _vision=SimpleNamespace(router=mock.Mock()),
            ),
        )
        new_router = mock.Mock()
        new_router.bus = None
        new_router.providers = [SimpleNamespace(describe=lambda: "openai:vision-model")]

        with mock.patch.object(runtime_module, "build_router", return_value=(new_router, "rebuilt")), \
             mock.patch.object(runtime_module.ami_state, "load", return_value=AmiState()), \
             mock.patch.object(runtime_module, "load_custom_providers", return_value=[]):
            note = provider_setup.reload_router(SimpleNamespace(runtime=runtime))

        self.assertEqual(note, "openai:vision-model")
        self.assertEqual(runtime.model_note, "rebuilt")
        self.assertIs(runtime.router, new_router)
        self.assertIs(new_router.bus, runtime.bus)
        self.assertIs(runtime.router.provider_registry, runtime.provider_registry)
        self.assertIs(runtime.router.model_registry, runtime.model_registry)
        self.assertIs(runtime.router.capability_manager, runtime.capability_manager)
        self.assertIs(runtime.orchestrator.router, new_router)
        self.assertIs(runtime.orchestrator.routing, runtime.routing_intelligence)
        self.assertIs(runtime.vision.router, new_router)
        self.assertIs(runtime.vision._vision.router, new_router)

        model_profile = next(iter(runtime.model_registry.by_provider("openai")))
        self.assertEqual(model_profile.capabilities.vision, SUPPORTED)
        self.assertTrue(
            runtime.capability_manager.model_supports(model_profile.stable_id, ["vision"])
        )


if __name__ == "__main__":
    unittest.main()
