"""Regression tests for model router reliability: circuit breaker, retry,
streaming failover, local-first routing, and provider metadata."""

from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from alan.interfaces.model import ModelCategory, ModelProvider
from alan.models.router import (
    Attempt,
    CircuitState,
    ModelRouter,
    NoModelAvailable,
    RoutingRequest,
)


class StubModel(ModelProvider):
    """A test provider that can be configured to fail or succeed."""

    def __init__(
        self,
        name: str = "stub",
        reply: str = "stub reply",
        local: bool = True,
        fail: bool = False,
        fail_stream: bool = False,
        categories=None,
        priority: int = 100,
    ) -> None:
        self.name = name
        self.model = f"{name}:stub"
        self.reply = reply
        self._local = local
        self.fail = fail
        self.fail_stream = fail_stream
        self._categories = categories or frozenset({ModelCategory.GENERAL})
        self._priority = priority
        self.chat_calls = 0
        self.stream_calls = 0

    @property
    def local(self) -> bool:
        return self._local

    def categories_property(self):
        return self._categories

    def supports(self, category: ModelCategory) -> bool:
        return category in self._categories

    def priority(self) -> int:
        return self._priority

    def describe(self) -> str:
        return f"{self.name}:{self.model}"

    def available(self):
        return True, "ready"

    def chat(self, messages, system=None):
        self.chat_calls += 1
        if self.fail:
            raise RuntimeError("stub failure")
        return self.reply

    def stream(self, messages, system=None):
        self.stream_calls += 1
        if self.fail_stream:
            raise RuntimeError("stream failure")
        yield self.reply


class TestCircuitBreakerRecovery(unittest.TestCase):
    """Circuit breaker OPEN -> HALF_OPEN -> CLOSED recovery."""

    def test_half_open_allows_trial_request(self):
        router = ModelRouter(
            circuit_breaker_threshold=1,
            circuit_breaker_cooldown=0.01,
            retry_delay=0,
        )
        broken = StubModel("broken", fail=True)
        good = StubModel("good", reply="good reply")
        router.add(broken)
        router.add(good)

        # Trip the breaker on broken: broken fails first, good succeeds.
        reply, used, _meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(reply, "good reply")
        self.assertEqual(used.name, "good")
        self.assertEqual(
            router._breaker_states["broken"]["state"], CircuitState.OPEN
        )

        # Wait for cooldown to expire.
        time.sleep(0.02)

        # Broken should now be HALF_OPEN and eligible for a trial.
        # If broken fails again, it trips back to OPEN immediately.
        reply, used, _meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(reply, "good reply")
        self.assertEqual(used.name, "good")
        self.assertEqual(
            router._breaker_states["broken"]["state"], CircuitState.OPEN
        )

    def test_successful_half_open_closes_breaker(self):
        router = ModelRouter(
            circuit_breaker_threshold=1,
            circuit_breaker_cooldown=0.01,
            retry_delay=0,
        )
        broken = StubModel("broken", fail=True)
        good = StubModel("good", reply="good reply")
        router.add(broken)
        router.add(good)

        # Trip the breaker on broken: broken fails first, good succeeds.
        reply, used, _meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(reply, "good reply")
        self.assertEqual(used.name, "good")
        self.assertEqual(
            router._breaker_states["broken"]["state"], CircuitState.OPEN
        )

        time.sleep(0.02)

        # Now make broken succeed: it should close the breaker.
        broken.fail = False
        reply, used, _meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(reply, "stub reply")
        self.assertEqual(used.name, "broken")
        self.assertEqual(
            router._breaker_states["broken"]["state"], CircuitState.CLOSED
        )

    def test_concurrent_breaker_access(self):
        """Circuit breaker state must not corrupt under concurrent access."""
        router = ModelRouter(
            circuit_breaker_threshold=5,
            circuit_breaker_cooldown=0.01,
            retry_delay=0,
        )
        broken = StubModel("broken", fail=True)
        good = StubModel("good", reply="good reply")
        router.add(broken)
        router.add(good)

        errors = []

        def worker():
            try:
                for _ in range(10):
                    try:
                        router.complete([{"role": "user", "content": "hi"}])
                    except NoModelAvailable:
                        pass
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0, "no exceptions under concurrent access")


class TestLocalFirstRouting(unittest.TestCase):
    """Auto routing should prefer local providers."""

    def test_auto_prefers_local_over_cloud(self):
        router = ModelRouter()
        router.add(StubModel("ollama", local=True, priority=0))
        router.add(StubModel("openai", local=False, priority=0))

        chosen = router.route(RoutingRequest())
        self.assertTrue(chosen.local)
        self.assertEqual(chosen.name, "ollama")

    def test_cloud_used_when_local_unavailable(self):
        router = ModelRouter()
        dead_local = StubModel("ollama", local=True, priority=0)
        dead_local.available = lambda: (False, "down")
        router.add(dead_local)
        router.add(StubModel("openai", local=False, priority=0))

        chosen = router.route(RoutingRequest())
        self.assertFalse(chosen.local)
        self.assertEqual(chosen.name, "openai")

    def test_local_only_blocks_cloud(self):
        router = ModelRouter()
        router.add(StubModel("ollama", local=True, priority=0))
        router.add(StubModel("openai", local=False, priority=0))

        request = RoutingRequest(local_only=True)
        chosen = router.route(request)
        self.assertTrue(chosen.local)

    def test_local_only_with_no_local_fails(self):
        router = ModelRouter()
        router.add(StubModel("openai", local=False, priority=0))

        with self.assertRaises(NoModelAvailable):
            router.route(RoutingRequest(local_only=True))


class TestProviderMetadata(unittest.TestCase):
    """complete() must return actual provider identity and metadata."""

    def test_complete_returns_actual_provider(self):
        router = ModelRouter(retry_delay=0)
        first = StubModel("first", local=True, priority=0, fail=True)
        second = StubModel("second", local=True, priority=0, reply="second reply")
        router.add(first)
        router.add(second)

        reply, used, meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(reply, "second reply")
        self.assertEqual(used.name, "second")
        self.assertTrue(meta["fallback"])
        # first failed all max_attempts times before falling over.
        self.assertEqual(meta["retry_count"], 3)

    def test_complete_retry_count(self):
        call_count = [0]

        def flaky_chat(messages, system=None):
            call_count[0] += 1
            if call_count[0] == 1:
                raise TimeoutError("connect timeout")
            return "recovered"

        router = ModelRouter(retry_delay=0.01, max_attempts=2)
        stub = StubModel("retryable", reply="stub reply")
        stub.chat = flaky_chat
        router.add(stub)

        reply, used, meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(reply, "recovered")
        self.assertEqual(meta["retry_count"], 1)

    def test_attempts_recorded(self):
        router = ModelRouter()
        router.add(StubModel("broken", fail=True))
        router.add(StubModel("working", reply="ok"))

        router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(len(router.attempts), 2)
        self.assertFalse(router.attempts[0].ok)
        self.assertTrue(router.attempts[1].ok)
        self.assertEqual(router.attempts[0].provider, "broken")
        self.assertEqual(router.attempts[1].provider, "working")


class TestModelCompletionFailedMetadata(unittest.TestCase):
    """MODEL_COMPLETED_FAILED must include attempted model info."""

    def test_failed_request_records_attempts(self):
        router = ModelRouter()
        router.add(StubModel("broken", fail=True))

        with self.assertRaises(NoModelAvailable):
            router.complete([{"role": "user", "content": "hi"}])

        self.assertEqual(len(router.attempts), 1)
        self.assertFalse(router.attempts[0].ok)
        self.assertEqual(router.attempts[0].provider, "broken")


if __name__ == "__main__":
    unittest.main()
