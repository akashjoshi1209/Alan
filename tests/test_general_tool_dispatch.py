"""Regression tests for deterministic tool dispatch and result delivery.

These tests cover the failure where ``Use ONLY filesystem.list ...`` produced
raw tool-call JSON in chat instead of running the registered filesystem tool.
The backend boundary is real where it is cheap and deterministic (temporary
directories and files through :class:`LocalExecution`) and mocked where an
external service would be involved (web.open).
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from alan.config import Settings
from alan.core.events import EventBus
from alan.core.orchestrator import Orchestrator, OrchestratorConfig
from alan.core.planner import HeuristicPlanner
from alan.interfaces.model import ModelProvider
from alan.interfaces.types import MemoryItem, MemoryLevel, RiskLevel, ToolSpec
from alan.memory.access import GLOBAL, MemoryAccessContext
from alan.memory.providers.json_store import JsonMemory
from alan.models.router import ModelRouter
from alan.permissions.gate import default_gate
from alan.tools.execution import LocalExecution
from alan.tools.registry import ToolRegistry
from alan.tools.standard import StandardTools


RAW_TOOL_CALL = (
    '{"tool": "filesystem.list", '
    '"path": "C:\\\\work\\\\Alan\\\\__ALAN_TEST_DIRECTORY_DOES_NOT_EXIST_920"}'
)


class EchoModel(ModelProvider):
    """Returns a fixed reply and records prompts, like the live model did."""

    def __init__(self, reply: str = RAW_TOOL_CALL) -> None:
        self.name = "stub"
        self.model = "stub:0"
        self.reply = reply
        self.prompts: list[tuple[str, str]] = []

    @property
    def local(self) -> bool:
        return True

    def chat(self, messages, system=None):
        self.prompts.append((system or "", messages[0]["content"]))
        return self.reply


def _orchestrator(
    registry: ToolRegistry,
    *,
    model: ModelProvider | None = None,
    memory=None,
    bus: EventBus | None = None,
) -> Orchestrator:
    router = ModelRouter()
    router.add(model or EchoModel())
    return Orchestrator(
        router,
        registry,
        memory=memory,
        bus=bus,
        config=OrchestratorConfig(auto_remember=False),
    )


def _standard_registry(execution: LocalExecution) -> ToolRegistry:
    registry = ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK), bus=EventBus())
    registry.register_provider(
        StandardTools(Settings(), execution=execution)
    )
    return registry


class TestExplicitToolPlanning(unittest.TestCase):
    """Explicit namespaced tool requests must become deterministic plans."""

    def setUp(self) -> None:
        self.planner = HeuristicPlanner()

    def test_exact_filesystem_list_request_is_planned(self) -> None:
        path = r"C:\work\Alan\__ALAN_TEST_DIRECTORY_DOES_NOT_EXIST_920"
        request = (
            "Use ONLY filesystem.list.\n\n"
            f"List this directory:\n{path}\n\n"
            "Return the actual result.\n\n"
            "Do not create it.\n"
            "Do not use provider setup, shell commands, or VibeCoder."
        )
        plan = self.planner.plan(request)
        self.assertEqual(plan.actions(), ["fs_list"])
        self.assertEqual(plan.steps[0].arguments, {"path": path})
        self.assertTrue(getattr(plan, "direct_result", False))

    def test_named_filesystem_read_is_planned(self) -> None:
        plan = self.planner.plan(
            r"Use ONLY filesystem.read. Read C:\work\Alan\src\alan\core\planner.py"
        )
        self.assertEqual(plan.actions(), ["fs_read"])
        self.assertEqual(
            plan.steps[0].arguments["path"],
            r"C:\work\Alan\src\alan\core\planner.py",
        )
        self.assertTrue(getattr(plan, "direct_result", False))

    def test_named_system_info_is_planned(self) -> None:
        plan = self.planner.plan("Use ONLY system.info. Report system info.")
        self.assertEqual(plan.actions(), ["system_info"])
        self.assertTrue(getattr(plan, "direct_result", False))

    def test_named_web_and_memory_tools_keep_their_existing_actions(self) -> None:
        cases = (
            ("Use ONLY web.open. Open https://example.com/page", "web_open"),
            ("Use ONLY memory.search. Search memory for blue", "memory.search"),
            ("Use ONLY memory.remember. Remember blue", "memory.remember"),
        )
        for request, action in cases:
            with self.subTest(request=request):
                self.assertIn(action, self.planner.plan(request).actions())

    def test_negated_tool_name_does_not_force_a_tool(self) -> None:
        plan = self.planner.plan("Do not use filesystem.list; just chat with me.")
        self.assertEqual(plan.actions(), ["answer"])

    def test_affirmative_vibecoder_still_wins_over_named_tool(self) -> None:
        plan = self.planner.plan(
            "Use filesystem.list, then use Vibecoder to fix math.js"
        )
        self.assertIn("vibecoder_delegate", plan.actions())


class TestDeterministicToolDelivery(unittest.TestCase):
    """The registry must run and its real outcome must be the user-facing reply."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="alan-tool-dispatch-")
        self.root = Path(self._tmp.name)
        self.execution = LocalExecution(root=self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _request(self, tool: str, path: Path) -> str:
        return (
            f"Use ONLY {tool}.\n\nList this directory:\n{path}\n\n"
            "Return the actual result.\n\n"
            "Do not create it.\n"
            "Do not use provider setup, shell commands, or VibeCoder."
        )

    def test_missing_directory_reports_backend_error_without_creating_it(self) -> None:
        registry = _standard_registry(self.execution)
        model = EchoModel()
        orchestrator = _orchestrator(registry, model=model)
        missing = self.root / "__ALAN_TEST_DIRECTORY_DOES_NOT_EXIST_920"

        with mock.patch.object(
            self.execution, "list_dir", wraps=self.execution.list_dir
        ) as list_dir:
            result = orchestrator.run(self._request("filesystem.list", missing))

        list_dir.assert_called_once_with(str(missing), pattern="*")
        self.assertFalse(missing.exists())
        self.assertNotIn('"tool"', result.output)
        self.assertTrue(result.output.strip())
        self.assertIn("filesystem.list", result.output)
        self.assertIn("NotADirectoryError", result.output)
        self.assertNotIn("vibecoder", result.output.lower())
        self.assertEqual(model.prompts, [])

    def test_existing_directory_returns_real_entries(self) -> None:
        existing = self.root / "existing"
        existing.mkdir()
        (existing / "alpha.txt").write_text("alpha", encoding="utf-8")
        (existing / "beta.md").write_text("beta", encoding="utf-8")
        registry = _standard_registry(self.execution)
        orchestrator = _orchestrator(registry)

        result = orchestrator.run(self._request("filesystem.list", existing))

        self.assertIn("alpha.txt", result.output)
        self.assertIn("beta.md", result.output)
        self.assertNotIn('"tool"', result.output)
        self.assertNotIn("['", result.output)
        rendered_lines = result.output.splitlines()
        self.assertTrue(any(line.endswith("alpha.txt") for line in rendered_lines))
        self.assertTrue(any(line.endswith("beta.md") for line in rendered_lines))
        actions = [step["action"] for step in result.artifacts["plan"]["steps"]]
        self.assertEqual(actions, ["fs_list"])

    def test_filesystem_read_returns_file_contents(self) -> None:
        target = self.root / "notes.txt"
        target.write_text("ALAN dispatch proof", encoding="utf-8")
        registry = _standard_registry(self.execution)
        orchestrator = _orchestrator(registry)
        request = f"Use ONLY filesystem.read. Read {target} and return the content."

        with mock.patch.object(
            self.execution, "read_file", wraps=self.execution.read_file
        ) as read_file:
            result = orchestrator.run(request)

        read_file.assert_called_once()
        self.assertIn("ALAN dispatch proof", result.output)
        self.assertNotIn('"tool"', result.output)

    def test_system_info_runs_registered_tool(self) -> None:
        registry = _standard_registry(self.execution)
        orchestrator = _orchestrator(registry)
        with mock.patch(
            "alan.tools.standard.StandardTools._info",
            wraps=StandardTools(Settings())._info,
        ) as info:
            result = orchestrator.run(
                "Use ONLY system.info. Report system info as the actual result."
            )

        info.assert_called_once_with()
        self.assertIn("platform", result.output)
        self.assertNotIn('"tool"', result.output)
        self.assertFalse(result.output.strip().startswith("{"))
        self.assertNotIn('"platform":', result.output)

    def test_web_open_result_is_rendered_not_raw_json(self) -> None:
        calls: list[str] = []

        def open_url(url: str) -> dict:
            calls.append(url)
            return {
                "url": url,
                "title": "Example",
                "content": "This is the real page body.",
            }

        registry = ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK), bus=EventBus())
        registry.register_tool(
            "web.open",
            "Open a URL",
            open_url,
            risk=RiskLevel.SAFE,
            permissions=("web.open",),
            input_schema={
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        )
        orchestrator = _orchestrator(registry)
        result = orchestrator.run(
            "Use ONLY web.open. Open https://example.com/page and return the content."
        )

        self.assertEqual(calls, ["https://example.com/page"])
        self.assertIn("This is the real page body.", result.output)
        self.assertNotIn('"content"', result.output)
        self.assertNotIn('"tool"', result.output)

    def test_failed_tool_does_not_trigger_unrelated_tool(self) -> None:
        registry = _standard_registry(self.execution)
        info_calls: list[object] = []
        registry.register(
            ToolSpec(
                name="system.info",
                description="stub",
                input_schema={"type": "object", "properties": {}},
                output_schema={"type": "object"},
                risk=RiskLevel.SAFE,
                permissions=("system.info",),
                timeout=5.0,
                executor=lambda: info_calls.append(True) or {"platform": "stub"},
                tags=("system",),
            )
        )
        orchestrator = _orchestrator(registry)
        missing = self.root / "definitely-missing"

        result = orchestrator.run(self._request("filesystem.list", missing))

        self.assertEqual(info_calls, [])
        self.assertIn("filesystem.list failed", result.output)

    def test_allowed_tools_still_blocks_filesystem_list(self) -> None:
        registry = _standard_registry(self.execution)
        orchestrator = _orchestrator(registry)
        missing = self.root / "blocked"
        with mock.patch.object(
            self.execution, "list_dir", wraps=self.execution.list_dir
        ) as list_dir:
            result = orchestrator.run(
                self._request("filesystem.list", missing),
                allowed_tools=frozenset({"web.open"}),
            )

        list_dir.assert_not_called()
        self.assertNotIn('"tool"', result.output)
        actions = [step["action"] for step in result.artifacts["plan"]["steps"]]
        self.assertNotIn("fs_list", actions)


class TestMemoryToolDelivery(unittest.TestCase):
    """Memory writes and reads must use the real memory backend."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="alan-memory-dispatch-")
        self.root = Path(self._tmp.name)
        self.memory = JsonMemory(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _registry(self) -> ToolRegistry:
        registry = ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK), bus=EventBus())
        registry.register_provider(
            StandardTools(Settings(), memory=self.memory)
        )
        return registry

    def _search(self, text: str) -> list:
        return self.memory.search(
            text,
            top_k=5,
            context=MemoryAccessContext(
                user_id=None,
                permitted_scopes=frozenset({GLOBAL}),
                write_permissions=frozenset({"global"}),
            ),
        )

    def test_explicit_memory_write_persists_and_reports_truthfully(self) -> None:
        orchestrator = _orchestrator(self._registry(), memory=self.memory)
        request = "Use ONLY memory.remember. Remember that my favorite color is blue."

        with mock.patch.object(
            self.memory, "remember", wraps=self.memory.remember
        ) as remember:
            result = orchestrator.run(request)

        remember.assert_called_once()
        hits = self._search("favorite color")
        self.assertTrue(any("blue" in item.content for item in hits))
        self.assertNotIn('"tool"', result.output)
        self.assertFalse(result.artifacts.get("memory_failed", 0))

    def test_explicit_memory_search_returns_stored_fact(self) -> None:
        self.memory.remember(
            MemoryItem(
                content="My favorite color is blue.",
                level=MemoryLevel.L4_USER,
                source="test",
            )
        )
        orchestrator = _orchestrator(self._registry(), memory=self.memory)
        result = orchestrator.run(
            "Use ONLY memory.search. Search memory for my favorite color.",
            remember=False,
        )

        self.assertGreater(result.artifacts.get("recalled", 0), 0)
        self.assertNotIn('"tool"', result.output)
        self.assertIn("My favorite color is blue.", result.output)
        self.assertNotIn("metadata", result.output.lower())
        self.assertNotIn("'level'", result.output)
        self.assertFalse(result.output.strip().startswith("["))
        actions = [step["action"] for step in result.artifacts["plan"]["steps"]]
        self.assertIn("memory.search", actions)

    def test_legacy_repr_in_memory_content_is_rendered_readably(self) -> None:
        legacy = (
            r"Ran filesystem.list(path=C:\\work\\Alan\\tmp) -> "
            r"['C:\\work\\Alan\\tmp\\alpha.md']"
        )
        self.memory.remember(
            MemoryItem(content=legacy, level=MemoryLevel.L4_USER, source="test")
        )
        orchestrator = _orchestrator(self._registry(), memory=self.memory)
        result = orchestrator.run(
            "Use ONLY memory.search. Search memory for alpha.md.",
            remember=False,
        )

        self.assertIn(r"C:\work\Alan\tmp\alpha.md", result.output)
        self.assertNotIn("['", result.output)
        self.assertNotIn('"tool"', result.output)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
