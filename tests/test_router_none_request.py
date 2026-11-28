"""Regression tests for router.complete() and router.stream() with request=None.

Regression: router.py legacy path used ``request.prefer`` instead of ``req.prefer``
when building the PreparedRoutingDecision from a RoutingRequest, causing an
AttributeError when complete()/stream() was called without a ``request`` argument
(or with request=None).

Fix: replaced ``request.prefer`` with ``req.prefer`` at router.py:372 (complete)
and router.py:607 (stream).

Separate pre-existing bug fixed at router.py:713: stream()'s _gen() used
``provider.provider_id`` but ModelProvider exposes ``name``/``model``, not
``provider_id``. Fixed to ``provider.describe()`` to match the authoritative
provider metadata used elsewhere in the codebase.

Note: router.py is gitignored (``models/`` in .gitignore), so these fixes live
in the working tree only.
"""

from __future__ import annotations

import unittest

from alan.interfaces.model import ModelCategory, ModelProvider
from alan.models.router import ModelRouter, NoModelAvailable, RoutingRequest


class StubModel(ModelProvider):
    """A test provider that can be configured to fail or succeed."""

    def __init__(
        self,
        name: str = "stub",
        reply: str = "stub reply",
        local: bool = True,
        fail: bool = False,
    ) -> None:
        self.name = name
        self.model = f"{name}:stub"
        self.reply = reply
        self._local = local
        self.fail = fail

    @property
    def local(self) -> bool:
        return self._local

    def available(self) -> tuple[bool, str]:
        return True, "ok"

    def supports(self, category: ModelCategory) -> bool:
        return True

    def chat(self, messages, system=None):
        if self.fail:
            raise RuntimeError("stub failure")
        return self.reply

    def stream(self, messages, system=None):
        if self.fail:
            raise RuntimeError("stub failure")
        yield self.reply

    def describe(self) -> str:
        return f"{self.name}:{self.model}"


class TestRouterNoneRequest(unittest.TestCase):
    """router.complete() and router.stream() must work with request=None."""

    def test_complete_with_none_request(self) -> None:
        """complete(messages) with no request arg must not raise AttributeError."""
        router = ModelRouter()
        router.add(StubModel(name="ollama", reply="stub reply"))
        reply, used, meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(reply, "stub reply")
        self.assertEqual(used.name, "ollama")
        self.assertEqual(meta["retry_count"], 0)
        self.assertFalse(meta["fallback"])

    def test_complete_with_explicit_none_request(self) -> None:
        """complete(messages, request=None) must not raise AttributeError."""
        router = ModelRouter()
        router.add(StubModel(name="ollama", reply="stub reply"))
        reply, used, meta = router.complete(
            [{"role": "user", "content": "hi"}], request=None
        )
        self.assertEqual(reply, "stub reply")
        self.assertEqual(used.name, "ollama")

    def test_complete_with_empty_routing_request(self) -> None:
        """complete(messages, request=RoutingRequest()) must work."""
        router = ModelRouter()
        router.add(StubModel(name="ollama", reply="stub reply"))
        reply, used, meta = router.complete(
            [{"role": "user", "content": "hi"}], request=RoutingRequest()
        )
        self.assertEqual(reply, "stub reply")
        self.assertEqual(used.name, "ollama")

    def test_complete_failover_with_none_request(self) -> None:
        """Failover must work when complete() is called with request=None."""
        router = ModelRouter(max_attempts=2)
        router.add(StubModel("broken", fail=True))
        router.add(StubModel("working", reply="recovered"))
        reply, used, meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(reply, "recovered")
        self.assertEqual(used.name, "working")
        self.assertTrue(meta["fallback"])
        self.assertEqual(meta["retry_count"], 1)

    def test_complete_all_failing_with_none_request(self) -> None:
        """All-failing must raise NoModelAvailable (not AttributeError) with None."""
        router = ModelRouter()
        router.add(StubModel("broken", fail=True))
        with self.assertRaises(NoModelAvailable):
            router.complete([{"role": "user", "content": "hi"}])


class TestRouterStream(unittest.TestCase):
    """router.stream() must report the actual responder identity after fallback."""

    def test_stream_with_none_request(self) -> None:
        """stream(messages) with no request arg must not raise AttributeError."""
        router = ModelRouter()
        router.add(StubModel(name="ollama", reply="stream reply"))
        stream_result = router.stream([{"role": "user", "content": "hi"}])
        chunks = list(stream_result)
        self.assertEqual("".join(chunks), "stream reply")
        # provider.describe() returns "name:model" = authoritative identity
        self.assertEqual(stream_result.provider, "ollama:ollama:stub")
        self.assertFalse(stream_result.fallback)

    def test_stream_provider_identity(self) -> None:
        """stream() provider attribute must match the actual responding provider."""
        router = ModelRouter()
        router.add(StubModel(name="provider-a", reply="from-a"))
        stream_result = router.stream([{"role": "user", "content": "hi"}])
        chunks = list(stream_result)
        self.assertEqual("".join(chunks), "from-a")
        self.assertEqual(stream_result.provider, "provider-a:provider-a:stub")

    def test_stream_failover_identity(self) -> None:
        """After failover, stream() provider must be the fallback provider, not the first candidate."""
        router = ModelRouter(max_attempts=2)
        router.add(StubModel("broken", fail=True))
        router.add(StubModel("working", reply="stream recovered"))
        stream_result = router.stream([{"role": "user", "content": "hi"}])
        chunks = list(stream_result)
        self.assertEqual("".join(chunks), "stream recovered")
        self.assertEqual(stream_result.provider, "working:working:stub")
        self.assertTrue(stream_result.fallback)

    def test_stream_all_failing(self) -> None:
        """All-failing stream must raise NoModelAvailable, not AttributeError."""
        router = ModelRouter()
        router.add(StubModel("broken", fail=True))
        stream_result = router.stream([{"role": "user", "content": "hi"}])
        with self.assertRaises(NoModelAvailable):
            list(stream_result)

    def test_stream_failover_request_none(self) -> None:
        """stream failover with request=None must not raise the request.prefer AttributeError."""
        router = ModelRouter(max_attempts=2)
        router.add(StubModel("broken", fail=True))
        router.add(StubModel("working", reply="stream recovered"))
        stream_result = router.stream(
            [{"role": "user", "content": "hi"}], request=None
        )
        chunks = list(stream_result)
        self.assertEqual("".join(chunks), "stream recovered")
        self.assertEqual(stream_result.provider, "working:working:stub")
        self.assertTrue(stream_result.fallback)


if __name__ == "__main__":
    unittest.main()
