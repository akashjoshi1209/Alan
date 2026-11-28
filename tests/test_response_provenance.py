"""Regression tests for response provenance and explicit tool-ban enforcement.

The regression was a file-summary request containing "Do not use any tools"
that was answered with ``Saved API providers:`` / ``Live backends right now:``.
Those headings come only from ``provider_setup._describe()``, a deterministic
shortcut that runs before the planner and calls runtime diagnostics. These
tests pin the boundary so an ordinary answer cannot be replaced by inventory,
inventory cannot run under a tool ban, and credentials never reach a prompt or
an error reply. All tokens below are obviously synthetic fixtures.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from alan.config import Settings
from alan.core.events import EventBus, Events
from alan.core.orchestrator import Orchestrator, OrchestratorConfig
from alan.core.planner import HeuristicPlanner
from alan.desktop.credentials import provider_setup_requested
from alan.desktop.neon_server import _chat_response
from alan.interfaces.model import ModelCategory, ModelProvider, as_model_provider
from alan.interfaces.types import RiskLevel, redact, tools_disallowed
from alan.models.router import ModelRouter
from alan.permissions.gate import default_gate
from alan.tools.execution import LocalExecution
from alan.tools.registry import ToolRegistry
from alan.tools.standard import StandardTools

NO_TOOLS_SUMMARY = (
    "Summarize the three test classes and report the exact test-method count. "
    "Identify three subtest scenarios. Explain real temporary backends versus "
    "mocks. Identify testing limitations. Do not use any tools. Do not reread "
    "the file. Return one structured report."
)

SYNTHETIC_TOKENS = (
    "nvapi-" + "A" * 40,
    "gsk_" + "b" * 24,
    "sk-or-v1-" + "c" * 24,
    "hf_" + "d" * 24,
    "tvly-" + "e" * 24,
    "jina_" + "f" * 24,
    "pplx-" + "g" * 24,
    "csk-" + "h" * 24,
    "AIza" + "i" * 35,
    "xoxb-" + "j" * 24,
)


class EchoModel(ModelProvider):
    """A local stub so no test makes a model or network call."""

    def __init__(self, reply: str) -> None:
        self.name = "stub"
        self.model = "stub:0"
        self.reply = reply

    @property
    def local(self) -> bool:
        return True

    def chat(self, messages, system=None, images=None) -> str:
        return self.reply


class RecordingProvider:
    """Minimal legacy provider used to inspect what would leave the machine."""

    name = "stub"
    model = "stub:0"
    categories = frozenset({ModelCategory.GENERAL})

    def __init__(self) -> None:
        self.seen: tuple[list[dict], str | None] | None = None

    def chat(self, messages, system=None, images=None) -> str:
        self.seen = (list(messages), system)
        return "ok"

    def stream(self, messages, system=None, images=None):
        yield from ()

    def available(self) -> tuple[bool, str]:
        return True, ""

    def priority(self) -> int:
        return 7

    def close(self) -> None:
        return None


class RecordingAlan:
    """Stands in for the desktop assistant at the HTTP boundary."""

    def __init__(self, reply: str = "structured-summary") -> None:
        self.reply = reply
        self.ask_calls: list[tuple[str, frozenset[str] | None]] = []
        self.last_response_meta: dict = {}
        self.runtime = SimpleNamespace(
            status=mock.Mock(side_effect=AssertionError("diagnostics must not run")),
            internet_note="",
        )

    def ask(self, text: str, allowed_tools: frozenset[str] | None = None) -> str:
        self.ask_calls.append((text, allowed_tools))
        return self.reply


class ToolBanParsingTest(unittest.TestCase):
    def test_exact_summary_request_is_recognised_as_a_tool_ban(self) -> None:
        self.assertTrue(tools_disallowed(NO_TOOLS_SUMMARY))
        self.assertTrue(tools_disallowed("Do not use any tools. system.info"))
        self.assertTrue(tools_disallowed("Never invoke tools for this."))
        self.assertTrue(tools_disallowed("Answer without using any tools."))
        self.assertFalse(tools_disallowed("Use ONLY filesystem.list. Report the result."))

    def test_global_ban_overrides_an_explicit_tool_name(self) -> None:
        plan = HeuristicPlanner().plan(
            "Use ONLY system.info. Report system info. Do not use any tools."
        )
        self.assertNotIn("system_info", plan.actions())
        self.assertFalse(getattr(plan, "direct_result", False))


class ChatBoundaryTest(unittest.TestCase):
    def test_no_tools_skips_every_provider_shortcut(self) -> None:
        alan = RecordingAlan()
        with (
            mock.patch(
                "alan.provider_setup.maybe_handle",
                side_effect=AssertionError("inventory shortcut must not run"),
            ) as inventory,
            mock.patch(
                "alan.desktop.neon_server.configure_provider_from_message",
                side_effect=AssertionError("credential shortcut must not run"),
            ) as configure,
            mock.patch(
                "alan.desktop.neon_server.provider_setup_requested",
                side_effect=AssertionError("setup shortcut must not run"),
            ) as requested,
        ):
            result = _chat_response(NO_TOOLS_SUMMARY, alan)

        self.assertEqual(result["reply"], alan.reply)
        self.assertNotIn("Saved API providers:", result["reply"])
        self.assertNotIn("Live backends right now:", result["reply"])
        self.assertEqual(alan.ask_calls, [(NO_TOOLS_SUMMARY, frozenset())])
        inventory.assert_not_called()
        configure.assert_not_called()
        requested.assert_not_called()
        alan.runtime.status.assert_not_called()

    def test_direct_shortcut_callers_respect_the_ban(self) -> None:
        alan = RecordingAlan()
        with mock.patch(
            "alan.provider_setup._describe",
            side_effect=AssertionError("inventory must not be rendered"),
        ) as describe:
            handled = alan  # keep the object alive for the assertion below
            from alan.provider_setup import maybe_handle

            result = maybe_handle(
                handled, "Which providers are configured? Do not use any tools."
            )
        self.assertIsNone(result)
        describe.assert_not_called()

    def test_inventory_is_available_only_on_an_explicit_request(self) -> None:
        from alan.provider_setup import maybe_handle

        self.assertIsNone(maybe_handle(None, NO_TOOLS_SUMMARY))

        fake = SimpleNamespace(
            runtime=SimpleNamespace(
                status=lambda: {
                    "models": [
                        {"provider": "local", "model": "stub:0", "available": True}
                    ]
                },
                internet_note="",
            )
        )
        with mock.patch("alan.provider_setup.load_custom_providers", return_value=[]):
            reply = maybe_handle(fake, "Which providers are configured?")
        self.assertIsNotNone(reply)
        self.assertIn("Saved API providers:", reply)
        self.assertIn("Live backends right now:", reply)

    def test_provider_setup_still_works_and_negation_is_honoured(self) -> None:
        token = SYNTHETIC_TOKENS[1]
        self.assertTrue(provider_setup_requested("set up groq with key " + token))
        self.assertFalse(
            provider_setup_requested(
                "Do not use any tools. set up groq with key " + token
            )
        )

        alan = RecordingAlan()
        with (
            mock.patch(
                "alan.provider_setup.maybe_handle", return_value=None
            ),
            mock.patch(
                "alan.desktop.neon_server.configure_provider_from_message",
                return_value={"reply": "configured"},
            ),
        ):
            result = _chat_response("set up groq with key " + token, alan)
        self.assertEqual(result["reply"], "configured")

    def test_error_replies_are_redacted(self) -> None:
        token = SYNTHETIC_TOKENS[1]

        class Boom:
            def ask(self, text, allowed_tools=None):
                raise RuntimeError("request failed with " + token)

        result = _chat_response("plain question", Boom())
        self.assertNotIn(token, result["reply"])
        self.assertIn("[ERROR]", result["reply"])


class PipelineTest(unittest.TestCase):
    def test_no_tools_summary_is_answered_without_dispatching_a_tool(self) -> None:
        bus = EventBus()
        registry = ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK), bus=bus)
        registry.register_provider(
            StandardTools(Settings(), execution=LocalExecution())
        )
        router = ModelRouter()
        router.add(EchoModel("SUMMARY: 3 classes, 16 test methods"))
        orchestrator = Orchestrator(
            router,
            registry,
            bus=bus,
            config=OrchestratorConfig(auto_remember=False),
        )

        result = orchestrator.run(NO_TOOLS_SUMMARY, allowed_tools=frozenset())

        self.assertTrue(result.success)
        self.assertIn("SUMMARY: 3 classes, 16 test methods", result.output)
        self.assertEqual(bus.history(names=[Events.TOOL_STARTED]), [])
        self.assertEqual(bus.history(names=[Events.TOOL_FINISHED]), [])


class CredentialEgressTest(unittest.TestCase):
    def test_every_detected_token_shape_is_also_redacted(self) -> None:
        from alan.desktop.credentials import looks_like_api_key

        for token in SYNTHETIC_TOKENS:
            with self.subTest(prefix=token[:4]):
                self.assertTrue(looks_like_api_key(token))
                self.assertNotIn(token, redact("request failed: " + token))

    def test_model_adapter_redacts_messages_before_egress(self) -> None:
        inner = RecordingProvider()
        adapted = as_model_provider(inner)
        token = SYNTHETIC_TOKENS[0]
        adapted.chat(
            [{"role": "user", "content": "use " + token}],
            "system note: " + token,
        )
        self.assertIsNotNone(inner.seen)
        messages, system = inner.seen
        self.assertNotIn(token, messages[0]["content"])
        self.assertNotIn(token, system or "")

    def test_adapter_preserves_routing_metadata(self) -> None:
        adapted = as_model_provider(RecordingProvider())
        self.assertEqual(adapted.name, "stub")
        self.assertEqual(adapted.model, "stub:0")
        self.assertEqual(adapted.categories, frozenset({ModelCategory.GENERAL}))
        self.assertEqual(adapted.priority(), 7)
        self.assertTrue(adapted.available()[0])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
