"""Regression tests for diagnostics: persistent tracing, safe field filtering,
EventBus subscriber exception handling, and HTTP access logging."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from alan.core.events import (
    EventBus,
    Events,
    JsonlTrace,
    SAFE_EVENT_FIELDS,
    _safe_event_dict,
    new_trace,
)


class TestEventBusSubscriberExceptions(unittest.TestCase):
    """Subscriber exceptions must not break the event flow."""

    def test_failing_subscriber_does_not_break_caller(self):
        bus = EventBus()
        bus.subscribe("*", lambda event: (_ for _ in ()).throw(RuntimeError("boom")))
        event = bus.emit(Events.AGENT_STARTED)
        self.assertEqual(event.name, Events.AGENT_STARTED)
        self.assertEqual(len(bus.history()), 1)

    def test_one_failing_subscriber_does_not_break_others(self):
        bus = EventBus()
        seen = []
        bus.subscribe("*", lambda event: (_ for _ in ()).throw(RuntimeError("boom")))
        bus.subscribe("agent.started", lambda event: seen.append(event))
        bus.emit(Events.AGENT_STARTED)
        self.assertEqual(len(seen), 1)


class TestSafeEventDict(unittest.TestCase):
    """Persistent traces must exclude sensitive fields."""

    def test_safe_fields_are_included(self):
        trace_id = new_trace()
        event = bus = None
        from alan.core.events import Event

        event = Event(
            name="model.completed",
            trace_id=trace_id,
            session_id="sess-1",
            agent="orchestrator",
            duration_ms=123.0,
            fields={
                "model": "ollama:qwen2.5:1.5b",
                "local": True,
                "retry_count": 2,
                "fallback": False,
                "secret_key": "sk-1234567890",
                "prompt": "my secret prompt",
                "memory": {"secret": "data"},
            },
        )
        d = _safe_event_dict(event)
        self.assertEqual(d["name"], "model.completed")
        self.assertEqual(d["trace_id"], trace_id)
        self.assertEqual(d["model"], "ollama:qwen2.5:1.5b")
        self.assertEqual(d["local"], True)
        self.assertEqual(d["retry_count"], 2)
        # Sensitive fields must be excluded.
        self.assertNotIn("secret_key", d)
        self.assertNotIn("prompt", d)
        self.assertNotIn("memory", d)

    def test_safe_event_fields_allowlist(self):
        """SAFE_EVENT_FIELDS must not contain sensitive field names."""
        sensitive = {"api_key", "password", "token", "secret", "prompt", "memory"}
        for field in SAFE_EVENT_FIELDS:
            self.assertNotIn(field, sensitive)


class TestJsonlTrace(unittest.TestCase):
    """Persistent JSONL trace must write privacy-safe events."""

    def test_trace_writes_safe_fields_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.jsonl"
            trace = JsonlTrace(path)
            trace_id = new_trace()

            from alan.core.events import Event

            event = Event(
                name="model.completed",
                trace_id=trace_id,
                session_id="sess-1",
                agent="orchestrator",
                duration_ms=50.0,
                fields={
                    "model": "ollama:qwen2.5:1.5b",
                    "local": True,
                    "api_key": "sk-secret",
                    "prompt": "secret prompt",
                },
            )
            trace(event)

            content = path.read_text(encoding="utf-8")
            record = json.loads(content.strip())
            self.assertEqual(record["name"], "model.completed")
            self.assertEqual(record["model"], "ollama:qwen2.5:1.5b")
            self.assertEqual(record["local"], True)
            # Secrets must not appear.
            self.assertNotIn("sk-secret", content)
            self.assertNotIn("secret prompt", content)
            self.assertNotIn("api_key", record)
            self.assertNotIn("prompt", record)

    def test_trace_is_best_effort_on_bad_path(self):
        trace = JsonlTrace(Path("/nonexistent/path/that/does/not/exist/test.jsonl"))
        # Should not raise even if the path is unwritable.
        from alan.core.events import Event

        event = Event(name="test.event")
        try:
            trace(event)
        except Exception:
            self.fail("JsonlTrace should be best-effort and not raise")


if __name__ == "__main__":
    unittest.main()
