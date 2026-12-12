"""Model-management commands must resolve in the right order and mutate the
selection state wired from routing instead of raising AttributeError."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from alan.core.events import EventBus
from alan.core.model_intent_resolver import ModelIntentResolver
from alan.core.orchestrator import Orchestrator
from alan.core.planner import Plan


class ResolverOrderTest(unittest.TestCase):
    def setUp(self):
        self.resolver = ModelIntentResolver()

    def test_automatic_selection_is_not_swallowed_by_generic_use(self):
        intent = self.resolver.resolve("use automatic model selection")
        self.assertIsNotNone(intent)
        self.assertEqual(intent.action, "clear_selection")

    def test_clear_model_selection_still_resolves(self):
        intent = self.resolver.resolve("clear model selection")
        self.assertEqual(intent.action, "clear_selection")

    def test_generic_use_still_selects_a_model_reference(self):
        intent = self.resolver.resolve("use some-model")
        self.assertEqual(intent.action, "select_model")
        self.assertEqual(intent.scope, "temporary")

    def test_local_only_resolves_to_a_constraint(self):
        intent = self.resolver.resolve("local only")
        self.assertEqual(intent.action, "set_constraint")
        self.assertEqual(intent.constraint, "local_only")

    def test_cloud_only_resolves_to_a_constraint(self):
        intent = self.resolver.resolve("cloud only")
        self.assertEqual(intent.action, "set_constraint")
        self.assertEqual(intent.constraint, "cloud_only")


class _Selection:
    def __init__(self):
        self.calls = []

    def return_to_automatic(self, trace):
        self.calls.append(("return_to_automatic", trace))

    def set_local_only(self, value):
        self.calls.append(("set_local_only", value))

    def set_cloud_only(self, value):
        self.calls.append(("set_cloud_only", value))


def _orchestrator(*, selection=None):
    bus = EventBus()
    router = SimpleNamespace(bus=bus, providers=[])
    registry = SimpleNamespace(bus=bus, gate=None)
    routing = (
        SimpleNamespace(selection_manager=selection) if selection is not None else None
    )
    return Orchestrator(
        router,
        registry,
        routing=routing,
        model_intent_resolver=ModelIntentResolver(),
        model_knowledge=None,
    )


class SelectionWiringTest(unittest.TestCase):
    def test_automatic_selection_mutates_the_routing_selection_manager(self):
        selection = _Selection()
        result = _orchestrator(selection=selection).run(
            "use automatic model selection", session_id="t", remember=False
        )
        self.assertTrue(result.success)
        self.assertIn("automatic model selection", result.output)
        self.assertEqual(len(selection.calls), 1)
        self.assertEqual(selection.calls[0][0], "return_to_automatic")

    def test_local_only_mutates_the_routing_selection_manager(self):
        selection = _Selection()
        result = _orchestrator(selection=selection).run(
            "local only", session_id="t", remember=False
        )
        self.assertTrue(result.success)
        self.assertIn(("set_local_only", True), selection.calls)
        self.assertIn(("set_cloud_only", False), selection.calls)

    def test_missing_selection_fails_gracefully_instead_of_raising(self):
        result = _orchestrator().run(
            "local only", session_id="t", remember=False
        )
        self.assertFalse(result.success)
        self.assertIn("not available", result.error or "")


class PlanSerializationTest(unittest.TestCase):
    def test_failure_plan_with_no_category_serialises(self):
        plan = Plan(goal="", steps=[], category=None)
        self.assertIsNone(plan.to_dict()["category"])


if __name__ == "__main__":
    unittest.main()
